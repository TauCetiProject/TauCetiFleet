import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import fleet_test_home  # noqa: F401  # isolates HOME, XDG and systemctl; keep before project imports

from tauceti_fleet import hostos, monitoring

hostos.MACOS = False


class Monitoring(unittest.TestCase):
    def test_projection_has_no_private_fields_and_preserves_unknowns(self):
        sentinel = "PRIVATE_CREDENTIAL_OR_PATH"
        entry = dict(alias="yael", machine_id="a" * 32, target=sentinel)
        value = dict(
            machine_id="a" * 32,
            credentials=sentinel,
            status=dict(
                observed_at=100,
                error=sentinel,
                resources=dict(cpus=16, memory_total=1000, memory_available=200, cgroup=sentinel),
                worker_memory=dict(working_set=123, charged=456, maximum="max", oom_kill=2, cgroup=sentinel),
                worker_admission=dict(state="paused", reason=sentinel),
                ci_cooldown=dict(until=140, private_diagnostic=sentinel),
                ci_vms=[
                    dict(
                        slot=1,
                        instance="f" * 16,
                        runner_id=55,
                        directory=sentinel,
                        runner_name="runner",
                        phase="starting",
                    )
                ],
                workers=[dict(worker="w1", alive=True, state="running", command=sentinel)],
            ),
        )
        result = monitoring.project(entry, value, 115, True)
        self.assertNotIn(sentinel, json.dumps(result))
        self.assertEqual(result["slots"][0]["runner_id"], "55")
        self.assertEqual(result["observed_at"], "1970-01-01T00:01:40Z")
        self.assertEqual(result["transport_at"], "1970-01-01T00:01:55Z")
        self.assertIsNone(result["cpu_idle_fraction"])
        self.assertIsNone(result["ci_enabled"])
        self.assertTrue(result["controller_error"])
        self.assertEqual(result["worker_memory"]["working_set"], 123)
        self.assertIsNone(result["worker_memory"]["maximum"])
        self.assertEqual(result["worker_memory"]["oom_kill"], 2)
        self.assertEqual(result["worker_admission"], {"state": "paused", "reason": "unknown"})
        self.assertEqual(result["ci_cooldown"]["until"], "1970-01-01T00:02:20Z")
        result = monitoring.project(entry, value, 130, False)
        self.assertFalse(result["connected"])
        self.assertEqual(result["observed_at"], "1970-01-01T00:01:40Z")

    @unittest.skipUnless(shutil.which("node"), "node is needed to run the CI broker's validator")
    def test_the_ci_broker_accepts_every_field_the_projection_publishes(self):
        """Every public field must be on the broker's allowlist, or each publication is rejected."""
        entry = dict(alias="yael", machine_id="a" * 32, target="local")
        value = dict(
            machine_id="a" * 32,
            ci_enabled=True,
            workers_enabled=True,
            ci_max_jobs=4,
            ci_kinds=["pr", "staging"],
            status=dict(
                observed_at=100,
                controller_release="/releases/" + "c" * 40,
                resources=dict(cpus=16, memory_total=1000, memory_available=200),
                cpu_idle_fraction=0.5,
                memory_pressure=False,
                active_worker_limit=8,
                worker_memory=dict(
                    working_set=123, charged=456, maximum=900, high=800, swap=0, oom_kill=2, stall_some=0.1,
                    stall_full=0.0,
                    tasks=dict(current=40, maximum=None, peak=6666, rejected=3, new_rejections=1,
                               sample_seconds=15.0, last_rejection_at=1797400000.5, at=1797400000.5),
                ),
                worker_admission=dict(state="paused", reason="host memory headroom below reserve"),
                ci_cooldown=dict(until=140),
                drive_io=dict(at=100, interval_seconds=60.0, drives=[
                    dict(device=d, writes_per_second=1.5, write_mib_per_second=0.1, write_latency_ms=0.4,
                         reads_per_second=0.0, read_mib_per_second=0.0, read_latency_ms=None, utilization=0.2,
                         in_flight=1)
                    for d in ("nvme0n1", "sda", "md127", "dm-0", "dm-10000", "private-disk")
                ]),
                ci_vms=[dict(slot=1, instance="f" * 16, runner_id=55, runner_name="runner", phase="busy", busy=True,
                             started_at=90, vcpus=4, memory_gib=16)],
                workers=[dict(worker="w1", alive=True, state="running", heartbeat_at=99)],
            ),
            lean_host_pressure=dict(at=100, waiting_guests=0, guests=1, healthy=True),
            lean_statistics=dict(instances={"f" * 16: dict(observed_at=100, waiting_now=0, running_now=1)}),
            activity=dict(summary=dict(prepared_at=100, rounds={"24h": {"w1": dict(finished=3, failed=1, unknown=0)}})),
        )
        host = monitoring.project(entry, value, 115, True)
        self.assertEqual(host["worker_tasks"]["peak"], 6666)
        self.assertEqual([d["device"] for d in host["drive_io"]["drives"]],
                         ["nvme0n1", "sda", "md127", "dm-0", "dm-10000", None])
        self.assertNotIn("private-disk", json.dumps(host))
        # The largest host the projection can publish: 128 slots, 128 workers and 32 drives.
        status = value["status"]
        largest = dict(value, status=dict(
            status,
            ci_vms=[dict(status["ci_vms"][0], slot=i, runner_name="r" * 100, phase="p" * 40) for i in range(128)],
            workers=[dict(worker="w" * 100, alive=True, state="s" * 40, heartbeat_at=99)] * 128,
            drive_io=dict(status["drive_io"], drives=status["drive_io"]["drives"][:1] * 32),
        ))
        for projected in (host, monitoring.project(entry, largest, 115, True)):
            with self.subTest(slots=len(projected["slots"])):
                self.assertEqual(self.broker_status(projected), "200")

    def broker_status(self, host):
        frame = dict(schema="tauceti.operations.hosts-update/v1",
                     source=dict(id="0" * 8 + "-0000-4000-8000-" + "0" * 12, epoch=1, sequence=1),
                     observed_at="1970-01-01T00:01:55Z", hosts=[host])
        broker = Path(__file__).parents[1] / "services/ci-broker/src/monitoring.mjs"
        script = """
            const [module, body] = [process.argv[1], process.argv[2]];
            const {telemetry} = await import(module);
            const token = 'host-secret', id = 'a'.repeat(32);
            const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(token));
            const hash = Array.from(new Uint8Array(digest)).map(v => v.toString(16).padStart(2, '0')).join('');
            globalThis.fetch = async () => Response.json({accepted: true});
            const request = new Request('https://broker/v1/monitoring', {method: 'POST', body,
              headers: {Authorization: 'Bearer ' + token, 'X-Fleet-Machine': id}});
            const env = {OPERATIONS_PUBLIC_HOSTS: JSON.stringify([{machine_id: id, alias: 'yael'}]),
                         OPERATIONS_INGEST_TOKEN: 'relay'};
            const response = await telemetry(request, env, {get: async () => ({hash, revoked: false})});
            console.log(response.status);
        """
        # The publisher's own encoding (tauceti_fleet.broker.request).
        result = subprocess.run(["node", "--input-type=module", "-e", script, broker.as_uri(), json.dumps(frame)],
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def test_wrong_machine_cannot_replace_a_host_and_every_explicit_host_can_be_unobserved(self):
        entry = dict(alias="worker-only", machine_id="b" * 32, target="local")
        with self.assertRaises(ValueError):
            monitoring.project(entry, dict(machine_id="c" * 32))
        value = monitoring.project(entry, {})
        self.assertEqual(value["coverage"], "unavailable")
        self.assertEqual(value["slots"], [])
        self.assertIsNone(value["resources"]["cpus"])

    def test_registry_requires_explicit_unique_full_identities(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "registry.json"
            entry = dict(alias="yael", machine_id="a" * 32, target="server")
            path.write_text(json.dumps([entry]))
            self.assertEqual(monitoring.registry(path), [entry])
            unbridged = dict(entry, target=None)
            path.write_text(json.dumps([unbridged]))
            self.assertEqual(monitoring.registry(path), [unbridged])
            self.assertEqual(monitoring.project(unbridged, {})["coverage"], "unavailable")
            path.write_text(json.dumps([entry]))
            path.write_text(json.dumps([entry, entry]))
            with self.assertRaises(ValueError):
                monitoring.registry(path)
            entry["machine_id"] = "a" * 12
            path.write_text(json.dumps([entry]))
            with self.assertRaises(ValueError):
                monitoring.registry(path)


class SlotEvidence(unittest.TestCase):
    def test_per_vm_compiler_counters_drop_private_paths_and_keep_their_observation_time(self):
        value = monitoring.project(
            {"machine_id": "a" * 32, "alias": "yael", "target": "private"},
            {
                "machine_id": "a" * 32,
                "status": {"ci_vms": [{"instance": "b" * 16, "runner_id": 77}]},
                "lean_statistics": {
                    "instances": {
                        "b" * 16: {
                            "observed_at": 100,
                            "waiting_now": 3,
                            "running_now": 1,
                            "completed": 10,
                            "oldest_wait": 20,
                            "private_socket": "SECRET",
                        }
                    }
                },
            },
        )
        compiler = value["slots"][0]["compiler"]
        self.assertEqual(compiler["waiting_now"], 3)
        self.assertEqual(compiler["running_now"], 1)
        self.assertEqual(compiler["observed_at"], "1970-01-01T00:01:40Z")
        self.assertNotIn("SECRET", json.dumps(value))


class HostAdmission(unittest.TestCase):
    def test_admission_and_activity_are_numeric_allowlists_with_independent_time(self):
        value = monitoring.project(
            dict(machine_id="a" * 32, alias="yael", target="private"),
            dict(
                ci_overview=dict(
                    sources=dict(
                        pools=dict(
                            observed_at=90, value=dict(counts={"github": 3, "namespace": 4, "PRIVATE_LABEL": 999})
                        )
                    )
                ),
                ci_kinds=["pr", "staging"],
                ci_staging_slots=2,
                ci_memory_budget_gib=128,
                activity=dict(
                    summary=dict(
                        prepared_at=100,
                        private_path="SECRET",
                        rounds={
                            "24h": {
                                "fix": dict(finished=3, failed=1, unknown=2),
                                "review": dict(finished=5, failed=0, unknown=1),
                            }
                        },
                    )
                ),
            ),
        )
        self.assertEqual(value["admission"]["ci_kinds"], ["pr", "staging"])
        self.assertEqual(value["activity"]["finished_rounds"], 8)
        self.assertEqual(value["capacity_context"]["running_jobs"], {"github": 3, "namespace": 4, "self-hosted": None})
        self.assertNotIn("PRIVATE_LABEL", json.dumps(value))
        self.assertEqual(value["activity"]["unknown_rounds"], 3)
        self.assertEqual(value["activity"]["observed_at"], "1970-01-01T00:01:40Z")
        self.assertNotIn("SECRET", json.dumps(value))


class UsualEnable(unittest.TestCase):
    def test_install_uses_broker_policy_without_extra_volunteer_arguments(self):
        from unittest.mock import patch

        from tauceti_fleet import host, process, store

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            with (
                patch.object(store, "host_config", return_value={"ci_broker_url": "https://broker.example"}),
                patch.object(store, "state_dir", return_value=path),
                patch.object(host, "units", return_value=path),
                patch.object(host, "command", return_value=["python3", "-m", "tauceti_fleet"]),
                patch.object(process, "run") as run,
            ):
                result = monitoring.install_local()
            unit = (path / "tauceti-fleet-monitoring.service").read_text()
            self.assertIn("--local-broker", unit)
            self.assertIn("PYTHONPATH=" + str(Path(monitoring.__file__).resolve().parent.parent), unit)
            self.assertNotIn("--alias", unit)
            self.assertNotIn("--token-file", unit)
            self.assertFalse(result["admissions_changed"])
            self.assertEqual(run.call_count, 3)
            self.assertEqual(
                run.call_args.args[0], ["systemctl", "--user", "restart", "tauceti-fleet-monitoring.service"]
            )

    def test_retained_release_launches_without_a_site_package_install(self):
        import os
        import subprocess
        import sys

        release = Path(monitoring.__file__).resolve().parent.parent
        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.run(
                [sys.executable, "-S", "-m", "tauceti_fleet.monitoring", "--help"],
                cwd=directory,
                env=dict(os.environ, PYTHONPATH=str(release)),
                capture_output=True,
                text=True,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--local-broker", result.stdout)

    def test_telemetry_install_failure_cannot_fail_normal_enable(self):
        from contextlib import ExitStack
        from unittest.mock import patch

        from tauceti_fleet import host
        from tauceti_fleet.store import FleetError

        config = dict(
            ci_enabled=True,
            workers_enabled=True,
            ci_allowed=True,
            ci_broker_url="https://broker.example",
            ci_memory_budget_gib=16,
        )
        with ExitStack() as stack:
            stack.enter_context(patch.object(host, "host_config", return_value=config))
            stack.enter_context(patch.object(host, "doctor", return_value={"readiness": {}}))
            for name in ("write_slices", "worker_config", "install_service", "resources"):
                stack.enter_context(patch.object(host, name))
            updated = stack.enter_context(patch.object(host, "update_host", return_value=config))
            install = stack.enter_context(patch.object(monitoring, "install_local", side_effect=FleetError("offline")))
            stack.enter_context(patch("sys.stderr"))
            result = host.enable()
        install.assert_called_once_with()
        self.assertTrue(result["ci_enabled"])
        self.assertTrue(result["workers_enabled"])
        self.assertEqual(updated.call_args.kwargs["draining"], False)


if __name__ == "__main__":
    unittest.main()
