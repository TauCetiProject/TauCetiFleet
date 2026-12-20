import os
import signal
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import fleet_test_home  # noqa: F401  # isolates HOME, XDG and systemctl; keep before project imports

from tauceti_fleet import capabilities, host, store

GIB = 1024**3
# A tauchonki-sized host: 12.5 GiB reserve while CI is idle, 20.0 GiB while a CI guest is busy
# (Reserves checks the real figures; the cases use them rounded to keep the arithmetic plain).
CAPS = dict(memory_total=int(125.4 * GIB), memory_available=0)
IDLE_RESERVE = int(12.5 * GIB)
BUSY_RESERVE = 20 * GIB


def step(scaler, now, available, *, ci_busy=True, maximum=60, **extra):
    reserve = BUSY_RESERVE if ci_busy else IDLE_RESERVE
    return scaler.step(now=now, enabled=True, ci_busy=ci_busy, available=int(available * GIB), reserve=reserve,
                       idle=0, maximum=maximum, **extra)[0]


def at_ceiling():
    scaler = host.Scaler()
    assert step(scaler, 0, 40) == 60
    return scaler


class Reserves(unittest.TestCase):
    def test_the_floor_is_unchanged(self):
        self.assertAlmostEqual(host.worker_headroom(CAPS) / GIB, IDLE_RESERVE / GIB, delta=0.1)
        self.assertAlmostEqual(host.worker_headroom(CAPS, ci_busy=True) / GIB, BUSY_RESERVE / GIB, delta=0.1)


class Shortfall(unittest.TestCase):
    """Below the reserve the allowance drops one worker per footprint of shortfall, not to 0."""

    def test_a_dip_costs_only_the_workers_it_needs(self):
        scaler = at_ceiling()
        # 17.6 GiB is 2.4 GiB short of 20.0: two 2 GiB footprints.
        self.assertEqual(step(scaler, 100, 17.6), 58)
        self.assertEqual(scaler.decision["state"], "reduced")
        self.assertTrue(scaler.decision["reason"].startswith("host memory headroom below reserve: 17.6 GiB available"))
        self.assertIn("58 of 60 workers allowed", scaler.decision["reason"])
        # Within the interval the same shortfall cuts nothing more, a shallower one neither.
        self.assertEqual(step(scaler, 105, 17.6), 58)
        self.assertEqual(step(scaler, 110, 19.0), 58)
        # A deeper one cuts at once, for the part not yet cut: 5 GiB short is three footprints.
        self.assertEqual(step(scaler, 115, 15.0), 57)
        # Still short an interval after the last cut: cut again for the whole shortfall.
        self.assertEqual(step(scaler, 140, 15.0), 57)
        self.assertEqual(step(scaler, 145, 15.0), 54)
        self.assertEqual(scaler.decision["next_increase_at"], 145 + host.RAMP_INTERVAL)
        self.assertEqual(scaler.decision["next_worker_limit"], 51)

    def test_a_lasting_shortfall_reaches_zero(self):
        scaler = at_ceiling()
        limits = [step(scaler, 100 + t, 15.0) for t in range(0, 900, 5)]
        self.assertEqual(limits[0], 57)
        self.assertEqual(limits[-1], 0)
        self.assertEqual(scaler.decision["state"], "paused")
        self.assertTrue(scaler.decision["reason"].startswith("host memory headroom below reserve"))
        self.assertIn("0 of 60 workers allowed", scaler.decision["reason"])
        # It walks down three workers per interval, never jumping.
        drops = [a - b for a, b in zip(limits, limits[1:]) if a != b]
        self.assertTrue(all(drop == 3 for drop in drops), drops)

    def test_the_cut_follows_the_footprint(self):
        scaler = at_ceiling()
        # 5 GiB short at a measured 1 GiB floor of 2 GiB is three workers; at 5 GiB a worker, one.
        self.assertEqual(step(scaler, 100, 15.0, footprint=5 * GIB), 59)
        scaler = at_ceiling()
        self.assertEqual(step(scaler, 100, 15.0, footprint=1 * GIB), 55)

    def test_a_fresh_controller_cuts_from_the_maximum(self):
        self.assertEqual(step(host.Scaler(), 0, 17.6), 58)


