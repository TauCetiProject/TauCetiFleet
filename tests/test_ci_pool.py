import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import fleet_test_home  # noqa: F401  # isolates HOME, XDG and systemctl; keep before project imports

from tauceti_fleet import capacity, ci_pool, github, host, store, vm


class Pool(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        env = patch.dict(os.environ, {"TAUCETI_FLEET_STATE": str(self.root)})
        env.start()
        self.addCleanup(env.stop)
        self.config = dict(ci_enabled=True, ci_max_jobs=8, ci_staging_slots=1,
                           ci_kinds=["pr", "staging"], ci_idle_pool=True)

    def test_cap_reduction_counts_busy_guests_above_new_slot_range(self):
        values = [dict(slot=i, runner_id=i + 100, busy=True) for i in range(10, 19)]
        values += [dict(slot=i, runner_id=i + 100) for i in range(8)]
        self.assertEqual(ci_pool.plan(self.config, values, [], dict(queued=[])), set(range(10, 19)))

    def test_empty_host_keeps_reserved_staging_and_one_general_spare(self):
        self.assertEqual(ci_pool.plan(self.config, [], [], dict(queued=[])), {0, 1})
        values = [dict(slot=i, runner_id=i + 100, busy=True) for i in range(7)]
        self.assertEqual(ci_pool.plan(self.config, values, [], dict(queued=[])), set(range(8)))

    def test_github_busy_observation_counts_even_before_local_hook(self):
        values = [dict(slot=i, runner_id=i + 100) for i in range(8)]
        inventory = [dict(id=i + 100, busy=True) for i in range(1, 8)]
        self.assertEqual(ci_pool.plan(self.config, values, inventory, dict(queued=[])), set(range(8)))

    def test_idle_shutdown_preserves_queued_assignments_without_mutating_labels(self):
        value = dict(instance="a", runner_id=100)
        own = dict(labels=[dict(name=n) for n in ("self-hosted", "fleet-instance-a", "tauceti-fleet-pr")])
        observation = dict(observed_at=time.time(), queued=[])
        self.assertTrue(ci_pool.idle_ready(value, own, observation))
        observation["queued"] = [{"self-hosted", "fleet-instance-a", "tauceti-fleet-pr"}]
        self.assertFalse(ci_pool.idle_ready(value, own, observation))
        self.assertFalse(ci_pool.idle_ready(value, dict(own, busy=True), dict(queued=[])))

    def test_idle_delete_rejection_never_stops_vm_or_native_runner(self):
        for runtime in ("vm", "native-disk"):
            with self.subTest(runtime=runtime):
                value = dict(slot=2, instance="a", runtime=runtime, runner_id=100, unit="runner",
                             directory=str(self.root / "vms/a"), ci_kinds=["pr"], routing_labels=["fleet-instance-a"])
                store.atomic(vm.slot_file(dict(ci_slot=2), "vm.json"), value)
                with patch.object(github, "retire_runner", side_effect=store.FleetError("busy")), patch.object(vm, "run") as stop:
                    with self.assertRaises(store.FleetError):
                        vm.retire_idle(self.config, value)
                    stop.assert_not_called()
                    self.assertEqual(store.read(vm.slot_file(dict(ci_slot=2), "vm.json")), value)

    def test_idle_native_retirement_deregisters_before_stop_and_cleanup(self):
        from tauceti_fleet import native_runner

        directory = self.root / "vms" / ("a" * 16)
        directory.mkdir(parents=True)
        value = dict(slot=2, instance=directory.name, runtime="native-disk", runner_id=100,
                     unit="native.service", directory=str(directory), ci_kinds=["pr"], routing_labels=["fleet-instance-a"])
        receipt = vm.slot_file(dict(ci_slot=2), "vm.json")
        store.atomic(receipt, value)
        operations = []
        with (patch.object(github, "retire_runner", side_effect=lambda *_: operations.append("deregister")),
              patch.object(vm, "run", side_effect=lambda argv, **_: operations.append(argv[2])),
              patch.object(native_runner, "cleanup", side_effect=lambda *_a, **_k: operations.append("cleanup") or True)):
            self.assertTrue(vm.retire_idle(self.config, value))
        self.assertEqual(operations, ["deregister", "stop", "reset-failed", "cleanup"])
        self.assertFalse(receipt.exists())

    def test_assigned_high_slot_uses_capacity_before_it_is_marked_busy(self):
        values = [dict(slot=i, runner_id=i + 100, busy=True) for i in range(1, 8)]
        values.append(dict(slot=12, runner_id=112))
        inventory = [dict(id=112, labels=[dict(name="fleet-instance-a")])]
        observation = dict(queued=[{"fleet-instance-a"}])
        self.assertEqual(ci_pool.plan(self.config, values, inventory, observation), set(range(1, 8)) | {12})

    def test_unknown_queue_blocks_growth_and_preserves_existing_guests(self):
        self.assertEqual(ci_pool.plan(self.config, [], [], None), set())
        self.assertEqual(ci_pool.plan(self.config, [dict(slot=12)], [], None), {12})

    def test_deleted_instance_is_resurrected_when_a_racing_picker_targets_it(self):
        value = dict(instance="a" * 16, ci_kinds=["pr", "staging"],
                     routing_labels=["self-hosted", "fleet-instance-" + "a" * 16])
        ci_pool.remember(value)
        queued = dict(queued=[set(value["routing_labels"])])
        records = ci_pool.recoveries([], queued)
        self.assertEqual(len(records), 1)
        slots = ci_pool.recovery_slots(self.config, [], [], queued, records)
        self.assertEqual(set(slots), {1})
        self.assertEqual(slots[1]["instance"], value["instance"])
        desired = ci_pool.plan(self.config, [], [], queued, slots, True)
        self.assertEqual(desired, {0, 1})
        self.assertEqual(ci_pool.recoveries([dict(instance=value["instance"])], queued), [])
        self.assertEqual(ci_pool.recoveries([], dict(queued=[])), [])

    def test_recovery_waits_for_global_capacity_and_does_not_steal_staging_slot(self):
        record = dict(instance="a" * 16, ci_kinds=["pr", "staging"])
        busy = [dict(slot=i, runner_id=i + 100, busy=True) for i in range(1, 8)]
        self.assertEqual(ci_pool.recovery_slots(self.config, busy, [], dict(queued=[]), [record]), {})
        busy.pop()
        self.assertEqual(set(ci_pool.recovery_slots(self.config, busy, [], dict(queued=[]), [record])), {7})

    def test_recovery_start_uses_original_instance_and_job_classes(self):
        config = dict(self.config, ci_vcpus=16, ci_memory_gib=32)
        recovery = dict(instance="a" * 16, ci_kinds=["pr"])
        with patch.object(vm, "start", return_value={}) as start:
            host.CISlot(2).step(config, inventory=[], refresh=False, cooling=False,
                                admitted=True, reservations=dict(queued=[]), recovery=recovery)
            self.assertEqual(start.call_args.args[0]["ci_recover_instance"], recovery["instance"])
            self.assertEqual(start.call_args.args[0]["ci_kinds"], ["pr"])

    def test_no_observation_never_retires(self):
        self.assertFalse(ci_pool.idle_ready({}, {}, None))


class PriorityRegistration(unittest.TestCase):
    """While priority PR builds wait, freed general PR slots register runners only they can take."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        env = patch.dict(os.environ, {"TAUCETI_FLEET_STATE": str(self.root)})
        env.start()
        self.addCleanup(env.stop)
        self.config = dict(ci_enabled=True, ci_max_jobs=8, ci_staging_slots=1, ci_kinds=["pr", "staging"],
                           ci_protected_slots={"7": dict(kind="queue-control", runner_group_id=6)})

    priority = {"self-hosted", "linux", "x64", "tauceti-fleet-pr-priority"}
    ordinary = {"self-hosted", "linux", "x64", "tauceti-fleet-pr"}

    def test_waiting_priority_builds_not_covered_by_spare_priority_guests(self):
        observation = dict(queued=[self.priority, self.priority, self.ordinary, {"TAUCETI-FLEET-PR-PRIORITY"}])
        self.assertEqual(ci_pool.priority_waiting(observation), 3)
        self.assertEqual(ci_pool.priority_waiting(None), 0)
        values = [dict(ci_priority_only=True), dict(ci_priority_only=True, busy=True), dict(), {}]
        pr = dict(self.config, ci_kinds=["pr"], ci_staging_slots=0, **{capacity.PRIORITY_MAX: 8})
        self.assertEqual(ci_pool.priority_wanted(pr, values, observation), 2)
        self.assertEqual(ci_pool.priority_wanted(pr, values, dict(queued=[self.ordinary])), 0)
        self.assertEqual(ci_pool.priority_wanted(pr, [], None), 0)
        # A host without priority-capable slots never asks, whatever waits.
        self.assertEqual(ci_pool.priority_wanted(self.config, [], observation), 0)

    def test_default_bound_is_half_the_priority_capable_pr_slots(self):
        def bound(jobs, **settings):
            return ci_pool.priority_max(dict(ci_enabled=True, ci_max_jobs=jobs, ci_kinds=["pr"], **settings))

        # chungus5: 15 PR slots, so 7 priority-only runners at most and 8 for ordinary builds.
        self.assertEqual(bound(15), 7)
        self.assertEqual([bound(n) for n in (1, 2, 3, 4)], [1, 1, 1, 2])
        # Protected slots are not priority-capable and do not count.
        protected = {str(i): dict(kind="infra", runner_group_id=6) for i in range(10, 15)}
        self.assertEqual(bound(15, ci_protected_slots=protected), 5)
        # Mixed PR and staging, staging-only, and reserved slots never register priority-only runners.
        self.assertEqual(ci_pool.priority_max(self.config), 0)
        self.assertEqual(ci_pool.priority_max(dict(self.config, ci_kinds=["staging"])), 0)

    def test_slot_count_matches_priority_slot(self):
        protected = {str(i): dict(kind="infra", runner_group_id=6) for i in range(10, 15)}
        for config in (dict(ci_max_jobs=15, ci_kinds=["pr"]), dict(ci_max_jobs=15, ci_kinds=["pr"], ci_protected_slots=protected),
                       self.config, dict(self.config, ci_kinds=["staging"]), dict(self.config, ci_kinds=["pr"], ci_staging_slots=0)):
            self.assertEqual(ci_pool.priority_slot_count(config),
                             sum(ci_pool.priority_slot(config, i) for i in range(config["ci_max_jobs"])))
        self.assertEqual(ci_pool.priority_slot_count(dict(ci_max_jobs=2, ci_kinds=["pr"], ci_protected_slots=[])), 0)

    def test_pending_priority_registrations_hold_a_place(self):
        config = dict(ci_max_jobs=4, ci_kinds=["pr"], ci_broker_url="https://broker.example")
        guest = dict(instance="a" * 16, ci_priority_only=True, busy=True)
        intents = [dict(instance="a" * 16, priority_only=True), dict(instance="b" * 16, priority_only=True),
                   dict(instance="c" * 16), {}]
        records = ci_pool.priority_records(config, [guest, {}, {}, {}], intents)
        self.assertEqual(records, [guest, dict(ci_priority_only=True, instance="b" * 16), {}, {}])
        # The bound is 2: the busy guest and the pending registration fill it.
        self.assertEqual(ci_pool.priority_wanted(config, records, dict(queued=[self.priority] * 5)), 0)
        # Without a broker vm.start ignores registration files.
        self.assertEqual(ci_pool.priority_records(dict(config, ci_broker_url=None), [{}], intents[1:2]), [{}])

    def test_setting_bounds_within_the_pr_slots_and_falls_back_when_invalid(self):
        def bound(value):
            return ci_pool.priority_max(dict(ci_enabled=True, ci_max_jobs=15, ci_kinds=["pr"],
                                             **{capacity.PRIORITY_MAX: value}))

        self.assertEqual([bound(v) for v in (0, 3, 15, 40)], [0, 3, 15, 15])
        self.assertEqual(bound(None), 7)
        for invalid in (-1, "3", 2.0, True):
            self.assertEqual(bound(invalid), 7)
            with self.assertRaises(store.FleetError):
                capacity.validate_priority_max({capacity.PRIORITY_MAX: invalid})
        capacity.validate_priority_max({})
        capacity.validate_priority_max({capacity.PRIORITY_MAX: None})
        capacity.validate_priority_max({capacity.PRIORITY_MAX: 0})

    def test_every_priority_only_guest_counts_against_the_bound(self):
        chungus = dict(ci_enabled=True, ci_max_jobs=15, ci_kinds=["pr"])
        waiting = dict(queued=[self.priority] * 20)
        busy, idle = dict(ci_priority_only=True, busy=True), dict(ci_priority_only=True)
        self.assertEqual(ci_pool.priority_wanted(chungus, [], waiting), 7)
        self.assertEqual(ci_pool.priority_wanted(chungus, [busy] * 7 + [{}] * 8, waiting), 0)
        self.assertEqual(ci_pool.priority_wanted(chungus, [busy] * 5 + [idle] + [{}] * 9, waiting), 1)
        # Over the bound (for example just after it was lowered) asks for none, and retires none.
        self.assertEqual(ci_pool.priority_wanted(chungus, [busy] * 13 + [{}] * 2, waiting), 0)
        # Idle priority-only guests still cover waiting builds first.
        self.assertEqual(ci_pool.priority_wanted(chungus, [idle] * 2, dict(queued=[self.priority] * 2)), 0)
        self.assertEqual(ci_pool.priority_wanted(dict(chungus, **{capacity.PRIORITY_MAX: 0}), [], waiting), 0)

    def test_only_general_pr_only_slots_register_priority_only_runners(self):
        pr = dict(self.config, ci_kinds=["pr"], ci_staging_slots=0)
        self.assertEqual([i for i in range(8) if ci_pool.priority_slot(pr, i)], list(range(7)))
        # Mixed PR and staging slots keep their staging capacity.
        for kinds in (["pr", "staging"], ["staging"]):
            self.assertFalse(any(ci_pool.priority_slot(dict(self.config, ci_kinds=kinds), i) for i in range(8)))

    def test_observation_refreshes_first_and_falls_back_to_the_cache(self):
        config = dict(self.config, ci_kinds=["pr"], ci_staging_slots=0, github_state_token_file="t")
        fresh = dict(complete=True, fleet_queue_version=1, observed_at=time.time() * 1000,
                     queued_fleet=[sorted(self.priority)])
        with patch.object(ci_pool, "reservations", return_value=dict(queued=[])) as cached, \
                patch.object(ci_pool.ci_overview, "fetch", return_value=fresh) as refresh:
            self.assertIsNone(ci_pool.priority_observation(dict(config, github_state_token_file=None)))
            self.assertIsNone(ci_pool.priority_observation(dict(config, ci_kinds=["pr", "staging"])))
            refresh.assert_not_called()
            self.assertEqual(ci_pool.priority_observation(config)["queued"], [self.priority])
            self.assertIn("/v1/runner-capacity?", refresh.call_args.args[0])
            cached.assert_not_called()
            for answer in (TimeoutError(), dict(fresh, complete=False), dict(fresh, observed_at=0), dict(fresh, fleet_queue_version=None)):
                refresh.side_effect = answer if isinstance(answer, Exception) else None
                refresh.return_value = answer
                self.assertEqual(ci_pool.priority_observation(config), dict(queued=[]))
        self.assertEqual(cached.call_count, 4)

    def test_idle_priority_only_guest_is_surplus_after_its_grace(self):
        now = 1000.0
        value = dict(ci_priority_only=True, online_observed_at=now - ci_pool.PRIORITY_IDLE_SECONDS)
        online = dict(status="online", busy=False)
        self.assertTrue(ci_pool.priority_surplus(value, online, now))
        self.assertFalse(ci_pool.priority_surplus(value, online, now - 1))
        self.assertFalse(ci_pool.priority_surplus(dict(value, busy=True), online, now))
        self.assertFalse(ci_pool.priority_surplus(value, dict(online, busy=True), now))
        self.assertFalse(ci_pool.priority_surplus(value, dict(online, status="offline"), now))
        self.assertFalse(ci_pool.priority_surplus(dict(value, ci_priority_only=False), online, now))
        self.assertFalse(ci_pool.priority_surplus(dict(ci_priority_only=True), online, now))

    def test_surplus_priority_guest_is_retired_even_without_a_pool_observation(self):
        now = time.time()
        value = dict(slot=2, instance="a" * 16, runner_id=100, unit="guest.service", ci_kinds=["pr"], ci_priority_only=True,
                     started_at=now - 300, online_observed_at=now - 200, phase="ready")
        store.atomic(vm.slot_file(dict(ci_slot=2), "vm.json"), value)
        config = dict(self.config, ci_kinds=["pr"], ci_staging_slots=0, ci_idle_pool=True, ci_vcpus=16, ci_memory_gib=32)
        slot = host.CISlot(2)
        with patch.object(host, "ci_service_state", return_value=(True, "healthy")), \
                patch.object(host.socket, "socket", side_effect=OSError()), \
                patch.object(vm, "retire_idle", return_value=False) as retire, patch.object(vm, "start", return_value={}):
            slot.step(config, inventory=[dict(id=100, status="online", busy=False, labels=[])], refresh=True,
                      cooling=False, admitted=True, reservations=None, priority_only=True)
        retire.assert_called_once()
        # Cleanup still in progress counts as a retirement for the ordinary next guest.
        self.assertGreater(slot.priority_retired_at, now - 1)

    def test_slot_start_requests_priority_only_unless_recovering_or_recently_retired(self):
        config = dict(self.config, ci_kinds=["pr"], ci_staging_slots=0, ci_vcpus=16, ci_memory_gib=32)
        with patch.object(vm, "start", return_value={}) as start:
            slot = host.CISlot(2)
            slot.step(config, inventory=[], refresh=False, cooling=False, admitted=True, priority_only=True)
            self.assertTrue(start.call_args.args[0]["ci_priority_only"])
            slot.next_vm = 0
            slot.step(config, inventory=[], refresh=False, cooling=False, admitted=True)
            self.assertNotIn("ci_priority_only", start.call_args.args[0])
            slot.next_vm, slot.priority_retired_at = 0, time.time()
            slot.step(config, inventory=[], refresh=False, cooling=False, admitted=True, priority_only=True)
            self.assertNotIn("ci_priority_only", start.call_args.args[0])
            recovery = dict(instance="a" * 16, ci_kinds=["pr"])
            host.CISlot(3).step(config, inventory=[], refresh=False, cooling=False, admitted=True,
                                recovery=recovery, priority_only=True)
            self.assertNotIn("ci_priority_only", start.call_args.args[0])

    def test_local_labels_match_the_broker(self):
        config = dict(machine_id="a" * 32, ci_kinds=["pr"])
        name = "fleet-aaaaaaaaaaaa-" + "b" * 16
        self.assertEqual(github.runner_labels(config, name)[-2:], ["tauceti-fleet-pr", "tauceti-fleet-pr-priority"])
        self.assertEqual(github.runner_labels(dict(config, ci_priority_only=True), name)[-1:], ["tauceti-fleet-pr-priority"])
        self.assertNotIn("tauceti-fleet-pr", github.runner_labels(dict(config, ci_priority_only=True), name))
        self.assertNotIn("tauceti-fleet-pr-priority", github.runner_labels(dict(config, ci_kinds=["staging"]), name))



class PriorityMaxSetting(unittest.TestCase):
    """`tauceti-fleet priority-max` changes host.json live and touches no guest or admission."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        environment = patch.dict(os.environ, {"TAUCETI_FLEET_" + key.upper(): str(self.root / key)
                                             for key in ("config", "state", "data")})
        environment.start()
        self.addCleanup(environment.stop)
        store.update_host(ci_enabled=True, workers_enabled=True, max_workers=20, ci_max_jobs=15, ci_kinds=["pr"])

    def test_set_show_and_restore_the_default_live(self):
        guest = dict(slot=3, instance="a" * 16, runner_id=7, busy=True, ci_kinds=["pr"], ci_priority_only=True)
        store.atomic(vm.slot_file({"ci_slot": 3}, "vm.json"), guest)
        store.atomic(vm.slot_file({"ci_slot": 4}, "ci-registration.json"),
                     dict(instance="b" * 16, ci_kinds=["pr"], priority_only=True))
        store.update_host(ci_broker_url="https://broker.example")
        with patch.object(host, "run") as run, patch.object(vm, "retire") as retire, \
                patch.object(vm, "retire_idle") as retire_idle:
            shown = host.rpc(dict(action="priority-max"))
            lowered = host.rpc(dict(action="priority-max", maximum=0))
            restored = host.rpc(dict(action="priority-max", default=True))
        run.assert_not_called()
        retire.assert_not_called()
        retire_idle.assert_not_called()
        self.assertEqual(shown, dict(ci_priority_max_setting=None, ci_priority_max=7, priority_slots=15,
                                     priority_only_guests=2))
        self.assertEqual((lowered["ci_priority_max_setting"], lowered["ci_priority_max"]), (0, 0))
        self.assertEqual((restored["ci_priority_max_setting"], restored["ci_priority_max"]), (None, 7))
        self.assertEqual(store.read(vm.slot_file({"ci_slot": 3}, "vm.json")), guest)
        config = store.host_config()
        self.assertTrue(config["ci_enabled"] and config["workers_enabled"])
        host.rpc(dict(action="priority-max", maximum=4))
        self.assertEqual(host.status_report(store.host_config())["ci_priority_max"], 4)

    def test_invalid_values_are_refused_and_leave_the_setting(self):
        host.rpc(dict(action="priority-max", maximum=3))
        for payload in (dict(maximum=-1), dict(maximum="2"), dict(maximum=2, default=True)):
            with self.assertRaises(store.FleetError):
                host.rpc(dict(action="priority-max", **payload))
        self.assertEqual(store.host_config()[capacity.PRIORITY_MAX], 3)
