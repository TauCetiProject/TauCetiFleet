"""PR slots that take no new PR job while the host's nightly slot runs its job (decision 421)."""

import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import fleet_test_home  # noqa: F401  # isolates HOME, XDG and systemctl; keep before project imports

from tauceti_fleet import capacity, github, host, store, vm


class NightlyYield(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        environment = patch.dict(os.environ, {"TAUCETI_FLEET_" + key.upper(): str(self.root / key)
                                             for key in ("config", "state", "data")})
        environment.start()
        self.addCleanup(environment.stop)
        memory = patch.object(vm, "start_memory_available", return_value=100 * 1024**3)
        memory.start()
        self.addCleanup(memory.stop)
        # tauchonki's shape: slot 0 the protected nightly, slot 1 shared PR and staging.
        self.config = store.update_host(ci_enabled=True, workers_enabled=True, max_workers=60, ci_max_jobs=2,
                                        ci_kinds=["pr", "staging"], runner_group_id=3,
                                        ci_protected_slots={"0": dict(kind="nightly", runner_group_id=10)},
                                        **{capacity.NIGHTLY_YIELD: True})
        active = patch.object(host, "ci_service_state", return_value=(True, "healthy"))
        active.start()
        self.addCleanup(active.stop)

    def nightly(self, **fields):
        guest = dict(slot=0, unit="vm-nightly", directory=str(self.root / "nightly"), runner_id=10,
                     instance="a" * 16, started_at=time.time() - 3600, phase="ready", busy=True,
                     run_id=1, job_started_at=time.time() - 600, ci_kinds=["nightly"])
        guest.update(fields)
        store.atomic(vm.slot_file({"ci_slot": 0}, "vm.json"), guest)

    def guest(self, **fields):
        value = dict(slot=1, unit="vm-pr", directory=str(self.root / "pr"), runner_id=11, instance="b" * 16,
                     started_at=time.time() - 300, online_observed_at=time.time() - 200, phase="ready",
                     busy=False, ci_kinds=["pr", "staging"])
        value.update(fields)
        store.atomic(vm.slot_file({"ci_slot": 1}, "vm.json"), value)
        return value

    def step(self, nightly, *, inventory=(), refresh=False, recovery=None, config=None):
        return host.CISlot(1).step(config or self.config, inventory=list(inventory), refresh=refresh,
                                   cooling=False, recovery=recovery, nightly=nightly)

    def test_nightly_busy_reads_only_a_running_nightly_job(self):
        self.assertFalse(host.nightly_busy(self.config))
        self.nightly(busy=False)
        self.assertFalse(host.nightly_busy(self.config), "an idle warm nightly guest holds nothing back")
        self.nightly()
        self.assertTrue(host.nightly_busy(self.config))
        self.nightly(job_started_at=time.time() - host.NIGHTLY_YIELD_MAX_SECONDS - 1)
        self.assertFalse(host.nightly_busy(self.config), "a stuck nightly must not hold PR capacity indefinitely")
        self.nightly()
        with patch.object(host, "ci_service_state", return_value=(False, "fault")):
            self.assertFalse(host.nightly_busy(self.config))

    def test_unreadable_nightly_state_behaves_as_without_the_option(self):
        path = vm.slot_file({"ci_slot": 0}, "vm.json")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json")
        self.assertFalse(host.nightly_busy(self.config))
        path.write_text("[]")
        self.assertFalse(host.nightly_busy(self.config))
        self.nightly()
        broken = dict(self.config, ci_protected_slots={"0": dict(kind="nightly")})
        self.assertFalse(host.nightly_busy(broken))

    def test_new_guest_takes_staging_only_while_the_nightly_runs(self):
        with patch.object(vm, "start", return_value={}) as start:
            self.step(True)
        started = start.call_args.args[0]
        self.assertEqual(started["ci_kinds"], ["staging"])
        self.assertTrue(started["ci_nightly_yield"])
        labels = github.runner_labels(capacity.for_slot(started, 1), "fleet-host-" + "c" * 16)
        self.assertIn("tauceti-fleet-staging", labels)
        self.assertNotIn("tauceti-fleet-pr", labels)
        with patch.object(vm, "start", return_value={}) as start:
            self.step(False)
        self.assertEqual(start.call_args.args[0]["ci_kinds"], ["pr", "staging"])
        self.assertNotIn("ci_nightly_yield", start.call_args.args[0])

    def test_option_off_changes_nothing(self):
        config = store.update_host(**{capacity.NIGHTLY_YIELD: False})
        for value in (False, "true", 1, None):
            with patch.object(vm, "start", return_value={}) as start:
                self.step(True, config=dict(config, **{capacity.NIGHTLY_YIELD: value}))
            self.assertEqual(start.call_args.args[0]["ci_kinds"], ["pr", "staging"])

    def test_pr_only_slot_starts_no_guest_while_the_nightly_runs(self):
        config = store.update_host(ci_kinds=["pr"])
        with patch.object(vm, "start", return_value={}) as start:
            self.step(True, config=config)
        start.assert_not_called()
        with patch.object(vm, "start", return_value={}) as start:
            self.step(False, config=config)
        start.assert_called_once()

    def test_running_pr_build_finishes(self):
        guest = self.guest(busy=True, run_id=42, job_started_at=time.time() - 60)
        with (patch.object(vm, "retire") as retire, patch.object(vm, "retire_idle") as idle,
              patch.object(vm, "start") as start):
            value = self.step(True, inventory=[dict(id=11, status="online", busy=True)], refresh=True)
        retire.assert_not_called()
        idle.assert_not_called()
        start.assert_not_called()
        self.assertEqual(value["run_id"], guest["run_id"])
        self.assertEqual(value["ci_kinds"], ["pr", "staging"])

    def test_idle_pr_guest_is_deregistered_before_it_can_take_a_job(self):
        self.guest()
        with (patch.object(vm, "retire") as retire, patch.object(vm, "retire_idle", return_value=True) as idle,
              patch.object(vm, "start", return_value={})):
            self.step(True, inventory=[dict(id=11, status="online", busy=False)], refresh=True)
        retire.assert_not_called()
        idle.assert_called_once()

    def test_job_that_won_the_idle_race_keeps_its_guest(self):
        guest = self.guest()
        with (patch.object(github, "retire_runner", side_effect=store.FleetError("runner is busy")),
              patch.object(vm, "_retire") as retire):
            with self.assertRaisesRegex(store.FleetError, "busy"):
                self.step(True, inventory=[dict(id=11, status="online", busy=False)], refresh=True)
        retire.assert_not_called()
        self.assertEqual(store.read(vm.slot_file({"ci_slot": 1}, "vm.json"))["instance"], guest["instance"])

    def test_staging_only_guest_is_replaced_when_the_nightly_ends(self):
        self.guest(ci_kinds=["staging"], ci_nightly_yield=True)
        with patch.object(vm, "retire_idle", return_value=True) as idle, patch.object(vm, "start", return_value={}):
            self.step(True, inventory=[dict(id=11, status="online", busy=False)], refresh=True)
        idle.assert_not_called()
        with patch.object(vm, "retire_idle", return_value=True) as idle, patch.object(vm, "start", return_value={}):
            self.step(False, inventory=[dict(id=11, status="online", busy=False)], refresh=True)
        idle.assert_called_once()

    def test_busy_staging_guest_finishes_after_the_nightly(self):
        self.guest(ci_kinds=["staging"], ci_nightly_yield=True, busy=True, run_id=7)
        with patch.object(vm, "retire_idle") as idle, patch.object(vm, "retire") as retire:
            value = self.step(False, inventory=[dict(id=11, status="online", busy=True)], refresh=True)
        idle.assert_not_called()
        retire.assert_not_called()
        self.assertEqual(value["run_id"], 7)

    def test_recovery_of_an_assigned_identity_never_yields(self):
        recovery = dict(instance="d" * 16, ci_kinds=["pr", "staging"])
        with patch.object(vm, "start", return_value={}) as start:
            self.step(True, recovery=recovery)
        self.assertEqual(start.call_args.args[0]["ci_kinds"], ["pr", "staging"])
        self.assertEqual(start.call_args.args[0]["ci_recover_instance"], "d" * 16)

    def test_protected_and_reserved_staging_slots_keep_their_classes(self):
        nightly = capacity.for_slot(self.config, 0)
        self.assertEqual(capacity.yield_kinds(nightly), ["nightly"])
        reserved = dict(self.config, ci_max_jobs=3, ci_staging_slots=1,
                        ci_protected_slots={"1": dict(kind="nightly", runner_group_id=10)})
        self.assertEqual(capacity.yield_kinds(capacity.for_slot(reserved, 0)), ["staging"])
        self.assertEqual(capacity.yield_kinds(capacity.for_slot(reserved, 2)), ["staging"])

    def test_live_switch_changes_no_admissions_or_guests(self):
        guest = self.guest(busy=True, run_id=42)
        with patch.object(host, "run") as run, patch.object(vm, "retire") as retire:
            off = host.rpc(dict(action="nightly-yield", setting="off"))
            on = host.rpc(dict(action="nightly-yield", setting="on"))
            shown = host.rpc(dict(action="nightly-yield", setting=None))
        run.assert_not_called()
        retire.assert_not_called()
        self.assertFalse(off["ci_pr_yields_to_nightly"])
        self.assertTrue(on["ci_pr_yields_to_nightly"])
        self.assertEqual(shown["nightly_slots"], [0])
        config = store.host_config()
        self.assertIs(config[capacity.NIGHTLY_YIELD], True)
        self.assertTrue(config["ci_enabled"] and config["workers_enabled"])
        self.assertEqual(config["max_workers"], 60)
        self.assertEqual(store.read(vm.slot_file({"ci_slot": 1}, "vm.json")), guest)
        with self.assertRaises(store.FleetError):
            host.rpc(dict(action="nightly-yield", setting="maybe"))
        with self.assertRaises(store.FleetError):
            capacity.validate_nightly_yield({capacity.NIGHTLY_YIELD: "on"})
        self.assertTrue(host.status_report(store.host_config())["ci_pr_yields_to_nightly"])


if __name__ == "__main__":
    unittest.main()
