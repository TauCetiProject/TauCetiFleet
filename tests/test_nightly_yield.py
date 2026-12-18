"""Shared CI slots that start no new guest while the host's nightly slot runs its job (decision 421)."""

import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import fleet_test_home  # noqa: F401  # isolates HOME, XDG and systemctl; keep before project imports

from tauceti_fleet import capacity, host, store, vm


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
        for state in (False, None):
            with patch.object(host, "ci_service_state", return_value=(state, "unknown")):
                self.assertFalse(host.nightly_busy(self.config))

    def test_missed_start_hook_uses_the_inventory_observation(self):
        # The warm guest booted hours before its job; its boot time must not count as the job's start.
        self.nightly(busy=False, started_at=time.time() - 7 * 3600, job_started_at=None, run_id=None)
        guest = store.read(vm.slot_file({"ci_slot": 0}, "vm.json"))
        del guest["job_started_at"], guest["run_id"]
        store.atomic(vm.slot_file({"ci_slot": 0}, "vm.json"), guest)
        with patch.object(vm, "start", return_value={}):
            host.CISlot(0).step(self.config, inventory=[dict(id=10, status="online", busy=True)], refresh=True,
                                cooling=False)
        self.assertTrue(host.nightly_busy(self.config))
        guest = store.read(vm.slot_file({"ci_slot": 0}, "vm.json"))
        del guest["busy_observed_at"]
        store.atomic(vm.slot_file({"ci_slot": 0}, "vm.json"), guest)
        self.assertFalse(host.nightly_busy(self.config), "no known job start: behave as without the option")

    def test_unreadable_or_foreign_nightly_state_behaves_as_without_the_option(self):
        path = vm.slot_file({"ci_slot": 0}, "vm.json")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json")
        self.assertFalse(host.nightly_busy(self.config))
        path.write_text("[]")
        self.assertFalse(host.nightly_busy(self.config))
        self.nightly(ci_kinds=["pr", "staging"])
        self.assertFalse(host.nightly_busy(self.config))
        self.nightly()
        broken = dict(self.config, ci_protected_slots={"0": dict(kind="nightly")})
        self.assertFalse(host.nightly_busy(broken))

    def test_shared_slot_starts_no_guest_while_the_nightly_runs(self):
        with patch.object(vm, "start", return_value={}) as start:
            self.step(True)
        start.assert_not_called()
        with patch.object(vm, "start", return_value={}) as start:
            self.step(False)
        self.assertEqual(start.call_args.args[0]["ci_kinds"], ["pr", "staging"])

    def test_option_off_changes_nothing(self):
        for value in (False, "true", 1, None):
            with patch.object(vm, "start", return_value={}) as start:
                self.step(True, config=dict(self.config, **{capacity.NIGHTLY_YIELD: value}))
            self.assertEqual(start.call_args.args[0]["ci_kinds"], ["pr", "staging"])

    def test_running_pr_build_finishes(self):
        guest = self.guest(busy=True, run_id=42, job_started_at=time.time() - 60)
        with (patch.object(vm, "retire") as retire, patch.object(vm, "retire_idle") as idle,
              patch.object(vm, "start") as start):
            value = self.step(True, inventory=[dict(id=11, status="online", busy=True)], refresh=True)
        retire.assert_not_called()
        idle.assert_not_called()
        start.assert_not_called()
        self.assertEqual(value["run_id"], guest["run_id"])

    def test_idle_registered_guest_is_left_alone(self):
        guest = self.guest()
        with (patch.object(vm, "retire") as retire, patch.object(vm, "retire_idle") as idle,
              patch.object(vm, "start") as start):
            value = self.step(True, inventory=[dict(id=11, status="online", busy=False)], refresh=True)
        retire.assert_not_called()
        idle.assert_not_called()
        start.assert_not_called()
        self.assertEqual(value["instance"], guest["instance"])

    def test_finished_guest_is_retired_and_not_replaced_until_the_nightly_ends(self):
        self.guest(busy=True, run_id=42)
        slot = host.CISlot(1)
        with (patch.object(host, "ci_service_state", return_value=(False, "healthy")),
              patch.object(host, "queue_ci_result"),
              patch.object(vm, "retire", side_effect=lambda config, value: vm.slot_file({"ci_slot": 1}, "vm.json").unlink()
                           or True) as retire,
              patch.object(vm, "start", return_value={}) as start):
            slot.step(self.config, inventory=[], refresh=False, cooling=False, nightly=True)
            retire.assert_called_once()
            start.assert_not_called()
            slot.next_vm = 0
            slot.step(self.config, inventory=[], refresh=False, cooling=False, nightly=False)
            start.assert_called_once()

    def test_recovery_of_an_assigned_identity_never_yields(self):
        recovery = dict(instance="d" * 16, ci_kinds=["pr", "staging"])
        with patch.object(vm, "start", return_value={}) as start:
            self.step(True, recovery=recovery)
        self.assertEqual(start.call_args.args[0]["ci_recover_instance"], "d" * 16)

    def test_protected_and_reserved_staging_slots_never_yield(self):
        self.assertFalse(capacity.yields_to_nightly(capacity.for_slot(self.config, 0)))
        self.assertTrue(capacity.yields_to_nightly(capacity.for_slot(self.config, 1)))
        reserved = dict(self.config, ci_max_jobs=3, ci_staging_slots=1,
                        ci_protected_slots={"1": dict(kind="nightly", runner_group_id=10)})
        self.assertFalse(capacity.yields_to_nightly(capacity.for_slot(reserved, 0)))
        self.assertTrue(capacity.yields_to_nightly(capacity.for_slot(reserved, 2)))
        with patch.object(vm, "start", return_value={}) as start:
            host.CISlot(0).step(reserved, inventory=[], refresh=False, cooling=False, nightly=True)
        self.assertEqual(start.call_args.args[0]["ci_kinds"], ["staging"])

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
