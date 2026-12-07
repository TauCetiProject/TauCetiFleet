import os
import signal
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import fleet_test_home  # noqa: F401  # isolates HOME, XDG and systemctl; keep before project imports

from tauceti_fleet import host, store, vm
from tauceti_fleet.store import FleetError

GIB = 1024**3
BROKER_DOWN = FleetError("CI broker returned HTTP 503")
RUNNERS = [dict(id=7, status="online", busy=False)]
GUEST = dict(slot=0, instance="guest-0", runner_id=7, busy=False)


class BrokerOutage(unittest.TestCase):
    """A CI runner list failure holds the last AI worker admission for a bounded grace."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        env = patch.dict(os.environ, {
            "TAUCETI_FLEET_" + key.upper(): str(Path(temporary.name) / key) for key in ("config", "state", "data")
        })
        env.start()
        self.addCleanup(env.stop)
        store.update_host(workers_enabled=True, max_workers=2, ci_enabled=True)
        self.outstanding = True
        self.fail_admission = False

    def run_passes(self, outcomes, *, step=30, between=None, memory=None):
        """Run one controller pass per runner list outcome, `step` seconds apart.

        An outcome is a runner list or an exception the fetch raises. `between(index)` runs before
        pass `index`. Returns, per pass, its admission, status, CI slot step arguments and the
        ci_busy the worker reserve was computed with.
        """
        clock = [1_000_000.0]
        outcomes = list(outcomes)
        passes, handlers, current = [], {}, {}
        events = []

        def publish(path, value):
            name = Path(path).name
            if name == "admission.json":
                if self.fail_admission and value["workers"]:
                    self.fail_admission = False
                    raise OSError("disk full")
                current["admission"] = value
            elif name == "status.json":
                passes.append(dict(current, status=value))
                current.clear()
                clock[0] += step
                if len(passes) == len(outcomes):
                    handlers[signal.SIGTERM]()
                elif between:
                    between(len(passes))

        def runners(config):
            current["fetched"] = True
            outcome = outcomes[len(passes)]
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        def slot_step(slot, config, **kwargs):
            current["slot"] = kwargs
            return dict(GUEST)

        def headroom(caps, *, ci_busy=False):
            current["ci_busy"] = ci_busy
            return 4 * GIB

        with (
            patch.multiple(
                host,
                install_pressure_service=Mock(),
                resources=Mock(return_value=dict(memory_total=64 * GIB, memory_available=60 * GIB)),
                cpu_sample=Mock(return_value=(10, 9)),
                collect_ci_results=Mock(),
                worker_config=Mock(return_value=[f"w{n}" for n in range(1, 7)]),
                start_workers=Mock(),
                worker_statuses=Mock(return_value=[]),
                worker_memory=Mock(return_value=memory),
                worker_headroom=headroom,
                event=lambda kind, **fields: events.append((kind, fields)),
                atomic=publish,
            ),
            patch.object(host.github, "runners", side_effect=runners),
            patch.object(host.ci_pool, "priority_observation", return_value=None),
            patch.object(host.ci_pool, "plan", return_value={0}),
            patch.object(host.vm, "slots_in_use", return_value=[0]),
            patch.object(host.vm, "outstanding", side_effect=lambda: self.outstanding),
            patch.object(host.CISlot, "step", autospec=True, side_effect=slot_step),
            patch.object(host.signal, "signal", side_effect=handlers.__setitem__),
            patch.object(host.time, "sleep"),
            patch.object(host.time, "time", side_effect=lambda: clock[0]),
        ):
            host.daemon()
        self.events = events
        return passes

    def assertFresh(self, record, workers):
        self.assertEqual(record["admission"]["workers"], workers)
        self.assertEqual((record["slot"]["refresh"], record["slot"]["cooling"]), (True, False))
        self.assertIsNone(record["status"]["ci_inventory_grace"])
        self.assertNotIn("inventory", record["status"]["ci_errors"])
        self.assertFalse(record["ci_busy"])

    def assertHeld(self, record, workers):
        self.assertEqual(record["admission"]["workers"], workers)
        # No CI guest starts or inventory-based retirement on a stale runner list.
        self.assertEqual((record["slot"]["refresh"], record["slot"]["cooling"]), (False, True))
        # The live but idle guest counts as busy, so workers keep CI's larger memory reserve.
        self.assertTrue(record["ci_busy"])
        self.assertIn("CI broker returned HTTP 503", record["status"]["ci_errors"]["inventory"])
        self.assertEqual(record["status"]["ci_inventory_grace"]["held_workers"], len(workers))

    def assertClosed(self, record):
        self.assertEqual(record["admission"]["workers"], [])
        self.assertEqual(record["admission"]["reason"], "controller error; run doctor")
        self.assertEqual(record["status"]["error"], str(BROKER_DOWN))
        self.assertNotIn("slot", record)

    def test_a_broker_blip_within_the_grace_keeps_workers_admitted(self):
        passes = self.run_passes([RUNNERS, BROKER_DOWN, BROKER_DOWN, BROKER_DOWN, RUNNERS])
        self.assertFresh(passes[0], ["w1", "w2"])
        for record in passes[1:4]:
            self.assertHeld(record, ["w1", "w2"])
        self.assertFresh(passes[4], ["w1", "w2"])
        self.assertEqual([kind for kind, _ in self.events], ["ci_inventory_unavailable", "ci_inventory_recovered"])
        self.assertEqual(self.events[1][1]["unavailable_seconds"], 90)

    def test_an_outage_past_the_grace_pauses_workers_until_the_broker_recovers(self):
        store.update_host(ci_inventory_grace_seconds=60)
        passes = self.run_passes([RUNNERS, BROKER_DOWN, BROKER_DOWN, BROKER_DOWN, BROKER_DOWN, RUNNERS, RUNNERS])
        self.assertFresh(passes[0], ["w1", "w2"])
        # Failures at 0 s and 30 s into the outage are within the 60 s grace; at 60 s it has ended.
        self.assertHeld(passes[1], ["w1", "w2"])
        self.assertHeld(passes[2], ["w1", "w2"])
        self.assertClosed(passes[3])
        self.assertClosed(passes[4])
        # Recovery restores today's behaviour at once, with a fresh grace for the next outage.
        self.assertFresh(passes[5], ["w1", "w2"])
        self.assertFresh(passes[6], ["w1", "w2"])

    def test_the_broker_recovering_restarts_the_grace(self):
        store.update_host(ci_inventory_grace_seconds=60)
        passes = self.run_passes([RUNNERS, BROKER_DOWN, BROKER_DOWN, RUNNERS, BROKER_DOWN, BROKER_DOWN, RUNNERS])
        for index in (1, 2, 4, 5):
            self.assertHeld(passes[index], ["w1", "w2"])
        for index in (0, 3, 6):
            self.assertFresh(passes[index], ["w1", "w2"])

    def test_no_grace_without_an_earlier_good_list_or_with_a_zero_grace(self):
        passes = self.run_passes([BROKER_DOWN, RUNNERS])
        self.assertClosed(passes[0])
        self.assertFresh(passes[1], ["w1", "w2"])

        store.update_host(ci_inventory_grace_seconds=0)
        passes = self.run_passes([RUNNERS, BROKER_DOWN])
        self.assertFresh(passes[0], ["w1", "w2"])
        self.assertClosed(passes[1])

    def test_stale_data_never_raises_the_worker_count_or_starts_ci(self):
        def raise_ceiling(index):
            if index == 2:
                store.update_host(max_workers=4)

        passes = self.run_passes([RUNNERS, BROKER_DOWN, BROKER_DOWN, BROKER_DOWN, RUNNERS], between=raise_ceiling)
        self.assertFresh(passes[0], ["w1", "w2"])
        # A higher ceiling during the outage waits for a fresh runner list.
        for record in passes[1:4]:
            self.assertHeld(record, ["w1", "w2"])
        self.assertFresh(passes[4], ["w1", "w2", "w3", "w4"])

    def test_a_memory_ramp_keeps_its_pace_through_an_outage(self):
        # The previous controller left a memory recovery: six workers come back one per 30 s.
        store.update_host(max_workers=6)
        store.atomic(store.state_dir() / "status.json", dict(worker_admission=dict(state="ramping")))
        passes = self.run_passes([RUNNERS, BROKER_DOWN, BROKER_DOWN, RUNNERS])
        self.assertFresh(passes[0], ["w1"])
        for record in passes[1:3]:
            self.assertHeld(record, ["w1"])
            self.assertEqual(record["admission"]["reason"],
                             "CI runner list unavailable; holding admission at 1 workers")
        # The ramp continued on its schedule instead of ending at the held count.
        self.assertFresh(passes[3], ["w1", "w2", "w3", "w4"])
        self.assertEqual(passes[3]["status"]["worker_admission"]["state"], "ramping")

    def test_local_pauses_still_apply_during_the_grace(self):
        def disable(index):
            if index == 2:
                store.update_host(workers_enabled=False)

        passes = self.run_passes([RUNNERS, BROKER_DOWN, BROKER_DOWN], between=disable)
        self.assertHeld(passes[1], ["w1", "w2"])
        self.assertEqual(passes[2]["admission"]["workers"], [])
        self.assertEqual(passes[2]["slot"]["cooling"], True)

    def test_retries_wait_for_the_broker_rate_limit(self):
        # Passes 5 s apart. The list is due every 30 s; after a failure it is retried 10 s later.
        passes = self.run_passes([RUNNERS] * 6 + [BROKER_DOWN] * 4, step=5)
        fetched = [index for index, record in enumerate(passes) if record.get("fetched")]
        self.assertEqual(fetched, [0, 6, 8])
        self.assertHeld(passes[9], ["w1", "w2"])

    def test_ci_no_longer_needing_a_runner_list_ends_the_grace(self):
        def stop_ci(index):
            if index == 2:
                store.update_host(ci_enabled=False, max_workers=4)
                self.outstanding = False

        passes = self.run_passes([RUNNERS, BROKER_DOWN, RUNNERS, RUNNERS], between=stop_ci)
        self.assertHeld(passes[1], ["w1", "w2"])
        for record in passes[2:]:
            self.assertEqual(record["admission"]["workers"], ["w1", "w2", "w3", "w4"])
            self.assertIsNone(record["status"]["ci_inventory_grace"])
            self.assertEqual((record["slot"]["refresh"], record["slot"]["cooling"]), (False, False))
            self.assertNotIn("fetched", record)

    def test_a_first_failure_after_ci_is_enabled_fails_closed(self):
        # Worker-only passes never fetched a runner list, so they hold nothing; nor does a
        # failure whose CI is then disabled.
        store.update_host(ci_enabled=False)
        self.outstanding = False

        def start_ci(index):
            if index == 1:
                store.update_host(ci_enabled=True)
                self.outstanding = True
            if index == 2:
                store.update_host(ci_enabled=False)
                self.outstanding = False

        passes = self.run_passes([RUNNERS, BROKER_DOWN, RUNNERS], between=start_ci)
        self.assertEqual(passes[0]["admission"]["workers"], ["w1", "w2"])
        self.assertNotIn("fetched", passes[0])
        self.assertClosed(passes[1])
        self.assertEqual(passes[2]["admission"]["workers"], ["w1", "w2"])

    def test_only_a_published_admission_is_held(self):
        def raise_ceiling(index):
            if index == 1:
                store.update_host(max_workers=4)
                self.fail_admission = True

        passes = self.run_passes([RUNNERS, RUNNERS, BROKER_DOWN], between=raise_ceiling)
        self.assertFresh(passes[0], ["w1", "w2"])
        self.assertEqual(passes[1]["status"]["error"], "disk full")
        self.assertHeld(passes[2], ["w1", "w2"])

    def test_admission_held_on_a_stale_list_never_outlives_the_grace(self):
        store.update_host(ci_inventory_grace_seconds=40)
        passes = self.run_passes([RUNNERS, BROKER_DOWN, BROKER_DOWN])
        # The outage began at 1 000 030; the grace ends at 1 000 070, before the usual 25 s lease.
        self.assertEqual(passes[2]["admission"]["expires_at"], 1_000_070)
        published = dict(version=1, expires_at=time.time() + 20, workers=["w1"], reason="allowed")
        store.atomic(store.state_dir() / "admission.json", published)
        renewed = host.renew_admission(published, until=time.time() + 10)
        self.assertLessEqual(renewed["expires_at"], time.time() + 10)
        self.assertIsNone(host.renew_admission(renewed, until=time.time() - 1))
        heartbeat = host.AdmissionHeartbeat()
        heartbeat.publish(renewed, until=time.time() - 1)
        heartbeat.beat()
        self.assertEqual(store.read(store.state_dir() / "admission.json"), renewed)

    def test_grace_seconds_fall_back_to_the_default_when_invalid(self):
        for value in (None, -1, True, "900"):
            self.assertEqual(host.InventoryGrace.seconds(dict(ci_inventory_grace_seconds=value)),
                             host.INVENTORY_GRACE_SECONDS)
        self.assertEqual(host.InventoryGrace.seconds({}), host.INVENTORY_GRACE_SECONDS)
        self.assertEqual(host.InventoryGrace.seconds(dict(ci_inventory_grace_seconds=0)), 0)


class BusyCIWorkerCap(unittest.TestCase):
    """While CI is busy, admission resumes at the reserve but admits at most ci_busy_max_workers."""

    setUp = BrokerOutage.setUp
    run_passes = BrokerOutage.run_passes

    def run_with_pressure(self, outcomes, busy, **kwargs):
        calls = []

        def pressure(memory, caps, **options):
            calls.append(options)
            return []

        with (
            patch.dict(GUEST, busy=busy),
            patch.object(host, "memory_pressure", side_effect=pressure),
            patch.object(host, "refresh_worker_memory"),
            patch.object(host, "task_observation", return_value={}),
        ):
            passes = self.run_passes(outcomes, memory=dict(tasks={}), **kwargs)
        return passes, calls

    def test_busy_ci_caps_admission_and_drops_the_resume_margin(self):
        store.update_host(max_workers=6, ci_busy_max_workers=4)
        passes, calls = self.run_with_pressure([RUNNERS, RUNNERS], busy=True)
        for record in passes:
            self.assertTrue(record["ci_busy"])
            self.assertEqual(record["admission"]["workers"], ["w1", "w2", "w3", "w4"])
            self.assertEqual(record["admission"]["reason"], "CI busy: at most 4 of 6 workers allowed")
        self.assertEqual([call["margin"] for call in calls], [False, False])

    def test_idle_ci_keeps_the_margin_and_the_full_ceiling(self):
        store.update_host(max_workers=6, ci_busy_max_workers=4)
        passes, calls = self.run_with_pressure([RUNNERS, RUNNERS], busy=False)
        for record in passes:
            self.assertFalse(record["ci_busy"])
            self.assertEqual(len(record["admission"]["workers"]), 6)
        self.assertEqual([call["margin"] for call in calls], [True, True])

    def test_without_a_cap_busy_ci_keeps_the_margin_and_the_full_ceiling(self):
        for setting in ({}, dict(ci_busy_max_workers=None)):
            store.update_host(max_workers=6, **setting)
            passes, calls = self.run_with_pressure([RUNNERS], busy=True)
            self.assertTrue(passes[0]["ci_busy"])
            self.assertEqual(len(passes[0]["admission"]["workers"]), 6)
            self.assertEqual(calls[0]["margin"], True)

    def test_a_memory_ramp_while_ci_is_busy_climbs_to_the_cap(self):
        store.update_host(max_workers=6, ci_busy_max_workers=3)
        store.atomic(store.state_dir() / "status.json", dict(worker_admission=dict(state="ramping")))
        passes, _ = self.run_with_pressure([RUNNERS] * 4, busy=True)
        self.assertEqual([len(record["admission"]["workers"]) for record in passes], [1, 2, 3, 3])
        self.assertEqual(passes[3]["status"]["worker_admission"]["state"], "at_ceiling")

    def test_cap_is_unset_by_default_and_when_invalid(self):
        self.assertIsNone(host.ci_busy_worker_cap({}))
        for value in (None, -1, True, "30", 2.5):
            self.assertIsNone(host.ci_busy_worker_cap(dict(ci_busy_max_workers=value)))
        self.assertEqual(host.ci_busy_worker_cap(dict(ci_busy_max_workers=30)), 30)
        self.assertEqual(host.ci_busy_worker_cap(dict(ci_busy_max_workers=0)), 0)


class StaleSlot(unittest.TestCase):
    """What the controller passes CISlot.step on a stale list: no guest starts, none retires."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        env = patch.dict(os.environ, {
            "TAUCETI_FLEET_" + key.upper(): str(Path(temporary.name) / key) for key in ("config", "state", "data")
        })
        env.start()
        self.addCleanup(env.stop)
        self.config = dict(store.host_config(), ci_enabled=True)
        self.directory = temporary.name

    def step(self, slot, **kwargs):
        with (
            patch.object(host, "ci_service_state", return_value=(True, "healthy")),
            patch.object(host.socket, "socket", side_effect=OSError()),
            patch.object(vm, "start", return_value={}) as start,
            patch.object(vm, "retire") as retire,
            patch.object(vm, "retire_idle") as retire_idle,
            patch.object(host, "run") as stop,
        ):
            slot.step(self.config, inventory=[], refresh=False, cooling=True, admitted=True, **kwargs)
        start.assert_not_called()
        retire.assert_not_called()
        retire_idle.assert_not_called()
        stop.assert_not_called()

    def test_an_empty_slot_starts_no_guest_even_to_recover_one(self):
        self.step(host.CISlot(0))
        self.step(host.CISlot(1), recovery=dict(instance="a" * 16, ci_kinds=["pr"]))

    def test_a_guest_missing_from_the_old_list_is_not_retired(self):
        value = dict(slot=0, instance="guest", unit="guest.service", directory=self.directory, runner_id=12,
                     started_at=time.time() - 3600, runner_missing_since=time.time() - 3600, phase="ready")
        store.atomic(vm.slot_file(self.config, "vm.json"), value)
        self.step(host.CISlot(0))
        self.assertEqual(store.read(vm.slot_file(self.config, "vm.json")), value)


if __name__ == "__main__":
    unittest.main()
