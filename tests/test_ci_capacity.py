import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import fleet_test_home  # noqa: F401  # isolates HOME, XDG and systemctl; keep before project imports

from tauceti_fleet import broker, capabilities, capacity, ci, github, host, hostos, store, vm

hostos.MACOS = False


class Capacity(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        env = patch.dict(os.environ, {"TAUCETI_FLEET_" + key.upper(): str(self.root / key)
                                     for key in ("config", "state", "data")})
        env.start()
        self.addCleanup(env.stop)

    def test_local_job_count_and_broker_authorized_classes(self):
        config = capacity.settings(store.host_config(), ci="both", maximum=2, vcpus=16, memory_gib=32)
        self.assertEqual(capacity.kinds(config), ["pr", "staging"])
        self.assertEqual(capacity.jobs(config), 2)
        capacity.authorize(config, dict(max_jobs=2, kinds=["pr", "staging"]))
        capacity.authorize(config, dict(max_jobs=1, kinds=["pr", "staging"]))
        capacity.authorize(config, dict(kinds=["pr", "staging"]))
        for policy in ({}, dict(kinds=["staging"])):
            with self.assertRaises(store.FleetError):
                capacity.authorize(config, policy)
        self.assertEqual(capacity.jobs(capacity.settings(config, ci="both", maximum=24)), 24)
        for maximum in (0, True, 1.5, 4097):
            with self.assertRaises(store.FleetError):
                capacity.settings(config, ci="both", maximum=maximum)
        for kind in (True, {}, "unknown"):
            with self.assertRaises(store.FleetError):
                capacity.settings(config, ci=kind)

    def test_cpu_and_virtual_guest_ram_share_host_capacity(self):
        gib = 1024**3
        config = capacity.settings(store.host_config(), ci="both", maximum=24, vcpus=16, memory_gib=32)
        for ram, expected in ((1024, "ok"), (800, "ok")):
            with (
                patch.object(capabilities, "resources", return_value=dict(cpus=88, memory_total=ram * gib, memory_available=ram * gib)),
                patch.object(capabilities, "run", return_value=subprocess.CompletedProcess([], 0, stdout="0")),
                patch.object(capabilities, "executable", return_value=None),
                patch.object(capabilities.os, "open", side_effect=PermissionError),
            ):
                checks = capabilities.doctor(config, probe=False)["checks"]
            shape = next(c for c in checks if c["name"] == "ci-shape")
            self.assertEqual(shape["status"], expected)

    def test_pr_only_runners_cannot_match_legacy_staging_workflows(self):
        config = capacity.settings(store.host_config(), ci="pr")
        labels = github.runner_labels(config, "fleet-host-" + "a" * 16)
        self.assertIn("tauceti-fleet-pr", labels)
        self.assertNotIn("tauceti-fleet", labels)
        self.assertNotIn("tauceti-fleet-staging", labels)
        self.assertIn("fleet-instance-" + "a" * 16, labels)

    def test_normal_pr_cancellations_and_deleted_forks_do_not_cool_staging_capacity(self):
        for job in (dict(conclusion="cancelled", steps=[]),
                    dict(conclusion="failure", steps=[dict(name="Resolve PR head", conclusion="failure")]),
                    dict(conclusion="failure", steps=[dict(name="Checkout PR", conclusion="failure")])):
            self.assertFalse(ci.classify(job, kind="pr", host_health="healthy")["cooldown"])
            self.assertTrue(ci.classify(job, kind="pr", host_health="fault")["cooldown"])
        self.assertTrue(ci.classify(dict(conclusion="failure", steps=[dict(name="Set up job", conclusion="failure")]),
                                    kind="pr", host_health="healthy")["cooldown"])
        self.assertTrue(ci.classify(dict(conclusion="startup_failure"), kind="pr", host_health="healthy")["cooldown"])

    def test_guests_and_registration_retries_are_isolated_by_slot(self):
        config = dict(store.host_config(), ci_broker_url=broker.DEFAULT_URL)
        store.atomic(store.data_dir() / "images/prepared.json", {"sha256": "a" * 64})
        registered = []

        def register(config, name):
            registered.append((config["ci_slot"], name))
            return 100 + config["ci_slot"], "single-job"

        with patch.object(vm.time, "monotonic", return_value=100) as clock, patch.object(github, "jit_config", side_effect=register), patch.object(vm, "run", return_value=subprocess.CompletedProcess([], 0)), patch.object(vm, "executable", side_effect=lambda name: name), patch.object(vm, "cloud_seed", return_value=self.root / "seed.iso"), patch.object(github, "retire_runner"):
            zero = vm.start(dict(config, ci_slot=0))
            self.assertEqual(vm.start(dict(config, ci_slot=1)), {})
            clock.return_value = 160
            one = vm.start(dict(config, ci_slot=1))
            self.assertNotEqual(zero["instance"], one["instance"])
            self.assertEqual(vm.start(dict(config, ci_slot=0)), zero)
            self.assertEqual(len(registered), 2)
            self.assertEqual(store.read(vm.slot_file({"ci_slot": 1}, "vm.json")), one)
            vm.retire(config, zero)
            self.assertTrue(vm.outstanding())
            self.assertEqual(store.read(vm.slot_file({"ci_slot": 1}, "vm.json")), one)
            vm.retire(config, one)
            self.assertFalse(vm.outstanding())

    def test_every_slot_blocks_enrollment_preparation_and_updates_until_retired(self):
        pending = vm.slot_file({"ci_slot": 1}, "ci-registration.json")
        store.atomic(pending, dict(instance="a" * 16))
        for operation in (broker.enroll, host.prepare, lambda: host.rpc(dict(action="prepare_update"))):
            with self.assertRaises(store.FleetError):
                operation()

    def test_result_receipts_do_not_overwrite_other_slot_state(self):
        for slot in (0, 1):
            value = dict(slot=slot, instance=str(slot) * 16, run_id=42 + slot, runner_id=100 + slot)
            store.atomic(vm.slot_file({"ci_slot": slot}, "vm.json"), value)
            self.assertTrue(host.queue_ci_result(value, "healthy"))
            self.assertFalse(host.queue_ci_result(value, "healthy"))
        self.assertEqual(len(store.read(store.state_dir() / "pending-ci.json")), 2)
        for slot in (0, 1):
            value = store.read(vm.slot_file({"ci_slot": slot}, "vm.json"))
            self.assertEqual(value["slot"], slot)
            self.assertTrue(value["result_queued"])

    def test_enabling_chris_starts_exactly_two_shared_slots_with_the_selected_shape(self):
        store.atomic(store.data_dir() / "images/prepared.json", {"sha256": "a" * 64})
        with patch.object(host, "doctor", return_value=dict(readiness=dict(ci="ready", workers="blocked"))), patch.object(github, "capacity_policy", return_value=dict(max_jobs=1, kinds=["pr", "staging"])), patch.object(host, "write_slices"), patch.object(host, "resources", return_value={}), patch.object(host, "worker_config"), patch.object(vm, "start", return_value={}) as start, patch.object(host, "install_service"):
            result = host.enable(ci="both", maximum=2, vcpus=16, memory_gib=32)
        self.assertEqual(result["ci_max_jobs"], 2)
        self.assertFalse(result["workers_enabled"])
        self.assertTrue(result["ci_enabled"])
        self.assertEqual([c.args[0]["ci_slot"] for c in start.call_args_list], [0])
        # The enabled controller admits slot one independently; later startup
        # failures do not turn an already-enabled machine into a partial failure.
        with patch.object(vm, "start", return_value={}) as remaining:
            host.CISlot(1).step(store.host_config(), inventory=[], refresh=False, cooling=False)
        self.assertEqual(remaining.call_args.args[0]["ci_slot"], 1)
        self.assertTrue(all(c.args[0]["ci_vcpus"] == 16 and c.args[0]["ci_memory_gib"] == 32 for c in start.call_args_list))
        self.assertEqual(store.host_config()["ci_kinds"], ["pr", "staging"])

    def test_draining_retires_idle_slots_and_preserves_busy_work(self):
        config = dict(store.host_config(), ci_enabled=False, ci_max_jobs=2)
        values = []
        for slot in (0, 1):
            value = dict(slot=slot, unit=f"vm-{slot}", directory=str(self.root / str(slot)), runner_id=100 + slot,
                         started_at=0, phase="ready", busy=False)
            store.atomic(vm.slot_file({"ci_slot": slot}, "vm.json"), value)
            values.append(value)
        inventory = [dict(id=100, status="online", busy=False), dict(id=101, status="online", busy=True)]
        with patch.object(host, "ci_service_state", return_value=(True, "healthy")), patch.object(vm, "retire") as retire:
            idle = host.CISlot(0).step(config, inventory=inventory, refresh=True, cooling=False)
            busy = host.CISlot(1).step(config, inventory=inventory, refresh=True, cooling=False)
        self.assertFalse(idle)
        self.assertTrue(busy["busy"])
        self.assertEqual(retire.call_count, 1)
        self.assertEqual(retire.call_args.args[1]["slot"], 0)

    def test_idle_guests_retire_when_their_slot_moves_between_pr_and_infra(self):
        # Slot 0 became infra and slot 1 became PR; busy guests keep their job.
        config = dict(store.host_config(), ci_enabled=True, ci_kinds=["pr"], ci_max_jobs=4,
                      ci_protected_slots={"0": dict(kind="infra", runner_group_id=8)})
        inventory = []
        for slot, kinds in enumerate((["pr"], ["infra"], ["pr"], ["infra"])):
            busy = slot >= 2
            store.atomic(vm.slot_file({"ci_slot": slot}, "vm.json"),
                         dict(slot=slot, unit=f"vm-{slot}", directory=str(self.root / str(slot)), runner_id=100 + slot,
                              started_at=0, phase="ready", busy=busy, ci_kinds=kinds))
            inventory.append(dict(id=100 + slot, status="online", busy=busy))
        config["ci_protected_slots"]["3"] = dict(kind="infra", runner_group_id=8)
        with patch.object(host, "ci_service_state", return_value=(True, "healthy")), \
                patch.object(vm, "retire") as retire, patch.object(vm, "start", return_value={}):
            results = [host.CISlot(i).step(config, inventory=inventory, refresh=True, cooling=False) for i in range(4)]
        self.assertEqual(sorted(call.args[1]["slot"] for call in retire.call_args_list), [0, 1])
        self.assertEqual([bool(r) for r in results], [False, False, True, True])

    def test_live_slot_increase_preserves_the_busy_guest_and_adds_the_second_slot(self):
        config = capacity.settings(store.host_config(), ci="both", maximum=1, vcpus=16, memory_gib=32)
        store.update_host(**dict(config, ci_enabled=True))
        store.atomic(store.data_dir() / "images/prepared.json", {"sha256": "a" * 64})
        busy = dict(slot=0, unit="vm-0", directory=str(self.root / "guest"), runner_id=100,
                    started_at=0, phase="ready", busy=True, run_id=42)
        store.atomic(vm.slot_file(config, "vm.json"), busy)
        with patch.object(host, "doctor", return_value=dict(readiness=dict(ci="ready"))), patch.object(github, "capacity_policy", return_value=dict(max_jobs=1, kinds=["pr", "staging"])), patch.object(host, "write_slices"), patch.object(host, "resources", return_value={}), patch.object(host, "worker_config"), patch.object(vm, "start", return_value={}) as start, patch.object(host, "install_service") as install, patch.object(vm, "retire") as retire, patch.object(host, "ci_service_state", return_value=(True, "healthy")):
            result = host.enable(ci="both", maximum=2, vcpus=16, memory_gib=32)
            start.assert_not_called()
            install.assert_called_once_with(restart=False)
            self.assertEqual(store.read(vm.slot_file(config, "vm.json")), busy)
            host.CISlot(0).step(store.host_config(), inventory=[], refresh=False, cooling=False)
            host.CISlot(1).step(store.host_config(), inventory=[], refresh=False, cooling=False)
            retire.assert_not_called()
            saved = store.host_config()
            with self.assertRaises(store.FleetError):
                host.enable(ci="both", maximum=1)
            self.assertEqual(store.host_config(), saved)
            self.assertEqual(store.read(vm.slot_file(config, "vm.json")), busy)
        self.assertEqual(result["ci_max_jobs"], 2)
        self.assertEqual(start.call_count, 1)
        self.assertEqual(start.call_args.args[0]["ci_slot"], 1)
        self.assertEqual(start.call_args.args[0]["ci_memory_gib"], 32)

    def test_live_guest_disk_resize_keeps_the_busy_guest_and_sizes_the_next_one(self):
        config = capacity.settings(store.host_config(), ci="pr", maximum=2, vcpus=16, memory_gib=32, disk_gib=100)
        store.update_host(**dict(config, ci_enabled=True))
        store.atomic(store.data_dir() / "images/prepared.json", {"sha256": "a" * 64})
        busy = dict(slot=0, unit="vm-0", directory=str(self.root / "guest"), runner_id=100,
                    started_at=0, phase="ready", busy=True, run_id=42)
        store.atomic(vm.slot_file(config, "vm.json"), busy)
        with patch.object(host, "doctor", return_value=dict(readiness=dict(ci="ready"))), patch.object(github, "capacity_policy", return_value=dict(kinds=["pr"])), patch.object(host, "write_slices"), patch.object(host, "resources", return_value={}), patch.object(host, "worker_config"), patch.object(vm, "start", return_value={}) as start, patch.object(host, "install_service") as install, patch.object(vm, "retire") as retire, patch.object(host.native_runner, "prepare_for_ci", return_value=None):
            result = host.enable(ci="pr", disk_gib=capacity.PR_DISK_GIB)
            start.assert_not_called()
            retire.assert_not_called()
            install.assert_called_once_with(restart=False)
        self.assertTrue(result["ci_enabled"])
        self.assertEqual(store.host_config()["ci_disk_gib"], capacity.PR_DISK_GIB)
        self.assertEqual(capacity.jobs(store.host_config()), 2)
        self.assertEqual(store.read(vm.slot_file(config, "vm.json")), busy)
        self.assertEqual(capacity.guest_disk_gib(capacity.for_slot(store.host_config(), 1)), capacity.PR_DISK_GIB)
        # A different guest RAM shape still needs the drain.
        with self.assertRaisesRegex(store.FleetError, "Drain"):
            host.enable(ci="pr", memory_gib=64)

    def test_new_hosts_get_pr_sized_guest_disks_and_doctor_flags_smaller_ones(self):
        self.assertEqual(store.host_config()["ci_disk_gib"], capacity.PR_DISK_GIB)
        gib = 1024**3

        def checks(config):
            with (
                patch.object(capabilities, "resources", return_value=dict(cpus=88, memory_total=1024 * gib, memory_available=1024 * gib)),
                patch.object(capabilities, "run", return_value=subprocess.CompletedProcess([], 0, stdout="0")),
                patch.object(capabilities, "executable", return_value=None),
                patch.object(capabilities.os, "open", side_effect=PermissionError),
                patch("tauceti_fleet.native_runner.selected", return_value=False),
            ):
                return {c["name"]: c for c in capabilities.doctor(config, probe=False)["checks"]}

        small = checks(capacity.settings(store.host_config(), ci="both", disk_gib=100))["guest-disk"]
        self.assertEqual(small["status"], "warning")
        self.assertIn("--ci both --ci-disk-gib 200", small["remedy"])
        self.assertNotIn("guest-disk", checks(capacity.settings(store.host_config(), ci="pr")))
        self.assertNotIn("guest-disk", checks(capacity.settings(store.host_config(), ci="staging", disk_gib=64)))
        reserved = dict(capacity.settings(store.host_config(), ci="both", maximum=2, disk_gib=100), ci_staging_slots=2)
        self.assertNotIn("guest-disk", checks(reserved))
        protected = dict(capacity.settings(store.host_config(), ci="both", maximum=1, disk_gib=100),
                         ci_protected_slots={"0": dict(kind="docs", runner_group_id=9)})
        self.assertNotIn("guest-disk", checks(protected))

    def test_dropping_pr_from_a_reserved_host_is_live_and_retires_pr_runners_as_they_finish(self):
        config = capacity.settings(store.host_config(), ci="both", maximum=4, vcpus=16, memory_gib=32)
        store.update_host(**dict(config, ci_enabled=True, ci_staging_slots=1,
                                 ci_protected_slots={"3": {"kind": "queue-control", "runner_group_id": 6}}))
        store.atomic(store.data_dir() / "images/prepared.json", {"sha256": "a" * 64})
        for slot, busy in ((1, False), (2, True)):
            store.atomic(vm.slot_file({"ci_slot": slot}, "vm.json"),
                         dict(slot=slot, unit=f"vm-{slot}", directory=str(self.root / str(slot)), runner_id=100 + slot,
                              started_at=0, phase="ready", busy=busy, **({"run_id": 7} if busy else {})))
        with patch.object(host, "doctor", return_value=dict(readiness=dict(ci="ready"))), patch.object(github, "capacity_policy", return_value=dict(kinds=["pr", "staging", "queue-control"])), patch.object(host, "write_slices"), patch.object(host, "resources", return_value={}), patch.object(host, "worker_config"), patch.object(vm, "start", return_value={}) as start, patch.object(host, "install_service"):
            host.enable(ci="staging")
        start.assert_not_called()
        saved = store.host_config()
        self.assertEqual(saved["ci_kinds"], ["staging"])
        self.assertEqual([capacity.unused(saved, i) for i in range(4)], [False, True, True, False])
        inventory = [dict(id=101, status="online", busy=False), dict(id=102, status="online", busy=True)]
        with patch.object(host, "ci_service_state", return_value=(True, "healthy")), patch.object(vm, "retire") as retire, patch.object(vm, "start", return_value={}) as start:
            self.assertFalse(host.CISlot(1).step(saved, inventory=inventory, refresh=True, cooling=False))
            self.assertTrue(host.CISlot(2).step(saved, inventory=inventory, refresh=True, cooling=False)["busy"])
            host.CISlot(3).step(saved, inventory=inventory, refresh=True, cooling=False)
        self.assertEqual([c.args[1]["slot"] for c in retire.call_args_list], [1])
        self.assertEqual([c.args[0]["ci_kinds"] for c in start.call_args_list], [["queue-control"]])

    def _reserved_staging_host(self, **changes):
        config = capacity.settings(store.host_config(), ci="staging", maximum=2, vcpus=16, memory_gib=32)
        store.update_host(**dict(config, **dict(dict(ci_enabled=True, workers_enabled=True, ci_staging_slots=1,
                                 ci_protected_slots={"1": {"kind": "queue-control", "runner_group_id": 6}}), **changes)))
        store.atomic(store.data_dir() / "images/prepared.json", {"sha256": "a" * 64})
        # A busy guest in the reserved slot and a staging guest left in a slot above it.
        for slot in (0, 2):
            store.atomic(vm.slot_file({"ci_slot": slot}, "vm.json"),
                         dict(slot=slot, unit=f"vm-{slot}", directory=str(self.root / str(slot)), runner_id=100 + slot,
                              started_at=0, phase="ready", busy=True, run_id=7 + slot, ci_kinds=["staging"]))

    def _enable(self, kinds=("pr", "staging", "queue-control"), **arguments):
        with patch.object(host, "doctor", return_value=dict(readiness=dict(ci="ready", workers="ready"))), patch.object(github, "capacity_policy", return_value=dict(kinds=list(kinds), groups={"queue-control": 6})), patch.object(host, "write_slices"), patch.object(host, "resources", return_value={}), patch.object(host, "worker_config"), patch.object(vm, "start", return_value={}) as start, patch.object(vm, "retire") as retire, patch.object(host, "install_service"), patch.object(host.native_runner, "prepare_for_ci", return_value=None):
            result = host.enable(**arguments)
        start.assert_not_called()
        retire.assert_not_called()
        return result

    def test_adding_pr_to_a_reserved_staging_host_is_live_and_keeps_the_reservation(self):
        self._reserved_staging_host()
        before = {slot: store.read(vm.slot_file({"ci_slot": slot}, "vm.json")) for slot in (0, 2)}
        result = self._enable(ci="both", maximum=4)
        self.assertEqual(result["ci_kinds"], ["pr", "staging"])
        saved = store.host_config()
        self.assertTrue(saved["ci_enabled"])
        self.assertTrue(saved["workers_enabled"])
        self.assertEqual((capacity.jobs(saved), capacity.staging_slots(saved)), (4, 1))
        self.assertEqual([capacity.for_slot(saved, i)["ci_kinds"] for i in range(4)],
                         [["staging"], ["queue-control"], ["pr", "staging"], ["pr", "staging"]])
        self.assertTrue(capacity.for_slot(saved, 0)["ci_staging_reserved"])
        self.assertEqual([capacity.unused(saved, i) for i in range(4)], [False] * 4)
        self.assertEqual({slot: store.read(vm.slot_file({"ci_slot": slot}, "vm.json")) for slot in (0, 2)}, before)
        inventory = [dict(id=100, status="online", busy=True), dict(id=102, status="online", busy=True)]
        with patch.object(host, "ci_service_state", return_value=(True, "healthy")), patch.object(vm, "retire") as retire, patch.object(vm, "start", return_value={}) as start:
            for slot in (0, 2):
                self.assertTrue(host.CISlot(slot).step(saved, inventory=inventory, refresh=True, cooling=False)["busy"])
            host.CISlot(3).step(saved, inventory=inventory, refresh=True, cooling=False)
        retire.assert_not_called()
        self.assertEqual([c.args[0]["ci_kinds"] for c in start.call_args_list], [["pr", "staging"]])

    def test_adding_pr_to_a_staging_host_whose_slots_are_all_protected_is_live(self):
        config = capacity.settings(store.host_config(), ci="staging", maximum=1, vcpus=16, memory_gib=32)
        store.update_host(**dict(config, ci_enabled=True, workers_enabled=True,
                                 ci_protected_slots={"0": {"kind": "nightly", "runner_group_id": 8}}))
        store.atomic(store.data_dir() / "images/prepared.json", {"sha256": "a" * 64})
        with patch.object(host, "doctor", return_value=dict(readiness=dict(ci="ready", workers="ready"))), patch.object(github, "capacity_policy", return_value=dict(kinds=["pr", "staging", "nightly"], groups={"nightly": 8})), patch.object(host, "write_slices"), patch.object(host, "resources", return_value={}), patch.object(host, "worker_config"), patch.object(vm, "start", return_value={}) as start, patch.object(vm, "retire") as retire, patch.object(host, "install_service"), patch.object(host.native_runner, "prepare_for_ci", return_value=None):
            host.enable(ci="both", maximum=3)
        start.assert_not_called()
        retire.assert_not_called()
        saved = store.host_config()
        self.assertEqual([capacity.for_slot(saved, i)["ci_kinds"] for i in range(3)],
                         [["nightly"], ["pr", "staging"], ["pr", "staging"]])
        # With an ordinary staging slot and no reservation, that slot's class would change.
        store.update_host(ci_kinds=["staging"], ci_max_jobs=2)
        with self.assertRaisesRegex(store.FleetError, "Drain"):
            host.enable(ci="both", maximum=3)

    def test_adding_pr_to_a_staging_host_still_needs_a_drain_unless_only_widening_a_reservation(self):
        self._reserved_staging_host()
        for arguments in (dict(ci="both", memory_gib=64), dict(ci="both", disk_gib=64)):
            with self.assertRaisesRegex(store.FleetError, "Drain"):
                host.enable(**arguments)
        with self.assertRaisesRegex(store.FleetError, "require staging"):
            host.enable(ci="pr")
        store.update_host(ci_protected_slots={})
        with self.assertRaisesRegex(store.FleetError, "Drain"):
            host.enable(ci="both", maximum=1)
        store.update_host(ci_staging_slots=0)
        with self.assertRaisesRegex(store.FleetError, "Drain"):
            host.enable(ci="both", maximum=4)

    def test_adding_pr_live_needs_the_broker_to_allow_pr_and_changes_nothing_otherwise(self):
        self._reserved_staging_host()
        before = store.host_config()
        with self.assertRaisesRegex(store.FleetError, "enrollment policy"):
            self._enable(kinds=("staging", "queue-control"), ci="both", maximum=4)
        self.assertEqual(store.host_config(), before)

    def test_widening_keeps_infra_slots_on_top(self):
        self._reserved_staging_host(ci_max_jobs=4, ci_protected_slots={
            "1": {"kind": "queue-control", "runner_group_id": 6}, "3": {"kind": "infra", "runner_group_id": 9}})
        before = store.host_config()
        with self.assertRaisesRegex(store.FleetError, "infra-slots --pr-slots"):
            self._enable(kinds=("pr", "staging", "queue-control", "infra"), ci="both", maximum=5)
        self.assertEqual(store.host_config(), before)
        self._enable(kinds=("pr", "staging", "queue-control", "infra"), ci="both")
        saved = store.host_config()
        self.assertEqual([capacity.for_slot(saved, i)["ci_kinds"] for i in range(4)],
                         [["staging"], ["queue-control"], ["pr", "staging"], ["infra"]])

    def test_dropping_pr_live_is_not_blocked_by_low_available_memory(self):
        self._reserved_staging_host()
        self._enable(ci="both", maximum=4)
        blocked = dict(readiness=dict(ci="blocked", workers="ready"),
                       checks=[dict(name="available-memory-headroom", roles=["ci"], status="blocked")])
        with patch.object(host, "doctor", return_value=blocked):
            with self.assertRaisesRegex(store.FleetError, "available-memory-headroom"):
                host.enable(ci="both", maximum=5)
            with patch.object(github, "capacity_policy", return_value=dict(kinds=["pr", "staging", "queue-control"], groups={"queue-control": 6})), patch.object(host, "write_slices"), patch.object(host, "resources", return_value={}), patch.object(host, "worker_config"), patch.object(vm, "start", return_value={}), patch.object(vm, "retire"), patch.object(host, "install_service"), patch.object(host.native_runner, "prepare_for_ci", return_value=None):
                host.enable(ci="staging")
        self.assertEqual(capacity.kinds(store.host_config()), ["staging"])

    def _blocked(self, *names):
        return dict(readiness=dict(ci="blocked", workers="ready"),
                    checks=[dict(name=name, roles=["ci"], status="blocked") for name in names])

    def _enable_staging_with(self, doctor):
        with patch.object(host, "doctor", return_value=doctor), patch.object(github, "capacity_policy", return_value=dict(kinds=["pr", "staging", "queue-control"], groups={"queue-control": 6})), patch.object(host, "write_slices"), patch.object(host, "resources", return_value={}), patch.object(host, "worker_config"), patch.object(vm, "start", return_value={}) as start, patch.object(vm, "retire"), patch.object(host, "install_service"), patch.object(host.native_runner, "prepare_for_ci", return_value=None) as prepare:
            try:
                return host.enable(ci="staging")
            finally:
                self.calls = (start.call_count, prepare.call_count)

    def test_dropping_pr_live_still_refuses_other_blocked_checks(self):
        self._reserved_staging_host()
        self._enable(ci="both", maximum=4)
        before = store.host_config()
        for names in (("ci-isolation-smoke",), ("available-memory-headroom", "ci-image-tools")):
            with self.assertRaisesRegex(store.FleetError, names[-1]):
                self._enable_staging_with(self._blocked(*names))
            self.assertEqual(self.calls, (0, 0))
            self.assertEqual(store.host_config(), before)

    def test_dropping_pr_with_a_new_memory_budget_keeps_the_memory_check(self):
        self._reserved_staging_host(ci_memory_budget_gib=32)
        self._enable(ci="both", maximum=4)
        before = store.host_config()
        with patch.object(host, "doctor", return_value=self._blocked("available-memory-headroom")):
            with self.assertRaisesRegex(store.FleetError, "available-memory-headroom"):
                host.enable(ci="staging", memory_budget_gib=96)
        self.assertEqual(store.host_config(), before)
        self._enable_staging_with(self._blocked("available-memory-headroom"))
        self.assertEqual(capacity.kinds(store.host_config()), ["staging"])
        self.assertEqual(store.host_config().get("ci_memory_budget_gib"), 32)

    def test_narrowing_a_disabled_or_draining_host_keeps_every_activation_check(self):
        self._reserved_staging_host()
        self._enable(ci="both", maximum=4)
        for state in (dict(ci_enabled=False), dict(ci_enabled=False, draining=True), dict(draining=True)):
            store.update_host(ci_enabled=True, draining=False)
            store.update_host(**state)
            before = store.host_config()
            for names in (("ci-isolation-smoke",), ("ci-image-tools",), ("available-memory-headroom",)):
                with self.assertRaisesRegex(store.FleetError, f"Cannot enable ci: {names[0]}"):
                    self._enable_staging_with(self._blocked(*names))
                self.assertEqual(self.calls, (0, 0))
                saved = store.host_config()
                self.assertEqual(saved, before)
                self.assertEqual(capacity.kinds(saved), ["pr", "staging"])

    def test_ci_is_prepared_and_enabled_live_on_a_host_running_workers(self):
        store.update_host(workers_enabled=True, ci_broker_url=broker.DEFAULT_URL, runner_group_id=3)
        store.atomic(store.data_dir() / "images/prepared.json", {"sha256": "a" * 64})
        with patch("tauceti_fleet.update.latest_worker_revision", return_value="b" * 40), \
                patch("tauceti_fleet.update.stage_worker", return_value=self.root / "venv"), \
                patch("tauceti_fleet.update.symlink"), patch.object(vm, "prepare_image", return_value={"sha256": "a" * 64}), \
                patch.object(host.native_runner, "prepare_for_ci", return_value=None), patch.object(vm, "smoke", return_value={}):
            self.assertEqual(host.prepare()["worker_revision"], "b" * 40)
        store.update_host(ci_max_jobs=1, ci_protected_slots={"0": dict(kind="docs", runner_group_id=9)})
        policy = dict(kinds=["staging", "docs"], groups={"docs": 9})
        with patch.object(host, "doctor", return_value=dict(readiness=dict(ci="ready", workers="ready"))), \
                patch.object(github, "capacity_policy", return_value=policy), patch.object(host, "write_slices"), \
                patch.object(host, "resources", return_value={}), patch.object(host, "worker_config"), \
                patch.object(vm, "start", return_value={}) as start, patch.object(host, "install_service"):
            result = host.enable(ci="staging", maximum=1)
        self.assertTrue(result["ci_enabled"])
        self.assertTrue(result["workers_enabled"])
        self.assertEqual([c.args[0]["ci_slot"] for c in start.call_args_list], [0])
        self.assertEqual(capacity.for_slot(store.host_config(), 0)["ci_kinds"], ["docs"])

    def test_preparation_guests_wait_for_room_under_the_shared_ceiling(self):
        with patch.object(vm, "start_memory_available", return_value=4 * 1024**3):
            with self.assertRaisesRegex(store.FleetError, "Retry"):
                vm.require_helper_memory()
        for available in (None, 8 * 1024**3):
            with patch.object(vm, "start_memory_available", return_value=available):
                vm.require_helper_memory()

    def test_changing_ci_classes_still_needs_a_drain_once_ci_runs(self):
        store.update_host(workers_enabled=True, ci_enabled=True, ci_kinds=["staging"], ci_max_jobs=2)
        with self.assertRaisesRegex(store.FleetError, "Drain"):
            host.enable(ci="pr")
        with self.assertRaisesRegex(store.FleetError, "Drain"):
            host.prepare()

    def test_live_enable_keeps_the_existing_controller_running(self):
        with patch.object(host, "units", return_value=self.root), patch.object(host, "run") as run:
            host.install_service(restart=False)
        self.assertIn(["systemctl", "--user", "enable", "--now", "tauceti-fleet.service"], [c.args[0] for c in run.call_args_list])
        self.assertFalse(any("restart" in c.args[0] for c in run.call_args_list))

    def test_ci_slice_uses_shared_parent_capacity_instead_of_sum_of_guest_shapes(self):
        gib = 1024**3
        config = capacity.settings(store.host_config(), ci="both", maximum=2, vcpus=16, memory_gib=32)
        with patch.object(host, "units", return_value=self.root), patch.object(host, "run", return_value=subprocess.CompletedProcess([], 0, stdout="0")):
            host.write_slices(config, dict(memory_total=128 * gib, memory_available=120 * gib))
        maximum = 128 * gib - int(128 * gib * .1) - gib
        self.assertIn(f"MemoryMax={maximum}", (self.root / "tauceti-fleet-ci.slice").read_text())

    def test_temporary_low_availability_cannot_freeze_a_small_hard_limit(self):
        gib = 1024**3
        config = capacity.settings(store.host_config(), ci="both", maximum=2, vcpus=16, memory_gib=32)
        def current(args, **kwargs):
            charged = 68 * gib if "tauceti-fleet-ci.slice" in args else int(.8 * gib)
            return subprocess.CompletedProcess([], 0, stdout=str(charged))
        with patch.object(host, "units", return_value=self.root), patch.object(host, "run", side_effect=current), patch.object(host, "worker_statuses", return_value=[dict(alive=True, state="working")]):
            low = host.write_slices(config, dict(memory_total=128 * gib, memory_available=13 * gib))
            recovered = host.write_slices(config, dict(memory_total=128 * gib, memory_available=90 * gib))
        self.assertEqual(low, recovered)
        self.assertGreater(low, 40 * gib)

    def test_live_slot_increase_keeps_workers_using_shared_capacity(self):
        gib = 1024**3
        config = capacity.settings(store.host_config(), ci="both", maximum=2, memory_gib=32)
        def current(args, **kwargs):
            value = 60 * gib if "MemoryMax" in args else 2 * gib
            return subprocess.CompletedProcess([], 0, stdout=str(value))
        with patch.object(host, "units", return_value=self.root), patch.object(host, "run", side_effect=current), patch.object(host, "worker_statuses", return_value=[dict(alive=True)]):
            maximum = host.write_slices(config, dict(memory_total=128 * gib, memory_available=90 * gib))
            self.assertGreater(maximum, 100 * gib)
            self.assertGreater(maximum, 2 * gib)
            with patch.object(host, "run", return_value=subprocess.CompletedProcess([], 0, stdout=str(60 * gib))):
                self.assertEqual(host.write_slices(config, dict(memory_total=128 * gib, memory_available=90 * gib)), maximum)

    def test_pending_cleanup_respects_backoff_after_ambiguous_registration(self):
        slot = host.CISlot(1)
        config = dict(store.host_config(), ci_max_jobs=2)
        with patch.object(vm, "cancel_registration", side_effect=store.FleetError("uncertain")) as cleanup:
            with self.assertRaises(store.FleetError):
                slot.step(config, inventory=[], refresh=True, cooling=False)
            slot.step(config, inventory=[], refresh=True, cooling=False)
            self.assertEqual(cleanup.call_count, 1)

    def test_pr_candidate_timeout_does_not_cool_staging_but_trusted_setup_fault_does(self):
        job = dict(conclusion="timed_out", steps=[dict(name=ci.BUILD, conclusion="timed_out")])
        self.assertFalse(ci.classify(job, kind="pr", host_health="healthy")["cooldown"])
        job["steps"] = [dict(name="Install trusted dependencies", conclusion="failure")]
        self.assertTrue(ci.classify(job, kind="pr", host_health="healthy")["cooldown"])

    def test_drained_slot_cleanup_does_not_delay_fresh_guest_admission(self):
        slot = host.CISlot(1)
        config = dict(store.host_config(), ci_max_jobs=2)
        slot.step(config, inventory=[], refresh=True, cooling=False)
        with patch.object(vm, "start", return_value={}) as start:
            slot.step(dict(config, ci_enabled=True), inventory=[], refresh=False, cooling=False)
        start.assert_called_once()

    def test_pr_toolchain_dependent_helpers_cannot_cool_shared_staging_capacity(self):
        for name in ("Prepare trusted read-only Lean watchdog", "Build the trusted environment-lint driver"):
            job = dict(conclusion="failure", steps=[dict(name=name, conclusion="failure")])
            self.assertFalse(ci.classify(job, kind="pr", host_health="healthy")["cooldown"])

    def test_disabled_slot_cancels_an_unlaunched_intent_without_creating_a_runner(self):
        config = dict(store.host_config(), ci_broker_url=broker.DEFAULT_URL, ci_max_jobs=1)
        path = vm.slot_file({"ci_slot": 1}, "ci-registration.json")
        store.atomic(path, dict(instance="a" * 16))
        with patch.object(broker, "request", return_value=dict(retired=True)) as request, patch.object(vm, "start", side_effect=AssertionError("Drain must not mint a runner")):
            host.CISlot(1).step(config, inventory=[], refresh=True, cooling=False)
        self.assertFalse(path.exists())
        self.assertEqual(request.call_args.args[1], "/v1/slots/1/cancel-registration")