class Recovery(unittest.TestCase):
    """At or above the reserve the allowance grows by one worker per footprint of headroom, paced."""

    def test_growth_is_paced_and_proportional(self):
        scaler = at_ceiling()
        self.assertEqual(step(scaler, 100, 10.0), 55)
        # Within one footprint of the reserve it holds.
        self.assertEqual(step(scaler, 200, 21.0), 55)
        self.assertTrue(scaler.decision["reason"].startswith("host memory headroom near reserve: 21.0 GiB"))
        self.assertIsNone(scaler.decision["next_increase_at"])
        # 26 GiB is three footprints above 20: three more, then nothing until the interval passes.
        self.assertEqual(step(scaler, 205, 26.0), 58)
        self.assertTrue(scaler.decision["reason"].startswith("host memory headroom recovering"))
        self.assertEqual(scaler.decision["next_worker_limit"], 60)
        self.assertEqual(step(scaler, 220, 40.0), 58)
        self.assertEqual(step(scaler, 235, 40.0), 60)
        self.assertEqual(scaler.decision["state"], "at_ceiling")

    def test_no_change_within_an_interval_of_a_cut(self):
        scaler = at_ceiling()
        self.assertEqual(step(scaler, 100, 18.0), 59)
        self.assertEqual(step(scaler, 105, 40.0), 59)
        self.assertEqual(step(scaler, 130, 40.0), 60)

    def test_growth_is_at_most_a_sixth_of_the_maximum_at_a_time(self):
        scaler = at_ceiling()
        self.assertEqual(step(scaler, 100, 0.0), 50)
        self.assertEqual(step(scaler, 130, 0.0), 40)
        limits = [step(scaler, 160 + 30 * n, 100.0) for n in range(6)]
        self.assertEqual(limits, [50, 60, 60, 60, 60, 60])

    def test_never_more_than_the_maximum(self):
        scaler = at_ceiling()
        self.assertEqual(step(scaler, 100, 17.0), 58)
        # A lower ceiling while reduced caps the allowance at once, and cuts are from it.
        self.assertEqual(step(scaler, 105, 17.0, maximum=40), 40)
        self.assertEqual(step(scaler, 140, 17.0, maximum=40), 38)
        for now in range(170, 600, 30):
            self.assertLessEqual(step(scaler, now, 100.0, maximum=40), 40)
        self.assertEqual(scaler.decision["state"], "at_ceiling")
        self.assertEqual(step(scaler, 700, 100.0, maximum=60), 60)


