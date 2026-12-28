import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import fleet_test_home  # noqa: F401  # isolates HOME, XDG and systemctl; keep before project imports

from tauceti_fleet import capabilities, capacity, github, host, hostos, store, vm

hostos.MACOS = False

GIB = 1024**3
# tauchonki: 96 CPUs and 125.4 GiB, so an uncapped PR guest gets 96 vCPUs and 112 GiB.
CAPS = dict(cpus=96.0, memory_total=131531400 * 1024, memory_available=60 * GIB)


class PRMemoryCap(unittest.TestCase):
    """ci_pr_memory_gib caps shared PR VM guests only, and only when set."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        env = patch.dict(os.environ, {"TAUCETI_FLEET_" + key.upper(): str(self.root / key)
                                     for key in ("config", "state", "data")})
        env.start()
        self.addCleanup(env.stop)
        self.config = dict(capacity.settings(store.host_config(), ci="both", maximum=2, vcpus=16, memory_gib=32),
                           ci_protected_slots={"0": dict(kind="nightly", runner_group_id=10)}, ci_staging_slots=0)

    def shapes(self, config):
        """{slot: shape} for the protected nightly slot 0 and the shared slot 1."""
        return {index: capacity.guest_shape(capacity.for_slot(config, index), CAPS) for index in (0, 1)}

    def test_unset_is_mains_shape(self):
        for value in ({}, dict(ci_pr_memory_gib=None)):
            self.assertEqual(self.shapes(dict(self.config, **value)),
                             {0: capacity.NIGHTLY_SHAPE, 1: dict(vcpus=96, memory_gib=112)})

    def test_set_caps_the_shared_pr_guest_with_vcpus_in_proportion(self):
        shapes = self.shapes(dict(self.config, ci_pr_memory_gib=32))
        self.assertEqual(shapes[1], dict(vcpus=27, memory_gib=32))
        self.assertEqual(shapes[0], capacity.NIGHTLY_SHAPE)  # The nightly guest keeps its shape.

    def test_other_guests_keep_their_shape(self):
        config = dict(self.config, ci_pr_memory_gib=32)
        for kinds in (["docs"], ["queue-control"], ["control"], ["pr-status"], ["roadmap"], ["staging"]):
            self.assertEqual(capacity.guest_shape(dict(config, ci_kinds=kinds), CAPS),
                             capacity.guest_shape(dict(self.config, ci_kinds=kinds), CAPS), kinds)
        reserved = dict(config, ci_staging_slots=1, ci_protected_slots={})
        self.assertEqual(capacity.guest_shape(capacity.for_slot(reserved, 0), CAPS)["memory_gib"], 112)
        protected = dict(config, ci_kinds=["pr"], ci_slot_runner_group_id=7)
        self.assertEqual(capacity.guest_shape(protected, CAPS)["memory_gib"], 112)

    def test_a_cap_above_the_shape_changes_nothing_and_an_invalid_one_is_ignored_at_start(self):
        self.assertEqual(self.shapes(dict(self.config, ci_pr_memory_gib=200))[1], dict(vcpus=96, memory_gib=112))
        for value in (8, "32", 32.0, True):
            self.assertEqual(self.shapes(dict(self.config, ci_pr_memory_gib=value))[1], dict(vcpus=96, memory_gib=112))

    def test_the_launched_qemu_uses_the_cap(self):
        config = dict(capacity.for_slot(dict(self.config, ci_pr_memory_gib=32), 1))
        with patch.object(capabilities, "resources", return_value=CAPS), \
                patch.object(vm, "executable", side_effect=lambda name: name):
            argv = vm.qemu_args(config, self.root, self.root / "disk.qcow2", self.root / "seed.iso")
        self.assertEqual(argv[argv.index("-m") + 1], str(32 * 1024))
        self.assertEqual(argv[argv.index("-smp") + 1], "27")

    def test_settings_validate_the_cap(self):
        self.assertEqual(capacity.settings(self.config, ci="both", pr_memory_gib=32)["ci_pr_memory_gib"], 32)
        self.assertIsNone(capacity.settings(dict(self.config, ci_pr_memory_gib=32), ci="both", pr_memory_gib=0)["ci_pr_memory_gib"])
        self.assertNotIn("ci_pr_memory_gib", capacity.settings(self.config, ci="both"))
        self.assertEqual(capacity.settings(self.config, ci="both", pr_memory_gib=5000)["ci_pr_memory_gib"], 5000)
        for value in (15, True, False, 1.5, 0.0, "", "32"):
            with self.assertRaises(store.FleetError):
                capacity.settings(self.config, ci="both", pr_memory_gib=value)
        with self.assertRaisesRegex(store.FleetError, "current shape"):
            capacity.check_pr_memory_cap(dict(self.config, ci_pr_memory_gib=113), CAPS)
        capacity.check_pr_memory_cap(dict(self.config, ci_pr_memory_gib=112), CAPS)

    def doctor(self, config):
        with (
            patch.object(capabilities, "resources", return_value=CAPS),
            patch.object(capabilities, "run", return_value=subprocess.CompletedProcess([], 0, stdout="0")),
            patch.object(capabilities, "executable", return_value=None),
            patch.object(capabilities.os, "open", side_effect=PermissionError),
        ):
            return {c["name"]: c for c in capabilities.doctor(config, probe=False)["checks"]}

    def test_doctor_reports_the_cap(self):
        self.assertNotIn("ci-pr-memory-cap", self.doctor(self.config))
        self.assertEqual(self.doctor(dict(self.config, ci_pr_memory_gib=32))["ci-pr-memory-cap"]["status"], "ok")
        for value in (8, 200):
            check = self.doctor(dict(self.config, ci_pr_memory_gib=value))["ci-pr-memory-cap"]
            # A saved cap never blocks: guests ignore an invalid one.
            self.assertEqual((check["status"], check["roles"]), ("warning", ["ci"]))

    def test_a_cap_never_makes_doctors_memory_checks_stricter(self):
        # 128 GiB host, two shared VM slots under a 96 GiB CI budget, 30 GiB free: capping the
        # guests at 32 GiB must leave the headroom check exactly as main computes it.
        config = dict(self.config, ci_protected_slots={}, ci_memory_budget_gib=96)
        caps = dict(cpus=96.0, memory_total=128 * GIB, memory_available=30 * GIB)
        with (
            patch.object(capabilities, "resources", return_value=caps),
            patch.object(capabilities, "run", return_value=subprocess.CompletedProcess([], 0, stdout=str(32 * GIB))),
            patch.object(capabilities, "executable", return_value=None),
            patch.object(capabilities.os, "open", side_effect=PermissionError),
        ):
            checks = [{c["name"]: c for c in capabilities.doctor(dict(config, **extra), probe=False)["checks"]}
                      for extra in ({}, dict(ci_pr_memory_gib=32))]
        for name in ("ci-shape", "available-memory-headroom", "ci-memory-overcommit"):
            self.assertEqual(checks[0].get(name), checks[1].get(name), name)
        self.assertEqual(checks[1]["ci-pr-memory-cap"]["status"], "ok")

    def enable(self, *, ci="both", doctor=None, **kwargs):
        with (
            patch.object(host, "doctor", side_effect=doctor or (lambda config: dict(readiness=dict(ci="ready")))),
            patch.object(github, "capacity_policy", return_value=dict(kinds=["pr", "staging"])),
            patch.object(host, "write_slices"),
            patch.object(host, "resources", return_value=CAPS),
            patch.object(host, "worker_config"),
            patch.object(vm, "start", return_value={}),
            patch.object(host, "install_service"),
            patch.object(vm, "retire") as retire,
            patch.object(host.native_runner, "prepare_for_ci", return_value=None),
        ):
            host.enable(ci=ci, **kwargs)
        retire.assert_not_called()

    def test_enable_sets_and_clears_the_cap_live(self):
        store.update_host(**dict(self.config, ci_enabled=True))
        store.atomic(store.data_dir() / "images/prepared.json", {"sha256": "a" * 64})
        busy = dict(slot=1, unit="vm-1", directory=str(self.root / "guest"), runner_id=101,
                    started_at=0, phase="ready", busy=True, run_id=42)
        store.atomic(vm.slot_file({"ci_slot": 1}, "vm.json"), busy)
        self.enable(pr_memory_gib=32)  # No drain: the busy guest keeps its job.
        self.assertEqual(store.host_config()["ci_pr_memory_gib"], 32)
        self.assertEqual(store.read(vm.slot_file({"ci_slot": 1}, "vm.json")), busy)
        self.enable()  # Leaving the option out keeps the cap.
        self.assertEqual(store.host_config()["ci_pr_memory_gib"], 32)
        with self.assertRaisesRegex(store.FleetError, "current shape"):
            self.enable(pr_memory_gib=200)
        self.assertEqual(store.host_config()["ci_pr_memory_gib"], 32)
        self.enable(pr_memory_gib=0)
        self.assertIsNone(store.host_config()["ci_pr_memory_gib"])
        self.assertEqual(capacity.guest_shape(capacity.for_slot(store.host_config(), 1), CAPS)["memory_gib"], 112)

    def test_the_cli_and_rpc_pass_the_cap_to_enable(self):
        from tauceti_fleet import cli

        args = cli.parser().parse_args(["enable", "local", "--ci", "both", "--ci-pr-memory-gib", "32"])
        self.assertEqual(args.ci_pr_memory_gib, 32)
        with patch.object(host, "enable", return_value={}) as enable:
            host.rpc(dict(action="enable", ci="both", pr_memory_gib=32))
        self.assertEqual(enable.call_args.kwargs["pr_memory_gib"], 32)


    def test_a_saved_cap_never_blocks_activation(self):
        # A saved 96 GiB cap is above an 80 GiB budget's shape: activation proceeds, PR guests
        # boot uncapped and doctor warns. Native PR-only, all-reserved and all-protected hosts
        # are covered alike, since no saved cap is checked.
        store.update_host(**dict(self.config, ci_pr_memory_gib=96, ci_protected_slots={}))
        store.atomic(store.data_dir() / "images/prepared.json", {"sha256": "a" * 64})
        with patch.object(host, "ci_role_idle", return_value=True):  # Class changes need an idle CI role.
            for ci in ("staging", "both", "pr"):
                self.enable(ci=ci, memory_budget_gib=80)
                self.assertEqual(store.host_config()["ci_pr_memory_gib"], 96)
        doctor = self.doctor(dict(store.host_config(), ci_memory_budget_gib=80))
        self.assertEqual(doctor["ci-pr-memory-cap"]["status"], "warning")
        self.assertEqual(capacity.guest_shape(capacity.for_slot(store.host_config(), 1), CAPS)["memory_gib"], 80)
        # An explicit value is refused only when it is invalid.
        with self.assertRaisesRegex(store.FleetError, "current shape"):
            self.enable(ci="pr", memory_budget_gib=80, pr_memory_gib=96)
        self.enable(ci="pr", memory_budget_gib=80, pr_memory_gib=64)
        self.assertEqual(store.host_config()["ci_pr_memory_gib"], 64)

    def test_a_cap_only_change_counts_default_jobs_and_classes(self):
        # A one-slot host that never stored ci_max_jobs still takes the cap-only path.
        config = {k: v for k, v in dict(self.config, ci_enabled=True, ci_max_jobs=1).items() if k != "ci_max_jobs"}
        path = store.config_dir() / "host.json"
        store.update_host(ci_enabled=True)
        store.atomic(path, dict(store.read(path), **config))
        store.atomic(path, {k: v for k, v in store.read(path).items() if k != "ci_max_jobs"})
        with (
            patch.object(host, "resources", return_value=CAPS),
            patch.object(host, "doctor", side_effect=AssertionError("no readiness pass")),
            patch.object(host, "install_service", side_effect=AssertionError("no service restart")),
            patch.object(host, "event"),
        ):
            self.assertEqual(host.enable(ci="both", pr_memory_gib=32)["ci_pr_memory_gib"], 32)
        self.assertNotIn("ci_max_jobs", store.host_config())

    def test_the_cap_is_checked_again_under_the_host_lock(self):
        # Another enable lowers the CI budget, and so the PR shape, after this one checked its
        # 96 GiB cap against 112 GiB: the locked write refuses it.
        store.update_host(**dict(self.config, ci_enabled=True))
        real = store.update_host

        def overlapping(*, validate=None, **changes):
            if "ci_pr_memory_gib" in changes:
                real(ci_memory_budget_gib=80)
            return real(validate=validate, **changes)

        with (
            patch.object(host, "resources", return_value=CAPS),
            patch.object(host, "update_host", side_effect=overlapping),
            patch.object(host, "event"),
        ):
            with self.assertRaisesRegex(store.FleetError, "current shape"):
                host.enable(ci="both", pr_memory_gib=96)
        self.assertNotIn("ci_pr_memory_gib", store.host_config())

    def test_enable_without_the_flag_never_writes_the_cap(self):
        # Another enable clears the cap while this one runs its checks: this one must not
        # restore the 32 GiB it read.
        store.update_host(**dict(self.config, ci_pr_memory_gib=32))
        store.atomic(store.data_dir() / "images/prepared.json", {"sha256": "a" * 64})

        def overlapping(config):
            store.update_host(ci_pr_memory_gib=None)
            return dict(readiness=dict(ci="ready"))

        self.enable(doctor=overlapping)
        self.assertIsNone(store.host_config()["ci_pr_memory_gib"])

    def test_a_cap_only_change_on_an_enabled_host_restarts_nothing(self):
        store.update_host(**dict(self.config, ci_enabled=True))
        with (
            patch.object(host, "resources", return_value=CAPS),
            patch.object(host, "doctor", side_effect=AssertionError("no readiness pass")),
            patch.object(host, "write_slices", side_effect=AssertionError("no slice rewrite")),
            patch.object(host, "install_service", side_effect=AssertionError("no service restart")),
            patch.object(host, "event"),
        ):
            self.assertEqual(host.enable(ci="both", pr_memory_gib=32)["ci_pr_memory_gib"], 32)
            self.assertEqual(store.host_config()["ci_pr_memory_gib"], 32)
            self.assertIsNone(host.enable(ci="both", pr_memory_gib=0)["ci_pr_memory_gib"])
            with self.assertRaisesRegex(store.FleetError, "current shape"):
                host.enable(ci="both", pr_memory_gib=200)
        self.assertIsNone(store.host_config()["ci_pr_memory_gib"])

    def test_the_cli_refuses_a_cap_a_host_would_drop(self):
        import io

        from tauceti_fleet import cli, remote

        entry = dict(target="t", machine_id="m")
        for supported, confirmed in ((False, 32), (True, 32), (True, None), (True, 32.0)):
            calls = []

            def call(target, payload, **kwargs):
                calls.append(payload["action"])
                if payload["action"] == "status":
                    return dict(machine_id="m", **({"ci_pr_memory_gib": None} if supported else {}))
                # Unconfirmed: the host was rolled back after the status check and dropped the cap.
                return dict(ci_enabled=True, workers_enabled=False, ci_kinds=["pr", "staging"], ci_max_jobs=2,
                            ci_memory_budget_gib=112, **({"ci_pr_memory_gib": confirmed} if confirmed else {}))

            with (patch.object(remote, "inventory", return_value={"t": entry}), patch.object(remote, "resolve", return_value=entry),
                  patch.object(remote, "call", side_effect=call), patch("sys.stdout", new=io.StringIO()),
                  patch("sys.stderr", new=io.StringIO())):
                code = cli.main(["enable", "t", "--ci", "both", "--ci-pr-memory-gib", "32", "--json"])
            self.assertEqual(calls, ["status", "enable"] if supported else ["status"])
            # Only an integer reply equal to the request confirms it (32.0 does not).
            self.assertEqual(code == 0, supported and type(confirmed) is int)


    def test_the_full_path_checks_the_cap_before_writing_slices(self):
        # Another enable saves an 80 GiB budget while this one runs its checks: its 96 GiB cap is
        # refused before any slice is written.
        store.update_host(**self.config)
        store.atomic(store.data_dir() / "images/prepared.json", {"sha256": "a" * 64})

        def overlapping(config):
            store.update_host(ci_memory_budget_gib=80)
            return dict(readiness=dict(ci="ready"))

        with (
            patch.object(host, "doctor", side_effect=overlapping),
            patch.object(github, "capacity_policy", return_value=dict(kinds=["pr", "staging"])),
            patch.object(host, "write_slices", side_effect=AssertionError("no slice write")),
            patch.object(host, "resources", return_value=CAPS),
            patch.object(host.native_runner, "prepare_for_ci", return_value=None),
        ):
            with self.assertRaisesRegex(store.FleetError, "current shape"):
                host.enable(ci="both", pr_memory_gib=96)
        self.assertNotIn("ci_pr_memory_gib", store.host_config())

    def test_a_cap_only_change_that_no_longer_qualifies_takes_the_full_path(self):
        # Another call starts a drain just before this one's locked write: it does not report a
        # cap-only success, but enables through the full path.
        store.update_host(**dict(self.config, ci_enabled=True))
        store.atomic(store.data_dir() / "images/prepared.json", {"sha256": "a" * 64})
        real = store.update_host
        raced = []

        def overlapping(*, validate=None, **changes):
            if not raced:
                raced.append(True)
                real(draining=True)
            return real(validate=validate, **changes)

        with (
            patch.object(host, "update_host", side_effect=overlapping),
            patch.object(host, "doctor", return_value=dict(readiness=dict(ci="ready"))) as doctor,
            patch.object(github, "capacity_policy", return_value=dict(kinds=["pr", "staging"])),
            patch.object(host, "write_slices") as slices,
            patch.object(host, "resources", return_value=CAPS),
            patch.object(host, "worker_config"),
            patch.object(host, "install_service"),
            patch.object(host.native_runner, "prepare_for_ci", return_value=None),
            patch.object(vm, "start", return_value={}),
        ):
            self.assertEqual(host.enable(ci="both", pr_memory_gib=32)["ci_pr_memory_gib"], 32)
        doctor.assert_called_once()
        slices.assert_called_once()
        self.assertFalse(store.host_config()["draining"])

    def test_a_guest_takes_the_saved_cap_not_the_callers_snapshot(self):
        snapshot = dict(self.config, ci_slot=1)
        store.update_host(**dict(self.config, ci_pr_memory_gib=32))
        self.assertEqual(vm.saved_pr_memory_cap(snapshot)["ci_pr_memory_gib"], 32)
        store.update_host(ci_pr_memory_gib=None)
        self.assertIsNone(vm.saved_pr_memory_cap(dict(snapshot, ci_pr_memory_gib=32))["ci_pr_memory_gib"])
        (store.config_dir() / "host.json").write_text("{not json")
        self.assertEqual(vm.saved_pr_memory_cap(dict(snapshot, ci_pr_memory_gib=48))["ci_pr_memory_gib"], 48)
        # vm.start sizes from it.
        (store.config_dir() / "host.json").unlink()
        store.update_host(**dict(self.config, ci_pr_memory_gib=32))
        with patch("tauceti_fleet.capacity.for_slot", side_effect=StopIteration) as for_slot:
            with self.assertRaises(StopIteration):
                vm.start(snapshot)
        self.assertEqual(for_slot.call_args.args[0]["ci_pr_memory_gib"], 32)


    def test_enables_run_one_at_a_time(self):
        # Only enable changes the CI budget, so serialized enables cannot land a budget change
        # between a cap's check and its slice write. The lock is not host.json's: the
        # admission heartbeat keeps reading host.json meanwhile.
        seen = []

        def inner(**options):
            with store.try_lock(store.state_dir() / "enable.lock") as acquired:
                self.assertFalse(acquired)  # Another enable would wait.
            seen.append(store.host_config()["machine_id"])  # host.json stays readable.
            return {}

        with patch.object(host, "_enable", side_effect=inner):
            host.enable(ci="both", pr_memory_gib=32)
        self.assertEqual(len(seen), 1)

    def test_enable_without_a_positive_cap_reads_host_json_once(self):
        store.update_host(**dict(self.config, ci_pr_memory_gib=32))
        store.atomic(store.data_dir() / "images/prepared.json", {"sha256": "a" * 64})
        for value in (None, 0):
            with patch.object(host, "host_config", wraps=host.host_config) as reads:
                self.enable(**({} if value is None else dict(pr_memory_gib=value)))
            self.assertEqual(reads.call_count, 1, value)


if __name__ == "__main__":
    unittest.main()
