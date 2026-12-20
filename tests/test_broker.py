import io
import json
import os
import socket
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import fleet_test_home  # noqa: F401  # isolates HOME, XDG and systemctl; keep before project imports

from tauceti_fleet import broker, cli, github, host, hostos, remote, store, vm

hostos.MACOS = False


class Enrollment(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        env = patch.dict(os.environ, {
            "TAUCETI_FLEET_CONFIG": str(self.root / "config"),
            "TAUCETI_FLEET_STATE": str(self.root / "state"),
            "TAUCETI_FLEET_DATA": str(self.root / "data"),
        })
        env.start()
        self.addCleanup(env.stop)

    def test_enrollment_retries_reuse_the_saved_host_credential_without_github_or_agent_auth(self):
        config = store.host_config()
        observed = []

        def redeem(value, path, **kwargs):
            self.assertEqual(path, "/v1/enroll")
            self.assertTrue((store.config_dir() / "enrollment.json").exists())
            observed.append(kwargs["data"]["host_token"])
            if len(observed) == 1:
                raise store.FleetError("response lost")
            return dict(machine_id=config["machine_id"], runner_group_id=3)

        with patch.object(broker, "request", side_effect=redeem), patch.object(broker.getpass, "getpass", return_value="i" * 64), patch.object(host, "install_service"), patch.object(host, "doctor", return_value={}):
            with self.assertRaisesRegex(store.FleetError, "response lost"):
                broker.enroll()
            broker.enroll()
            self.assertEqual(observed[0], observed[1])
        self.assertFalse((store.config_dir() / "profiles.json").exists())
        path = Path(store.host_config()["ci_broker_token_file"])
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(path.read_text().strip(), observed[0])
        self.assertEqual(store.host_config()["ci_broker_token_file"], str(path))

    def test_enrollment_keeps_the_host_special_slot_map(self):
        slots = {"7": dict(kind="queue-control", runner_group_id=6), "11": dict(kind="pr-status", runner_group_id=7)}
        config = store.update_host(ci_max_jobs=15, ci_staging_slots=1, ci_kinds=["pr", "staging"],
                                   runner_group_id=3, ci_protected_slots=slots)
        with patch.object(broker, "request", return_value=dict(machine_id=config["machine_id"], runner_group_id=3)), \
                patch.object(host, "install_service"), patch.object(host, "doctor", return_value={}):
            broker.enroll(code="i" * 64)
        value = store.host_config()
        self.assertEqual(value["ci_broker_url"], broker.DEFAULT_URL)
        self.assertEqual(value["ci_protected_slots"], slots)

    def test_ci_enrollment_preserves_an_existing_worker_profile_and_identity(self):
        prior = store.update_host(profile="science", github_account="worker-science", max_open_prs=128)
        with patch.object(broker, "request", return_value=dict(machine_id=prior["machine_id"], runner_group_id=3)), patch.object(host, "install_service"), patch.object(host, "doctor", return_value={}):
            result = broker.enroll(code="i" * 64)
        config = store.host_config()
        for key in ("profile", "github_account", "max_open_prs"):
            self.assertEqual(config[key], prior[key])
        self.assertTrue(result["installed"]["ci_enrolled"])

    def test_remote_enrollment_creates_identity_and_credential_on_the_selected_server(self):
        operator_id = store.host_config()["machine_id"]
        server = self.root / "server"
        server_env = {"TAUCETI_FLEET_" + name.upper(): str(server / name) for name in ("config", "state", "data")}
        invitation = self.root / "invite"
        invitation.write_text("i" * 64)
        redemptions = []

        def redeem(config, path, **kwargs):
            redemptions.append(kwargs["data"])
            return dict(machine_id=config["machine_id"], runner_group_id=3)

        def server_call(target, payload, **kwargs):
            self.assertEqual(target, "chris")
            with patch.dict(os.environ, server_env), patch.object(host, "install_service"), patch.object(host, "doctor", return_value={}):
                return host.rpc(payload)

        with patch.object(remote, "deploy") as deploy, patch.object(remote, "call", side_effect=server_call), patch.object(broker, "request", side_effect=redeem):
            result = remote.enroll("chris", url=broker.DEFAULT_URL, token_file=invitation)
        deploy.assert_called_once_with("chris")
        server_id = result["installed"]["machine_id"]
        self.assertNotEqual(server_id, operator_id)
        self.assertEqual(redemptions[0]["machine_id"], server_id)
        self.assertEqual(remote.resolve("chris")["machine_id"], server_id)
        self.assertTrue(remote.resolve("chris")["ci_enrolled"])
        self.assertEqual(remote.resolve(server_id)["target"], "chris")
        self.assertFalse((store.config_dir() / "enrollment.json").exists())
        self.assertFalse((store.config_dir() / "profiles.json").exists())
        self.assertFalse((store.config_dir() / "secrets").exists())
        self.assertNotIn("host_token", json.dumps(result))
        with patch.dict(os.environ, server_env):
            config = store.host_config()
            self.assertEqual(Path(config["ci_broker_token_file"]).read_text().strip(), redemptions[0]["host_token"])

    def test_enrolled_ssh_host_updates_preserve_server_credentials_without_local_profile(self):
        status = dict(machine_id="a" * 32, profile="science", ci_enrolled=True,
                      ci_enabled=False, workers_enabled=False, ci_allowed=True, status={})
        remote.remember("chris", status, profile_name="science")
        with patch.object(remote, "deploy", return_value=dict(installed=True)) as deploy, patch.object(remote, "profile", side_effect=AssertionError("Credential must stay on server")), patch.object(remote, "call", side_effect=AssertionError("Must use staged release, not configure or prepare_update")), patch("sys.stdout", new=io.StringIO()):
            self.assertEqual(cli.main(["update", "chris", "--json"]), 0)
        deploy.assert_called_once_with("chris", live=True, expected_machine_id=status["machine_id"],
                                       allow_downgrade=False)
        self.assertEqual(remote.resolve("chris")["profile"], "science")

    def test_legacy_host_identity_is_verified_by_the_caller_before_mutation_or_reenrollment(self):
        entry = dict(machine_id="a" * 32, profile="science", target="chris", aliases=["chris"])
        store.atomic(store.config_dir() / "inventory.json", {"chris": entry})
        # Old _host code ignores expected_machine_id; its status still identifies it.
        legacy = subprocess.CompletedProcess([], 0, stdout=json.dumps(dict(ok=True, result=dict(machine_id="b" * 32))))
        with patch.object(remote, "ssh", return_value=legacy) as ssh, patch.object(remote, "deploy", side_effect=AssertionError("Must reject before deploying")), patch.object(broker, "invitation", side_effect=AssertionError("Must reject before reading code")):
            for action in ("enable", "configure", "prepare_update", "drain"):
                with self.assertRaisesRegex(store.FleetError, "identity differs"):
                    remote.call("chris", dict(action=action), expected_machine_id=entry["machine_id"])
            with self.assertRaisesRegex(store.FleetError, "identity differs"):
                remote.enroll("chris", url=broker.DEFAULT_URL)
        self.assertTrue(all(json.loads(call.kwargs["input"])["action"] == "status" for call in ssh.call_args_list))
        self.assertEqual(remote.resolve("chris")["machine_id"], entry["machine_id"])

    def test_legacy_enrollment_profiles_cannot_export_a_machine_bound_credential(self):
        store.atomic(store.config_dir() / "profiles.json", {"ci-enrolled": dict(ci_broker_url=broker.DEFAULT_URL,
                     ci_broker_token_file="/private/server-credential")})
        with self.assertRaisesRegex(store.FleetError, "Machine-bound"):
            remote.profile("ci-enrolled")

    def test_enrollment_requires_an_explicit_machine(self):
        with patch("sys.stderr", new=io.StringIO()):
            with self.assertRaises(SystemExit):
                cli.parser().parse_args(["enroll"])
        self.assertEqual(cli.parser().parse_args(["enroll", "local"]).target, "local")
        with patch.object(remote, "deploy", side_effect=AssertionError("Reject before deployment")):
            with self.assertRaises(store.FleetError):
                remote.enroll("-oProxyCommand=bad", url=broker.DEFAULT_URL)

    def test_remembered_machine_identity_is_checked_before_configuration_or_activation(self):
        original = store.host_config()
        with patch.object(host, "configure", side_effect=AssertionError("Reject before mutation")), patch.object(host, "enable", side_effect=AssertionError("Reject before activation")):
            for action in ("configure", "enable"):
                with self.assertRaisesRegex(store.FleetError, "identity differs"):
                    remote.call("local", dict(action=action, ci=True), expected_machine_id="wrong-machine")
        status = remote.call("local", dict(action="status"), expected_machine_id=original["machine_id"])
        self.assertEqual(status["machine_id"], original["machine_id"])

    def test_active_hosts_cannot_enroll(self):
        store.update_host(ci_enabled=True)
        with patch.object(broker.getpass, "getpass", side_effect=AssertionError("must reject first")):
            with self.assertRaisesRegex(store.FleetError, "Drain"):
                broker.enroll()

    def test_a_host_running_workers_enrolls_for_ci_without_a_drain(self):
        prior = store.update_host(profile="science", workers_enabled=True, max_workers=40, ci_allowed=False,
                                  data_dir=str(store.data_dir()))
        with patch.object(broker, "request", return_value=dict(machine_id=prior["machine_id"], runner_group_id=3)), \
                patch.object(host, "install_service") as install, patch.object(host, "doctor", return_value={}), \
                patch.object(host, "worker_config"):
            broker.enroll(code="i" * 64)
        # A restart would publish empty admissions until the new controller starts.
        self.assertEqual(install.call_args.kwargs, dict(restart=False))
        config = store.host_config()
        self.assertTrue(config["workers_enabled"])
        self.assertFalse(config["ci_enabled"])
        self.assertTrue(config["ci_allowed"])
        self.assertEqual(config["ci_broker_url"], broker.DEFAULT_URL)
        self.assertEqual((config["profile"], config["max_workers"]), ("science", 40))

    def test_worker_settings_still_need_a_drain_while_workers_run(self):
        store.update_host(workers_enabled=True, max_workers=40, data_dir=str(store.data_dir()))
        with self.assertRaisesRegex(store.FleetError, "Drain"):
            host.configure(dict(max_workers=20))
        with self.assertRaisesRegex(store.FleetError, "Drain"):
            host.configure(dict(profile="other"))
        host.configure(dict(ci_memory_gib=24, ci_vcpus=32))
        self.assertEqual(store.host_config()["ci_memory_gib"], 24)

    def test_ci_settings_need_a_drain_once_ci_runs(self):
        store.update_host(workers_enabled=True, ci_enabled=True)
        with self.assertRaisesRegex(store.FleetError, "Drain"):
            host.configure(dict(ci_memory_gib=24))
        store.update_host(ci_enabled=False)
        store.atomic(store.state_dir() / "vm.json", {"instance": "a" * 16})
        with self.assertRaisesRegex(store.FleetError, "Drain"):
            host.configure(dict(ci_memory_gib=24))

    def test_draining_guests_and_pending_registrations_must_retire_before_enrollment(self):
        for filename in ("vm.json", "ci-registration.json"):
            with self.subTest(filename=filename):
                path = store.state_dir() / filename
                store.atomic(path, {"instance": "a" * 16})
                with patch.object(broker.getpass, "getpass", side_effect=AssertionError("must reject before redemption")):
                    with self.assertRaisesRegex(store.FleetError, "retire"):
                        broker.enroll()
                path.unlink()

    def test_broker_urls_and_redirects_cannot_leak_the_host_credential(self):
        for url in ("http://fleet.example", "https://user:password@fleet.example", "https://fleet.example/path", "https://fleet.example?token=value"):
            with self.assertRaises(store.FleetError):
                broker.validate_url(url)
        with self.assertRaisesRegex(store.FleetError, "redirected"):
            broker.NoRedirect().redirect_request(None, None, 302, "Found", {}, "https://other.example")

    def test_transport_sends_only_host_credential_and_identity_and_rejects_public_token_files(self):
        credential = self.root / "host-token"
        credential.write_text("host-secret")
        credential.chmod(0o600)
        config = dict(ci_broker_url=broker.DEFAULT_URL, ci_broker_token_file=str(credential), machine_id="a" * 32)
        opener = Mock()
        response = io.BytesIO(json.dumps({"runner_group_id": 3}).encode())
        opener.open.return_value = response
        with patch.object(broker.urllib.request, "build_opener", return_value=opener):
            self.assertEqual(broker.request(config, "/v1/policy"), {"runner_group_id": 3})
        req = opener.open.call_args.args[0]
        self.assertEqual(req.full_url, broker.DEFAULT_URL + "/v1/policy")
        self.assertEqual(req.headers["Authorization"], "Bearer host-secret")
        self.assertEqual(req.headers["X-fleet-machine"], "a" * 32)
        credential.chmod(0o644)
        with self.assertRaisesRegex(store.FleetError, "private"):
            broker.request(config, "/v1/policy")

    def test_certificate_failures_are_reported_as_tls_not_as_an_outage(self):
        credential = self.root / "host-token"
        credential.write_text("host-secret")
        credential.chmod(0o600)
        config = dict(ci_broker_url=broker.DEFAULT_URL, ci_broker_token_file=str(credential), machine_id="a" * 32)
        failure = broker.ssl.SSLCertVerificationError(1, "certificate verify failed")
        failure.verify_message = "unable to get local issuer certificate"
        opener = Mock()
        opener.open.side_effect = broker.urllib.error.URLError(failure)
        with patch.object(broker.urllib.request, "build_opener", return_value=opener):
            with self.assertRaisesRegex(store.FleetError, "TLS failed .*unable to get local issuer certificate") as caught:
                broker.request(config, "/v1/policy")
        self.assertNotIn("host-secret", str(caught.exception))
        opener.open.side_effect = broker.urllib.error.URLError(TimeoutError())
        with patch.object(broker.urllib.request, "build_opener", return_value=opener):
            with self.assertRaisesRegex(store.FleetError, "unavailable"):
                broker.request(config, "/v1/policy")

    def test_handshake_fails_only_on_an_unverifiable_certificate(self):
        context = Mock()
        context.wrap_socket.return_value.__enter__ = Mock()
        context.wrap_socket.return_value.__exit__ = Mock(return_value=False)
        connection = Mock()
        connection.__enter__ = Mock(return_value="raw")
        connection.__exit__ = Mock(return_value=False)
        url = "https://broker.example:8443"
        with patch.object(broker.ssl, "create_default_context", return_value=context), \
                patch.object(broker.socket, "create_connection", return_value=connection) as connect:
            broker.handshake(url)
            self.assertEqual(connect.call_args.args[0], ("broker.example", 8443))
            self.assertEqual(context.wrap_socket.call_args.kwargs["server_hostname"], "broker.example")
            for transient in (broker.ssl.SSLEOFError(8, "unexpected EOF"), ConnectionResetError()):
                context.wrap_socket.side_effect = transient
                broker.handshake(url)
            context.wrap_socket.side_effect = broker.ssl.SSLCertVerificationError(1, "certificate verify failed")
            with patch("sys.stdout", new_callable=io.StringIO) as out, self.assertRaises(SystemExit) as exited:
                broker.handshake(url)
            self.assertEqual(exited.exception.code, 3)
            self.assertIn("TLS failed", out.getvalue())
            connect.side_effect = ConnectionRefusedError()
            broker.handshake(url)

    def test_tls_check_runs_the_given_python_with_only_the_given_environment(self):
        config = dict(ci_broker_url="https://broker.example")
        refused = subprocess.CompletedProcess([], 3, stdout="CI broker TLS failed under py (x)\n", stderr="")
        with patch.object(subprocess, "run", return_value=refused) as run:
            with self.assertRaisesRegex(store.FleetError, "TLS failed under py"):
                broker.check_tls(config, "/some/python", dict(PATH="/bin"))
        self.assertEqual(run.call_args.args[0][0], "/some/python")
        self.assertEqual(run.call_args.args[0][-1], "https://broker.example")
        self.assertEqual(run.call_args.kwargs["env"], dict(PATH="/bin"))
        for outcome in (subprocess.CompletedProcess([], 0, "", ""), subprocess.CompletedProcess([], 1, "", "boom")):
            with patch.object(subprocess, "run", return_value=outcome):
                broker.check_tls(config, "/some/python", {})
        with patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("python", 40)):
            broker.check_tls(config, "/some/python", {})

    def test_tls_check_child_imports_this_package(self):
        # Port 1 on localhost refuses at once: the child must import and run, then pass.
        real = subprocess.run
        with patch.object(subprocess, "run", side_effect=real) as run:
            broker.check_tls(dict(ci_broker_url="https://127.0.0.1:1"), os.sys.executable, dict(PATH="/usr/bin:/bin"))
        child = real(*run.call_args.args, **run.call_args.kwargs)
        self.assertEqual((child.returncode, child.stderr), (0, ""))

    def test_only_dns_failures_before_transmission_are_retried(self):
        opener = Mock()
        opener.open.side_effect = [broker.urllib.error.URLError(socket.gaierror("DNS failure")), "response"]
        with patch.object(broker.urllib.request, "build_opener", return_value=opener), patch.object(broker.time, "sleep"):
            self.assertEqual(broker.open_request(Mock()), "response")
        self.assertEqual(opener.open.call_count, 2)
        opener.open.reset_mock()
        opener.open.side_effect = broker.urllib.error.URLError(TimeoutError())
        with patch.object(broker.urllib.request, "build_opener", return_value=opener):
            with self.assertRaises(broker.urllib.error.URLError):
                broker.open_request(Mock())
        self.assertEqual(opener.open.call_count, 1)

    def test_all_ci_github_operations_use_the_broker(self):
        config = dict(ci_broker_url=broker.DEFAULT_URL, runner_group_id=3)
        with patch.object(github, "request", side_effect=AssertionError("No GitHub credential belongs on this host")), patch.object(broker, "request") as call:
            call.return_value = {"runner_group_id": 3}
            self.assertEqual(github.runner_policy(config), 3)
            call.return_value = {"runner_id": 7, "encoded_jit_config": "jit"}
            self.assertEqual(github.jit_config(config, "name"), (7, "jit"))
            call.return_value = {"runners": [{"id": 7}]}
            self.assertEqual(github.runners(config), [{"id": 7}])
            github.retire_runner(config, 7)
            github.ci_read(config, "repos/TauCetiProject/TauCeti/actions/runs/9/jobs?filter=all&per_page=100")
            self.assertEqual(call.call_args.args, (config, "/v1/github/actions/runs/9/jobs"))
            with self.assertRaises(store.FleetError):
                github.ci_read(config, "repos/TauCetiProject/Other/actions/runs/9/jobs")

    def test_configuring_enrollment_preserves_inactive_roles(self):
        with patch.object(host, "install_service"):
            result = host.configure(dict(profile="ci-enrolled", ci_broker_url=broker.DEFAULT_URL,
                                         credentials={"ci_broker_token_file": "host-secret"}))
        self.assertFalse(result["workers_enabled"])
        self.assertFalse(result["ci_enabled"])
        self.assertEqual(store.host_config()["ci_broker_url"], broker.DEFAULT_URL)

    def test_interrupted_registration_keeps_its_identity_until_vm_launch(self):
        config = dict(store.host_config(), ci_broker_url=broker.DEFAULT_URL)
        store.atomic(store.data_dir() / "images/prepared.json", {"sha256": "a" * 64})
        names = []

        def register(config, name):
            names.append(name)
            if len(names) == 1:
                raise store.FleetError("response lost after remote registration")
            return 7, "single-job-config"

        with patch.object(vm.time, "monotonic", return_value=100) as clock, patch.object(github, "jit_config", side_effect=register), patch.object(vm, "run", return_value=subprocess.CompletedProcess([], 0)), patch.object(vm, "executable", side_effect=lambda name: name), patch.object(vm, "cloud_seed", return_value=self.root / "seed.iso"):
            with self.assertRaisesRegex(store.FleetError, "response lost"):
                vm.start(config)
            self.assertTrue((store.state_dir() / "ci-registration.json").exists())
            self.assertEqual(vm.start(config), {})
            clock.return_value = 160
            value = vm.start(config)
        self.assertEqual(names[0], names[1])
        self.assertEqual(value["runner_name"], names[0])
        self.assertFalse((store.state_dir() / "ci-registration.json").exists())

    def test_priority_only_registration_keeps_its_choice_across_a_lost_reply(self):
        config = dict(store.host_config(), ci_broker_url=broker.DEFAULT_URL, ci_kinds=["pr"])
        store.atomic(store.data_dir() / "images/prepared.json", {"sha256": "a" * 64})
        requests = []

        def register(config, name):
            requests.append((name, config.get("ci_priority_only")))
            if len(requests) == 1:
                raise store.FleetError("response lost after remote registration")
            return 7, "single-job-config"

        from tauceti_fleet import native_runner

        with patch.object(native_runner, "choose", return_value=False), patch.object(vm.time, "monotonic", return_value=100) as clock, patch.object(github, "jit_config", side_effect=register), patch.object(vm, "run", return_value=subprocess.CompletedProcess([], 0)), patch.object(vm, "executable", side_effect=lambda name: name), patch.object(vm, "cloud_seed", return_value=self.root / "seed.iso"):
            with self.assertRaisesRegex(store.FleetError, "response lost"):
                vm.start(dict(config, ci_priority_only=True))
            clock.return_value = 160
            # The priority builds have gone meanwhile; the pending registration is still replayed.
            value = vm.start(config)
        self.assertEqual(requests[0], requests[1])
        self.assertTrue(requests[1][1])
        self.assertTrue(value["ci_priority_only"])
        with patch.object(broker, "request", return_value={"runner_id": 7, "encoded_jit_config": "jit"}) as call:
            github.jit_config(dict(config, ci_priority_only=True), "name")
            self.assertTrue(call.call_args.kwargs["data"]["priority_only"])
            github.jit_config(config, "name")
            self.assertNotIn("priority_only", call.call_args.kwargs["data"])

    def test_failed_broker_retirement_preserves_local_ownership_for_retry(self):
        config = dict(store.host_config(), ci_broker_url=broker.DEFAULT_URL)
        value = dict(instance="a" * 16, unit="guest.service", runner_id=7,
                     directory=str(store.state_dir() / "vms" / ("a" * 16)))
        store.atomic(store.state_dir() / "vm.json", value)
        with patch.object(vm, "run"), patch.object(github, "retire_runner", side_effect=store.FleetError("response lost")):
            with self.assertRaisesRegex(store.FleetError, "response lost"):
                vm.retire(config, value)
        self.assertEqual(store.read(store.state_dir() / "vm.json"), value)

    def test_repeated_retirement_failures_queue_the_result_only_once(self):
        config = dict(store.host_config(), ci_broker_url=broker.DEFAULT_URL)
        value = dict(instance="a" * 16, run_id=42, runner_id=7, unit="guest.service",
                     directory=str(store.state_dir() / "vms" / ("a" * 16)))
        store.atomic(store.state_dir() / "vm.json", value)
        for _ in range(2):
            value = store.read(store.state_dir() / "vm.json")
            host.queue_ci_result(value, "healthy")
            with patch.object(vm, "run"), patch.object(github, "retire_runner", side_effect=store.FleetError("broker unavailable")):
                with self.assertRaises(store.FleetError):
                    vm.retire(config, value)
        self.assertEqual(len(store.read(store.state_dir() / "pending-ci.json")), 1)
        # Successful result collection must not cause requeueing while retirement
        # is still unavailable or a revoked credential keeps getting rejected.
        store.atomic(store.state_dir() / "pending-ci.json", [])
        self.assertFalse(host.queue_ci_result(store.read(store.state_dir() / "vm.json"), "healthy"))
        self.assertEqual(store.read(store.state_dir() / "pending-ci.json"), [])

    def test_interrupted_result_queueing_deduplicates_before_setting_the_vm_marker(self):
        value = dict(instance="b" * 16, run_id=43, runner_id=8)
        store.atomic(store.state_dir() / "pending-ci.json", [value])
        self.assertTrue(host.queue_ci_result(value, "healthy"))
        self.assertEqual(len(store.read(store.state_dir() / "pending-ci.json")), 1)
        self.assertTrue(store.read(store.state_dir() / "vm.json")["result_queued"])