class Oscillation(unittest.TestCase):
    """Memory moving across the reserve moves the allowance by a few workers, never 0 and back."""

    def test_memory_hovering_at_the_reserve_cuts_once_an_interval(self):
        scaler = at_ceiling()
        # 19.9 and 20.1 GiB on alternate passes for five minutes.
        limits = [step(scaler, 100 + t, 19.9 if t % 10 else 20.1) for t in range(0, 300, 5)]
        changes = [now for now, (a, b) in zip(range(105, 400, 5), zip(limits, limits[1:])) if a != b]
        # The return above the reserve between dips does not start a fresh cut each time.
        self.assertTrue(all(b - a >= host.RAMP_INTERVAL for a, b in zip(changes, changes[1:])), changes)
        self.assertGreaterEqual(min(limits), 60 - 300 // host.RAMP_INTERVAL)

    def test_a_noisy_band_across_the_reserve_stays_near_its_level(self):
        scaler = at_ceiling()
        # Hidden kernel memory swings MemAvailable between 18 and 25 GiB every 26 s (ref-445).
        limits = [step(scaler, 100 + t, 18.0 if (t // 26) % 2 else 25.0) for t in range(0, 1800, 5)]
        # One worker in and out: a cut may follow an increase at once, an increase waits an interval.
        self.assertEqual(min(limits), 59)
        self.assertEqual(max(limits[1:]), 60)
        changes = sum(a != b for a, b in zip(limits, limits[1:]))
        self.assertLessEqual(changes, 2 * (1800 // host.RAMP_INTERVAL) + 1)

    def test_rounds_started_by_growth_that_overshoot_are_taken_back_gradually(self):
        scaler = at_ceiling()
        self.assertEqual(step(scaler, 100, 0.0), 50)
        # Growth lets five more start; their surveys take the headroom 3 GiB under the reserve.
        self.assertEqual(step(scaler, 130, 30.0), 55)
        self.assertEqual(step(scaler, 135, 17.0), 53)
        self.assertEqual(step(scaler, 140, 30.0), 53)
        self.assertEqual(step(scaler, 165, 30.0), 58)


class CIIdle(unittest.TestCase):
    """With no CI job the same rule applies against the smaller 12.5 GiB reserve."""

    def test_idle_ci_keeps_workers_that_busy_ci_cuts(self):
        scaler = host.Scaler()
        self.assertEqual(step(scaler, 0, 15.0, ci_busy=False), 60)
        self.assertEqual(scaler.decision["state"], "at_ceiling")
        # A CI job starting raises the reserve to 20 GiB: 5 GiB short, three workers.
        self.assertEqual(step(scaler, 5, 15.0), 57)
        # CI finishing leaves 2.5 GiB above the idle reserve: one footprint, after the interval.
        self.assertEqual(step(scaler, 10, 15.0, ci_busy=False), 57)
        self.assertEqual(step(scaler, 35, 15.0, ci_busy=False), 58)
        self.assertEqual(step(scaler, 65, 15.0, ci_busy=False), 59)

    def test_idle_ci_shortfall_cuts_in_proportion(self):
        scaler = host.Scaler()
        self.assertEqual(step(scaler, 0, 8.0, ci_busy=False), 57)
        self.assertTrue(scaler.decision["reason"].startswith("host memory headroom below reserve: 8.0 GiB available"
                                                             " against a 12.5 GiB reserve"))


class HardLimitPause(unittest.TestCase):
    def test_the_workers_hard_limit_still_pauses_everyone(self):
        scaler = at_ceiling()
        reason = "worker working set near hard memory limit"
        self.assertEqual(scaler.step(now=100, enabled=False, ci_busy=True, available=40 * GIB, reserve=BUSY_RESERVE,
                                     idle=0, maximum=60, pause_reason=reason, memory_pause=True)[0], 0)
        self.assertEqual(scaler.decision["reason"], reason)
        self.assertEqual(step(scaler, 105, 40.0), 0)
        self.assertEqual(step(scaler, 130, 40.0), 10)


class Footprint(unittest.TestCase):
    @staticmethod
    def rounds(count, state="running"):
        return [dict(id=f"w{n}", state=state, alive=True) for n in range(count)]

    def test_measured_per_round_memory_within_bounds(self):
        footprint = host.worker_footprint
        # tauchonki, 20 Dec 2026: 38.3 GiB pinned over 58 rounds is under the floor.
        self.assertEqual(footprint(dict(pinned=int(38.3 * GIB)), self.rounds(58)), host.WORKER_FOOTPRINT)
        self.assertEqual(footprint(dict(pinned=45 * GIB), self.rounds(10)), int(4.5 * GIB))
        self.assertEqual(footprint(dict(pinned=90 * GIB), self.rounds(10)), host.WORKER_FOOTPRINT_MAX)

    def test_without_a_measurement_the_constant(self):
        footprint = host.worker_footprint
        self.assertEqual(footprint(None, self.rounds(10)), host.WORKER_FOOTPRINT)
        self.assertEqual(footprint(dict(pinned=40 * GIB), None), host.WORKER_FOOTPRINT)
        self.assertEqual(footprint(dict(pinned=40 * GIB), self.rounds(3)), host.WORKER_FOOTPRINT)
        # Waiting, idle and dead workers hold no round.
        statuses = self.rounds(10, "idle") + self.rounds(10, "waiting-capacity") + [
            dict(id="x", state="running", alive=False)]
        self.assertEqual(footprint(dict(pinned=40 * GIB), statuses), host.WORKER_FOOTPRINT)
        self.assertEqual(footprint(dict(pinned=40 * GIB), self.rounds(8, "verifying")), 5 * GIB)


class Handover(unittest.TestCase):
    def test_a_restart_keeps_a_reduced_allowance_and_its_shortfall(self):
        scaler = at_ceiling()
        step(scaler, 100, 15.0)
        previous = dict(worker_admission=scaler.decision, active_worker_limit=scaler.target,
                        memory_pressure=["host memory headroom low"])
        restarted = host.Scaler(previous)
        # The same shortfall within the interval cuts nothing more after the restart.
        self.assertEqual(step(restarted, 105, 15.0), 57)
        self.assertEqual(step(restarted, 130, 15.0), 54)


class HeadroomMargin(unittest.TestCase):
    def test_the_controller_paces_recovery_itself(self):
        memory = dict(pinned=0, working_set=0, swap=0, maximum=100 * GIB)
        caps = dict(memory_total=int(125.4 * GIB), memory_available=21 * GIB)
        self.assertEqual(capabilities.memory_pressure(memory, caps, recovering=True, reserve=BUSY_RESERVE),
                         ["host memory headroom low"])
        self.assertEqual(capabilities.memory_pressure(memory, caps, recovering=True, reserve=BUSY_RESERVE,
                                                      headroom_margin=False), [])
        # The working-set test keeps its 85% resume level.
        memory.update(pinned=87 * GIB)
        self.assertEqual(capabilities.memory_pressure(memory, caps, recovering=True, reserve=BUSY_RESERVE,
                                                      headroom_margin=False),
                         ["worker working set near hard memory limit"])


class DaemonAdmission(unittest.TestCase):
    """The controller publishes the proportional allowance and keeps the hard-limit pause."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        env = patch.dict(os.environ, {
            "TAUCETI_FLEET_" + key.upper(): str(Path(temporary.name) / key) for key in ("config", "state", "data")
        })
        env.start()
        self.addCleanup(env.stop)

    def run_passes(self, passes):
        """One controller pass per (MemAvailable GiB, worker pinned GiB) entry, 5 s apart."""
        clock = [1_000_000.0]
        published, handlers = [], {}
        ids = [f"w{n}" for n in range(1, 7)]

        def current():
            return passes[min(len(published), len(passes) - 1)]

        def publish(path, value):
            name = Path(path).name
            if name == "admission.json" and value["reason"] != "controller stopped":
                published.append((len(value["workers"]), value["reason"]))
            elif name == "status.json":
                clock[0] += 5
                if len(published) == len(passes):
                    handlers[signal.SIGTERM]()

        def memory():
            return dict(pinned=current()[1] * GIB, working_set=current()[1] * GIB, swap=0, maximum=100 * GIB)

        with (
            patch.multiple(
                host,
                install_pressure_service=Mock(),
                resources=lambda: dict(memory_total=int(125.4 * GIB), memory_available=int(current()[0] * GIB)),
                cpu_sample=Mock(return_value=(10, 9)),
                collect_ci_results=Mock(),
                worker_config=Mock(return_value=ids),
                start_workers=Mock(),
                worker_statuses=Mock(return_value=[dict(id=w, state="running", alive=True, heartbeat_at=0) for w in ids]),
                worker_memory=memory,
                refresh_worker_memory=Mock(),
                refresh_repair_memory=Mock(return_value={}),
                worker_headroom=Mock(return_value=20 * GIB),
                event=Mock(),
                atomic=publish,
            ),
            patch.object(host.vm, "slots_in_use", return_value=[]),
            patch.object(host.vm, "outstanding", return_value=False),
            patch.object(host.signal, "signal", side_effect=handlers.__setitem__),
            patch.object(host.time, "sleep"),
            patch.object(host.time, "time", side_effect=lambda: clock[0]),
        ):
            host.daemon()
        return published

    def test_a_shortfall_reduces_and_the_hard_limit_pauses(self):
        store.update_host(workers_enabled=True, max_workers=6, ci_enabled=False)
        published = self.run_passes([
            (40, 12),  # at the ceiling
            (17, 12),  # 3 GiB short at 2 GiB a worker: two fewer
            (21, 12),  # back above the reserve but within one footprint: holds (no 6.3 GiB resume margin)
            (21, 95),  # worker working set at 95% of its hard limit: every worker waits
        ])
        self.assertEqual([count for count, _ in published], [6, 4, 4, 0])
        self.assertTrue(published[1][1].startswith("host memory headroom below reserve: 17.0 GiB available"))
        self.assertIn("4 of 6 workers allowed", published[1][1])
        self.assertTrue(published[2][1].startswith("host memory headroom near reserve"))
        self.assertEqual(published[3][1], "worker working set near hard memory limit")


if __name__ == "__main__":
    unittest.main()
