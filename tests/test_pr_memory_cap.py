import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import fleet_test_home  # noqa: F401  # isolates HOME, XDG and systemctl; keep before project imports

from tauceti_fleet import capabilities, capacity, github, host, store, vm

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
            self.assertEqual((check["status"], check["roles"]), ("blocked", ["ci"]))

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

    def enable(self, **kwargs):
        with (
            patch.object(host, "doctor", return_value=dict(readiness=dict(ci="ready"))),
            patch.object(github, "capacity_policy", return_value=dict(kinds=["pr", "staging"])),
            patch.object(host, "write_slices"),
            patch.object(host, "resources", return_value=CAPS),
            patch.object(host, "worker_config"),
            patch.object(vm, "start", return_value={}),
            patch.object(host, "install_service"),
            patch.object(vm, "retire") as retire,
            patch.object(host.native_runner, "prepare_for_ci", return_value=None),
        ):
            host.enable(ci="both", **kwargs)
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


if __name__ == "__main__":
    unittest.main()
