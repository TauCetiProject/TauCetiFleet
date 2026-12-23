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
        self.assertIsNone(scaler.decision["next_increase_at"])
        self.assertEqual(scaler.decision["memory_target"], 54)
        self.assertEqual(scaler.decision["shortfall_workers"], 3)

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

    def test_intermittent_dips_do_not_ratchet_the_allowance_down(self):
        scaler = at_ceiling()
        # Half an hour of 19.9 and 20.1 GiB on alternate passes: no dip lasts an interval.
        limits = [step(scaler, 100 + t, 19.9 if t % 10 else 20.1) for t in range(0, 1800, 5)]
        self.assertEqual(limits[0], 60)
        self.assertEqual(set(limits[1:]), {59})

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


class HeldPublication(unittest.TestCase):
    def test_cuts_are_from_the_count_a_stale_runner_list_held(self):
        scaler = at_ceiling()
        self.assertEqual(step(scaler, 100, 0.0), 50)
        # The runner list holds the published count at 20 while the memory allowance would grow.
        published = step(scaler, 130, 40.0)
        self.assertEqual(published, 60)
        scaler.hold(20)
        self.assertEqual(scaler.target, 60)
        # Short while held: the cut is from the 20 published, and the list's return does not lift it.
        self.assertEqual(step(scaler, 135, 17.0), 58)
        scaler.hold(20)
        self.assertEqual(scaler.target, 20)
        self.assertEqual(step(scaler, 140, 17.0), 20)
        self.assertEqual(step(scaler, 170, 17.0), 18)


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
    NOW = 1_000_000.0

    @classmethod
    def rounds(cls, count, state="running", beat=None):
        return [dict(id=f"w{n}", state=state, alive=True, heartbeat_at=cls.NOW - 1 if beat is None else beat)
                for n in range(count)]

    def test_measured_per_round_memory_within_bounds(self):
        footprint = lambda memory, statuses: host.worker_footprint(memory, statuses, now=self.NOW)
        # tauchonki, 20 Dec 2026: 38.3 GiB pinned over 58 rounds is under the floor.
        self.assertEqual(footprint(dict(pinned=int(38.3 * GIB)), self.rounds(58)), host.WORKER_FOOTPRINT)
        self.assertEqual(footprint(dict(pinned=45 * GIB), self.rounds(10)), int(4.5 * GIB))
        self.assertEqual(footprint(dict(pinned=90 * GIB), self.rounds(10)), host.WORKER_FOOTPRINT_MAX)

    def test_without_a_measurement_the_constant(self):
        footprint = lambda memory, statuses: host.worker_footprint(memory, statuses, now=self.NOW)
        self.assertEqual(footprint(None, self.rounds(10)), host.WORKER_FOOTPRINT)
        self.assertEqual(footprint(dict(pinned=40 * GIB), None), host.WORKER_FOOTPRINT)
        self.assertEqual(footprint(dict(pinned=40 * GIB), self.rounds(3)), host.WORKER_FOOTPRINT)
        # Waiting, idle and dead workers hold no round.
        statuses = self.rounds(10, "idle") + self.rounds(10, "waiting-capacity") + [
            dict(id="x", state="running", alive=False)]
        self.assertEqual(footprint(dict(pinned=40 * GIB), statuses), host.WORKER_FOOTPRINT)
        self.assertEqual(footprint(dict(pinned=40 * GIB), self.rounds(8, "verifying")), 5 * GIB)
        # A wrapper that stopped heartbeating left alive=True behind: not a round.
        self.assertEqual(footprint(dict(pinned=40 * GIB), self.rounds(8, beat=self.NOW - 600)), host.WORKER_FOOTPRINT)


class Handover(unittest.TestCase):
    @staticmethod
    def restart(scaler):
        return host.Scaler(dict(worker_admission=scaler.decision, active_worker_limit=0, memory_pressure=[]))

    def test_a_restart_keeps_an_allowance_cut_to_zero_and_held_in_the_band(self):
        scaler = at_ceiling()
        self.assertEqual(step(scaler, 100, 0.0), 50)
        self.assertEqual(step(scaler, 130, 0.0), 40)
        for now in range(160, 400, 30):
            step(scaler, now, 0.0)
        self.assertEqual(step(scaler, 400, 21.0), 0)
        self.assertEqual(scaler.decision["state"], "paused")
        # Published as paused with no pressure, it still resumes as a memory limit.
        self.assertEqual(step(self.restart(scaler), 401, 21.0), 0)

    def test_other_pauses_keep_the_memory_limit(self):
        scaler = at_ceiling()
        self.assertEqual(step(scaler, 100, 15.0), 57)
        lease = scaler.step(now=105, enabled=False, ci_busy=True, available=40 * GIB, reserve=BUSY_RESERVE, idle=0,
                            maximum=60, pause_reason="worker admission lease expired")
        self.assertEqual(lease[0], 0)
        self.assertTrue(scaler.decision["memory_limited"])
        self.assertEqual(scaler.decision["memory_target"], 57)
        # A zero ceiling (schedule, disk) during a shortfall cuts the kept allowance, not 0.
        self.assertEqual(step(self.restart(scaler), 110, 15.0, maximum=0), 0)
        self.assertEqual(step(scaler, 110, 15.0, maximum=0), 0)
        self.assertEqual(scaler.decision["memory_target"], 57)
        # When the pause ends the limit is where it was, and growth is paced from the last cut.
        self.assertEqual(step(scaler, 115, 40.0), 57)
        self.assertEqual(step(scaler, 130, 40.0), 60)

    def test_a_legacy_ramp_keeps_its_next_increase(self):
        previous = dict(worker_admission=dict(state="ramping", next_increase_at=130), active_worker_limit=30)
        scaler = host.Scaler(previous)
        self.assertEqual(step(scaler, 105, 40.0), 30)
        self.assertEqual(step(scaler, 130, 40.0), 40)

    def test_a_restart_keeps_a_reduced_allowance_and_its_shortfall(self):
        scaler = at_ceiling()
        step(scaler, 100, 15.0)
        previous = dict(worker_admission=scaler.decision, active_worker_limit=scaler.target,
                        memory_pressure=["host memory headroom low"])
        restarted = host.Scaler(previous)
        # The same shortfall within the interval cuts nothing more after the restart.
        self.assertEqual(step(restarted, 105, 15.0), 57)
        self.assertEqual(step(restarted, 130, 15.0), 54)


def psi(avg60, avg10=None, avg300=None):
    return dict(avg10=float(avg60 if avg10 is None else avg10), avg60=float(avg60),
                avg300=float(avg60 if avg300 is None else avg300))


class PressureCut(unittest.TestCase):
    """PSI full avg60 at or above 10% cuts the allowance at once, whatever MemAvailable says."""

    def test_high_pressure_cuts_a_share_at_once_and_again_each_interval(self):
        scaler = at_ceiling()
        # 40 GiB available, so the floor would admit all 60; 10% PSI cuts a quarter.
        self.assertEqual(step(scaler, 100, 40, psi=psi(10)), 45)
        self.assertEqual(scaler.decision["state"], "reduced")
        self.assertTrue(scaler.decision["reason"].startswith("host memory pressure high: 40.0 GiB available"))
        self.assertIn("host memory pressure 10.0% (PSI full avg60, fleet slice unreadable); 45 of 60 workers allowed",
                      scaler.decision["reason"])
        self.assertEqual(scaler.decision["memory_psi"], psi(10))
        # Within the interval it holds; after it, still high now, it cuts again.
        self.assertEqual(step(scaler, 125, 40, psi=psi(12)), 45)
        self.assertEqual(step(scaler, 130, 40, psi=psi(12)), 31)

    def test_severe_pressure_halves_the_allowance(self):
        # chungus4, 20 Dec 2026 19:57: PSI full 22 to 27% with 28 of 50 allowed.
        scaler = host.Scaler()
        limits = [step(scaler, 30 * n, 40, maximum=50, psi=psi(25, avg10=40)) for n in range(4)]
        self.assertEqual(limits, [25, 12, 6, 3])

    def test_easing_pressure_stops_the_cuts(self):
        scaler = at_ceiling()
        self.assertEqual(step(scaler, 100, 40, psi=psi(20)), 30)
        # avg60 still high but avg10 has fallen under 10%: the last cut is working, so hold.
        self.assertEqual(step(scaler, 130, 40, psi=psi(15, avg10=6)), 30)
        self.assertTrue(scaler.decision["reason"].startswith("host memory pressure holding admission"))
        self.assertIsNone(scaler.decision["next_increase_at"])

    def test_easing_pressure_after_a_hard_pause_allows_one_step(self):
        scaler = at_ceiling()
        scaler.step(now=100, enabled=False, ci_busy=True, available=40 * GIB, reserve=BUSY_RESERVE, idle=0,
                    maximum=60, pause_reason="worker working set near hard memory limit", memory_pause=True)
        self.assertEqual(step(scaler, 130, 40, psi=psi(12, avg10=5)), 10)
        self.assertEqual(scaler.decision["next_worker_limit"], None)
        self.assertEqual(step(scaler, 160, 40, psi=psi(12, avg10=5)), 10)
        # Confirmed high again: cut from there.
        self.assertEqual(step(scaler, 165, 40, psi=psi(12)), 7)

    def test_growth_to_one_step_does_not_forecast_past_it(self):
        scaler = at_ceiling()
        for now in range(100, 400, 30):
            step(scaler, now, 0)
        self.assertEqual(step(scaler, 400, 40, psi=psi(7)), 10)
        self.assertIsNone(scaler.decision["next_worker_limit"])
        scaler = at_ceiling()
        for now in range(100, 400, 30):
            step(scaler, now, 0)
        # Without pressure the forecast is the next step.
        self.assertEqual(step(scaler, 400, 40, psi=psi(1)), 10)
        self.assertEqual(scaler.decision["next_worker_limit"], 20)

    def test_a_pressure_cut_does_not_delay_a_shortfall_cut(self):
        scaler = at_ceiling()
        self.assertEqual(step(scaler, 100, 40, psi=psi(10)), 45)
        self.assertEqual(step(scaler, 105, 19.0, psi=psi(5)), 44)
        self.assertEqual(step(scaler, 130, 19.0, psi=psi(10)), 33)
        # The shortfall's next cut is due 30 s after its own, at 135, with or without a reading.
        self.assertEqual(step(scaler, 135, 19.0), 32)

    def test_a_cut_is_from_what_a_stale_runner_list_holds(self):
        scaler = at_ceiling()
        self.assertEqual(step(scaler, 100, 0.0), 50)
        published = step(scaler, 130, 40.0, psi=psi(1))
        self.assertEqual(published, 60)
        scaler.hold(20)
        # The list still holds 20: 20% PSI halves the 20 published, not the 60 behind it.
        self.assertEqual(step(scaler, 135, 40.0, psi=psi(20), held=20), 10)
        scaler.hold(10)
        # The list recovers under moderate pressure: no jump back above the cut.
        self.assertEqual(step(scaler, 140, 40.0, psi=psi(6)), 10)

    def test_the_rounding_of_a_cut(self):
        scaler = host.Scaler()
        # 17.6% is a share of 0.44: 11 of 25, which a float makes 11.000000000000002.
        self.assertEqual(step(scaler, 0, 40, maximum=25, psi=psi(17.6)), 14)

    def test_pressure_hovering_at_the_threshold_cuts_once_an_interval(self):
        scaler = at_ceiling()
        limits = [step(scaler, 100 + t, 40, psi=psi(10.5 if t % 10 else 9.5)) for t in range(0, 120, 5)]
        changes = [t for t, (a, b) in zip(range(105, 220, 5), zip(limits, limits[1:])) if a != b]
        self.assertTrue(all(b - a >= host.RAMP_INTERVAL for a, b in zip(changes, changes[1:])), changes)

    def test_a_restart_keeps_the_pacing_of_a_cut_back_at_the_ceiling(self):
        scaler = at_ceiling()
        self.assertEqual(step(scaler, 100, 40, psi=psi(20)), 30)
        # A lowered ceiling reached under moderate pressure ends the memory limit.
        self.assertEqual(step(scaler, 105, 40, maximum=30, psi=psi(6)), 30)
        self.assertFalse(scaler.decision["memory_limited"])
        restarted = host.Scaler(dict(worker_admission=scaler.decision, active_worker_limit=30, memory_pressure=[]))
        self.assertEqual(step(restarted, 110, 40, maximum=30, psi=psi(20)), 30)
        self.assertEqual(step(restarted, 130, 40, maximum=30, psi=psi(20)), 15)

    def test_a_lost_reading_after_a_cut_is_the_memavailable_rule(self):
        scaler = at_ceiling()
        self.assertEqual(step(scaler, 100, 40, psi=psi(20)), 30)
        # The reading goes: growth resumes on the MemAvailable rule, after the cut's interval.
        self.assertEqual(step(scaler, 110, 40), 30)
        self.assertEqual(step(scaler, 130, 40), 40)
        self.assertEqual(step(scaler, 160, 40), 50)

    def test_a_restart_keeps_the_pacing_of_the_last_cut(self):
        scaler = at_ceiling()
        self.assertEqual(step(scaler, 100, 40, psi=psi(20)), 30)
        restarted = host.Scaler(dict(worker_admission=scaler.decision, active_worker_limit=30, memory_pressure=[]))
        self.assertEqual(step(restarted, 110, 40, psi=psi(20)), 30)
        self.assertEqual(step(restarted, 130, 40, psi=psi(20)), 15)


class PressureHold(unittest.TestCase):
    """Between 3 and 10% the allowance holds; below 3% (avg60 and avg10) MemAvailable decides."""

    def test_moderate_pressure_holds_a_reduced_allowance(self):
        scaler = at_ceiling()
        self.assertEqual(step(scaler, 100, 40, psi=psi(20)), 30)
        for now in range(130, 600, 30):
            self.assertEqual(step(scaler, now, 40, psi=psi(6)), 30)
        self.assertTrue(scaler.decision["reason"].startswith("host memory pressure holding admission"))
        # avg60 under 3% but avg10 not yet: still holding.
        self.assertEqual(step(scaler, 630, 40, psi=psi(2, avg10=4)), 30)
        # Both under 3%: growth as without PSI, a sixth of the maximum each interval.
        self.assertEqual(step(scaler, 660, 40, psi=psi(2)), 40)
        self.assertTrue(scaler.decision["reason"].startswith("host memory headroom recovering"))
        self.assertEqual(step(scaler, 690, 40, psi=psi(2)), 50)

    def test_moderate_pressure_leaves_a_full_allowance_alone(self):
        scaler = at_ceiling()
        self.assertEqual(step(scaler, 100, 40, psi=psi(9.9)), 60)
        self.assertEqual(scaler.decision["state"], "at_ceiling")

    def test_moderate_pressure_lets_an_allowance_at_zero_back_to_one_step(self):
        scaler = at_ceiling()
        for now in range(100, 400, 30):
            step(scaler, now, 0)
        self.assertEqual(scaler.target, 0)
        # MemAvailable has recovered but PSI sits at 7%: back to one step (10 of 60), no further.
        limits = [step(scaler, now, 40, psi=psi(7)) for now in range(400, 700, 30)]
        self.assertEqual(set(limits), {10})

    def test_low_pressure_changes_nothing(self):
        plain, low = at_ceiling(), at_ceiling()
        availability = [40, 17, 15, 15, 21, 26, 40, 40, 40, 40]
        for n, available in enumerate(availability):
            self.assertEqual(step(plain, 100 + 30 * n, available), step(low, 100 + 30 * n, available, psi=psi(1)))


class PressureHoldGrowth(unittest.TestCase):
    """A host's worker_psi_hold_growth lets the allowance creep up in the 3 to 10% band."""

    def test_the_allowance_creeps_by_the_setting_each_interval(self):
        scaler = at_ceiling()
        self.assertEqual(step(scaler, 100, 40, psi=psi(20)), 30)
        limits = [step(scaler, 130 + 30 * n, 40, psi=psi(6), hold_growth=2) for n in range(5)]
        self.assertEqual(limits, [32, 34, 36, 38, 40])
        self.assertTrue(scaler.decision["reason"].startswith("host memory pressure moderate, growing slowly"))
        self.assertEqual(scaler.decision["next_worker_limit"], 42)
        # Without the setting it holds, as before.
        scaler = at_ceiling()
        step(scaler, 100, 40, psi=psi(20))
        self.assertEqual([step(scaler, 130 + 30 * n, 40, psi=psi(6)) for n in range(3)], [30, 30, 30])

    def test_from_zero_it_first_regains_one_step(self):
        scaler = at_ceiling()
        for now in range(100, 400, 30):
            step(scaler, now, 0)
        limits = [step(scaler, 400 + 30 * n, 40, psi=psi(6), hold_growth=2) for n in range(3)]
        self.assertEqual(limits, [10, 12, 14])

    def test_the_floor_and_headroom_still_bound_it(self):
        scaler = at_ceiling()
        step(scaler, 100, 40, psi=psi(20))
        # 21 GiB is within one footprint of the reserve: no room, no creep.
        self.assertEqual(step(scaler, 130, 21.0, psi=psi(6), hold_growth=2), 30)
        # Under the reserve the shortfall cuts, setting or not.
        self.assertEqual(step(scaler, 160, 17.0, psi=psi(6), hold_growth=2), 28)

    def test_no_creep_on_a_spike_or_while_pressure_is_easing_from_high(self):
        scaler = at_ceiling()
        step(scaler, 100, 40, psi=psi(20))
        # avg60 in the band but avg10 at 12%: hold.
        self.assertEqual(step(scaler, 130, 40, psi=psi(6, avg10=12), hold_growth=2), 30)
        # avg60 still 12% but avg10 down to 5%: the easing hold, not growth.
        self.assertEqual(step(scaler, 160, 40, psi=psi(12, avg10=5), hold_growth=2), 30)
        # High again: the cut as before.
        self.assertEqual(step(scaler, 190, 40, psi=psi(12), hold_growth=2), 21)

    def test_a_stale_runner_list_stops_the_creep(self):
        scaler = at_ceiling()
        step(scaler, 100, 40, psi=psi(20))
        # The list holds 30: no creep past it, and nothing kept to release later.
        for n in range(3):
            self.assertEqual(step(scaler, 130 + 30 * n, 40, psi=psi(6), hold_growth=2, held=30), 30)
        self.assertEqual(scaler.target, 30)
        self.assertIsNone(scaler.decision["next_worker_limit"])
        # The list returns under easing-high pressure: still 30.
        self.assertEqual(step(scaler, 230, 40, psi=psi(12, avg10=5), hold_growth=2), 30)
        # And creep resumes from 30 once back in the band.
        self.assertEqual(step(scaler, 260, 40, psi=psi(6), hold_growth=2), 32)

    def test_no_creep_below_the_band(self):
        scaler = at_ceiling()
        step(scaler, 100, 40, psi=psi(20))
        # avg60 under 3% but avg10 4%: the strict hold, not the creep.
        self.assertEqual(step(scaler, 130, 40, psi=psi(2, avg10=4), hold_growth=2), 30)

    def test_the_setting_is_read_from_host_json(self):
        self.assertEqual(host.worker_psi_hold_growth({}), 0)
        self.assertEqual(host.worker_psi_hold_growth(dict(worker_psi_hold_growth=2)), 2)
        for bad in (True, -1, 1.5, "2", None):
            self.assertEqual(host.worker_psi_hold_growth(dict(worker_psi_hold_growth=bad)), 0, bad)


class PressureAndFloor(unittest.TestCase):
    """MemAvailable under the reserve still cuts, whatever PSI says; high PSI cuts on top."""

    def test_the_floor_cuts_under_low_pressure(self):
        scaler = at_ceiling()
        self.assertEqual(step(scaler, 100, 15.0, psi=psi(0)), 57)
        self.assertTrue(scaler.decision["reason"].startswith("host memory headroom below reserve"))
        limits = [step(scaler, 100 + t, 15.0, psi=psi(0)) for t in range(0, 900, 5)]
        self.assertEqual(limits[-1], 0)

    def test_high_pressure_cuts_on_top_of_a_shortfall(self):
        scaler = at_ceiling()
        # 5 GiB short is three workers, and 20% PSI halves what is left (57), rounding the cut up.
        self.assertEqual(step(scaler, 100, 15.0, psi=psi(20)), 28)
        self.assertTrue(scaler.decision["reason"].startswith("host memory headroom below reserve"))
        self.assertIn("memory pressure 20.0%", scaler.decision["reason"])

    def test_low_pressure_does_not_lift_the_floor(self):
        scaler = at_ceiling()
        self.assertEqual(step(scaler, 100, 21.0, psi=psi(0)), 60)
        self.assertEqual(step(scaler, 105, 19.0, psi=psi(0)), 59)
        self.assertEqual(step(scaler, 140, 21.0, psi=psi(0)), 59)


class RampLimit(unittest.TestCase):
    """Growth of a memory-limited allowance is at most worker_ramp_workers in any worker_ramp_seconds."""

    RAMP = (4, 180)

    def assert_paced(self, series):
        """No more than 4 workers of growth in any 3 minutes of (time, allowance) passes."""
        for at, _ in series:
            before = [limit for now, limit in series if now < at]
            if not before:
                continue
            within = [limit for now, limit in series if at <= now < at + 180]
            self.assertLessEqual(max(within) - before[-1], 4, at)

    def drained(self):
        scaler = at_ceiling()
        for now in range(100, 400, 30):
            step(scaler, now, 0, ramp=self.RAMP)
        self.assertEqual(scaler.target, 0)
        return scaler

    def test_a_reopening_admits_a_few_workers_every_few_minutes(self):
        # 21 Dec 2026: 6 to 35 of 35 in 3.5 minutes on chungus5. With the ramp, 4 every 3 minutes.
        scaler = self.drained()
        limits = {now: step(scaler, now, 100, psi=psi(1), ramp=self.RAMP) for now in range(400, 1500, 30)}
        self.assertEqual(limits[400], 4)
        self.assertEqual({limits[now] for now in range(430, 580, 30)}, {4})
        self.assertEqual(limits[580], 8)
        self.assertEqual(limits[760], 12)
        # Never more than 4 new in any 3 minutes, and it reaches the maximum.
        self.assert_paced(sorted(limits.items()))
        more = [step(scaler, now, 100, psi=psi(1), ramp=self.RAMP) for now in range(1500, 3200, 30)]
        self.assertEqual(more[-1], 60)
        self.assertEqual(scaler.decision["state"], "at_ceiling")

    def test_the_decision_names_the_pacing_and_the_next_increase(self):
        scaler = self.drained()
        self.assertEqual(step(scaler, 400, 100, ramp=self.RAMP), 4)
        self.assertEqual(scaler.decision["next_increase_at"], 580)
        self.assertEqual(step(scaler, 430, 100, ramp=self.RAMP), 4)
        self.assertTrue(scaler.decision["reason"].startswith("host memory headroom recovering, pacing new rounds"),
                        scaler.decision["reason"])
        self.assertEqual(scaler.decision["next_increase_at"], 580)
        self.assertEqual(scaler.decision["next_worker_limit"], 8)
        self.assertEqual(scaler.decision["ramp_grown"], [[400, 4]])

    def test_cuts_are_not_paced(self):
        scaler = self.drained()
        for now in range(400, 1000, 30):
            step(scaler, now, 100, ramp=self.RAMP)
        self.assertEqual(scaler.target, 16)
        # High pressure halves at once, and a shortfall cuts at once, whatever the ramp has used.
        self.assertEqual(step(scaler, 1001, 100, psi=psi(20), ramp=self.RAMP), 8)
        self.assertEqual(step(scaler, 1002, 15.0, psi=psi(20), ramp=self.RAMP), 5)

    def test_regrowth_after_a_cut_shares_the_budget(self):
        scaler = self.drained()
        self.assertEqual(step(scaler, 400, 100, ramp=self.RAMP), 4)
        self.assertEqual(step(scaler, 401, 18.0, ramp=self.RAMP), 3)
        # Back 30 s later: the 4 already started in this window count, so it waits for the window.
        self.assertEqual(step(scaler, 431, 100, ramp=self.RAMP), 3)
        self.assertEqual(step(scaler, 580, 100, ramp=self.RAMP), 7)

    def test_it_never_holds_at_zero(self):
        # Moderate pressure lets an allowance at 0 back to one step (10 of 60): it gets there, paced.
        scaler = self.drained()
        limits = [step(scaler, now, 40, psi=psi(7), ramp=self.RAMP) for now in range(400, 1200, 30)]
        self.assertEqual(limits[0], 4)
        self.assertEqual(limits[-1], 10)
        self.assertEqual(set(limits), {4, 8, 10})
        # And the hold-band creep is paced the same way.
        scaler = self.drained()
        times = range(400, 1300, 30)
        limits = [step(scaler, now, 40, psi=psi(6), hold_growth=1, ramp=self.RAMP) for now in times]
        self.assertEqual(limits[:7], [4, 4, 4, 4, 4, 4, 8])
        self.assertGreater(limits[-1], 10)
        self.assert_paced(list(zip(times, limits)))

    def test_creep_within_the_budget_keeps_its_pace(self):
        scaler = at_ceiling()
        self.assertEqual(step(scaler, 100, 40, psi=psi(20), ramp=self.RAMP), 30)
        limits = [step(scaler, 130 + 30 * n, 40, psi=psi(6), hold_growth=1, ramp=self.RAMP) for n in range(7)]
        self.assertEqual(limits, [31, 32, 33, 34, 34, 34, 35])

    def test_no_growth_piles_up_behind_a_stale_runner_list(self):
        scaler = self.drained()
        # The list holds 4 for ten minutes: nothing accrues past it to release when it returns.
        for now in range(400, 1000, 30):
            self.assertEqual(step(scaler, now, 100, ramp=self.RAMP, held=4), 4)
        self.assertEqual(scaler.target, 4)
        self.assertTrue(scaler.held_back)
        self.assertEqual(step(scaler, 1000, 100, ramp=self.RAMP), 8)
        # Held at 8 but with no memory room either: memory is what holds it, not the list.
        step(scaler, 1030, 21.0, ramp=self.RAMP, held=8)
        self.assertFalse(scaler.held_back)

    def test_a_fractional_window_still_forecasts(self):
        scaler = self.drained()
        ramp = (4, 180.3)
        self.assertEqual(step(scaler, 400.125, 100, ramp=ramp), 4)
        self.assertEqual(scaler.decision["next_increase_at"], 400.125 + 180.3)
        self.assertEqual(scaler.decision["next_worker_limit"], 8)
        self.assertEqual(step(scaler, 400.125 + 180.3, 100, ramp=ramp), 8)

    def test_the_forecast_is_the_budget_at_the_next_increase(self):
        scaler = self.drained()
        # 1 at 400 (one footprint of room), 2 at 550: at 580 the 1 has left the window, so 3 are free.
        self.assertEqual(step(scaler, 400, 22.5, ramp=self.RAMP), 1)
        self.assertEqual(step(scaler, 550, 24.5, ramp=self.RAMP), 3)
        # Paced 30 s after that change; by then 2 are free, not today's 1.
        self.assertEqual(step(scaler, 560, 100, ramp=self.RAMP), 3)
        self.assertEqual(scaler.decision["next_increase_at"], 580)
        self.assertEqual(scaler.decision["next_worker_limit"], 5)
        self.assertEqual(step(scaler, 580, 100, ramp=self.RAMP), 5)

    def test_a_restart_keeps_the_ramp(self):
        scaler = self.drained()
        self.assertEqual(step(scaler, 400, 100, ramp=self.RAMP), 4)
        status = dict(worker_admission=scaler.decision, active_worker_limit=4, memory_pressure=[])
        restarted = host.Scaler(status)
        self.assertEqual(step(restarted, 440, 100, ramp=self.RAMP), 4)
        self.assertEqual(step(restarted, 580, 100, ramp=self.RAMP), 8)
        # Garbage in a status file is ignored.
        broken = dict(status, worker_admission=dict(scaler.decision, ramp_grown=[[1, "x"], "y", [None, 2], [5, 0]]))
        self.assertEqual(host.Scaler(broken).grown, [])

    def test_no_ramp_is_the_earlier_pace(self):
        plain, off = self.drained(), self.drained()
        for now in range(400, 1000, 30):
            self.assertEqual(step(plain, now, 100), step(off, now, 100, ramp=(0, 180)))
            self.assertEqual(plain.decision, off.decision)
        self.assertEqual(plain.target, 60)

    def test_the_setting_is_read_from_host_json(self):
        self.assertEqual(host.worker_ramp({}), (4, 180))
        self.assertEqual(host.worker_ramp(dict(worker_ramp_workers=2, worker_ramp_seconds=120)), (2, 120))
        self.assertEqual(host.worker_ramp(dict(worker_ramp_workers=0)), (0, 180))
        for bad in (True, -1, 1.5, "2", None):
            self.assertEqual(host.worker_ramp(dict(worker_ramp_workers=bad)), (4, 180), bad)
        for bad in (True, -1, 0, "60", None, float("inf"), float("nan"), 10**400, 86401):
            self.assertEqual(host.worker_ramp(dict(worker_ramp_seconds=bad)), (4, 180), bad)


class UnreadablePressure(unittest.TestCase):
    def test_no_reading_is_the_memavailable_rule(self):
        plain, unread = at_ceiling(), at_ceiling()
        availability = [40, 17, 15, 15, 21, 26, 40, 0, 40, 40, 40]
        for n, available in enumerate(availability):
            now = 100 + 30 * n
            self.assertEqual(step(plain, now, available), step(unread, now, available, psi=None))
            self.assertEqual(plain.decision, unread.decision)

    def test_the_reader(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "memory"
            path.write_text("some avg10=7.43 avg60=8.32 avg300=12.97 total=21909273624\n"
                            "full avg10=7.12 avg60=8.01 avg300=12.95 total=21259584124\n")
            self.assertEqual(capabilities.host_memory_psi(path), dict(avg10=7.12, avg60=8.01, avg300=12.95))
            for broken in ("", "full avg10=20 avg60=1 avg60=20 avg300=20 total=1\n", "some avg10=1 avg60=1 avg300=1 total=1\n", "full avg10=x avg60=1 avg300=1\n",
                           "full avg10=1 avg300=1\n", "full avg10=nan avg60=1 avg300=1\n", "full avg10=120 avg60=1 avg300=1\n"):
                path.write_text(broken)
                self.assertIsNone(capabilities.host_memory_psi(path), broken)
            self.assertIsNone(capabilities.host_memory_psi(Path(directory) / "missing"))


class FleetSlicePressure(unittest.TestCase):
    """Fleet's own slice's PSI acts first; the host's only when it is high and either MemAvailable
    is near the reserve or Fleet's own pressure is above its low band."""

    def test_another_users_stall_alone_does_not_cut(self):
        # chungus5, 23 Dec 2026: host full avg60 10 to 12%, the fleet slice 0.02%, 54 GiB available.
        scaler = at_ceiling()
        for n in range(6):
            self.assertEqual(step(scaler, 100 + 30 * n, 54, psi=psi(12), fleet_psi=psi(0.02)), 60)
        self.assertEqual(scaler.decision["state"], "at_ceiling")
        self.assertEqual(scaler.decision["memory_psi_source"], "fleet")
        self.assertEqual(scaler.decision["memory_psi"], psi(0.02))
        self.assertEqual(scaler.decision["fleet_memory_psi"], psi(0.02))
        self.assertEqual(scaler.decision["host_memory_psi"], psi(12))
        # A host-only hold band does not hold a reduced allowance either: it grows as without PSI.
        scaler = at_ceiling()
        step(scaler, 100, 15.0)  # a shortfall: 57
        self.assertEqual(step(scaler, 130, 40, psi=psi(6), fleet_psi=psi(1)), 60)

    def test_our_own_stall_cuts(self):
        scaler = at_ceiling()
        self.assertEqual(step(scaler, 100, 54, psi=psi(4), fleet_psi=psi(20)), 30)
        self.assertEqual(scaler.decision["memory_psi_source"], "fleet")
        self.assertTrue(scaler.decision["reason"].startswith("fleet memory pressure high: 54.0 GiB available"))
        self.assertIn("fleet memory pressure 20.0% (PSI full avg60, host 4.0%); 30 of 60", scaler.decision["reason"])
        # Moderate pressure of our own holds, whatever the host says.
        self.assertEqual(step(scaler, 130, 54, psi=psi(1), fleet_psi=psi(6)), 30)
        self.assertTrue(scaler.decision["reason"].startswith("fleet memory pressure holding admission"))

    def test_host_stall_with_our_own_moderate_pressure_cuts(self):
        # Our CI's stall shows in the host's reading more than in the slice's "full" line.
        scaler = at_ceiling()
        self.assertEqual(step(scaler, 100, 54, psi=psi(20), fleet_psi=psi(4)), 30)
        self.assertEqual(scaler.decision["memory_psi_source"], "host")
        self.assertEqual(scaler.decision["memory_psi"], psi(20))
        self.assertTrue(scaler.decision["reason"].startswith("host memory pressure high: 54.0 GiB available"))
        self.assertIn("host memory pressure 20.0% (PSI full avg60, fleet 4.0%); 30 of 60", scaler.decision["reason"])
        # A recent stall of our own (avg10) counts as above the low band too.
        scaler = at_ceiling()
        self.assertEqual(step(scaler, 100, 54, psi=psi(20), fleet_psi=psi(1, avg10=5)), 30)

    def test_host_stall_with_memavailable_near_the_reserve_cuts(self):
        # BUSY_RESERVE 20 GiB: under 30 GiB is near it.
        scaler = at_ceiling()
        self.assertEqual(step(scaler, 100, 29, psi=psi(20), fleet_psi=psi(0.1)), 30)
        self.assertEqual(scaler.decision["memory_psi_source"], "host")
        far = at_ceiling()
        self.assertEqual(step(far, 100, 31, psi=psi(20), fleet_psi=psi(0.1)), 60)
        self.assertEqual(far.decision["memory_psi_source"], "fleet")

    def test_a_host_reading_in_its_hold_band_never_acts_beside_the_slice(self):
        scaler = at_ceiling()
        step(scaler, 100, 40, fleet_psi=psi(20))  # 30
        # The host at 9% and near the reserve, the slice low: the slice's reading decides.
        self.assertEqual(admission_source(psi(9), psi(1), 25), "fleet")
        self.assertEqual(step(scaler, 130, 40, psi=psi(9), fleet_psi=psi(1)), 40)

    def test_an_unreadable_slice_falls_back_to_the_host(self):
        for fleet in (None, {}):
            scaler = at_ceiling()
            self.assertEqual(step(scaler, 100, 54, psi=psi(12), fleet_psi=fleet), 42)
            self.assertEqual(scaler.decision["memory_psi_source"], "host")
            self.assertIsNone(scaler.decision["fleet_memory_psi"])
            self.assertIn("host memory pressure 12.0% (PSI full avg60, fleet slice unreadable)",
                          scaler.decision["reason"])
        # Neither reading: the MemAvailable rule alone.
        scaler = at_ceiling()
        self.assertEqual(step(scaler, 100, 54, psi=None, fleet_psi=None), 60)
        self.assertIsNone(scaler.decision["memory_psi_source"])

    def test_the_worse_reading_acts_when_both_are_high(self):
        self.assertEqual(admission_source(psi(15), psi(25), 54), "fleet")
        self.assertEqual(admission_source(psi(25), psi(15), 54), "host")
        # A host reading that is easing (avg10 under 10%) never masks a confirmed cut of our own.
        self.assertEqual(admission_source(psi(20, avg10=5), psi(12, avg10=15), 54), "fleet")
        scaler = at_ceiling()
        self.assertEqual(step(scaler, 100, 54, psi=psi(20, avg10=5), fleet_psi=psi(12, avg10=15)), 42)
        self.assertEqual(scaler.decision["memory_psi_source"], "fleet")

    def test_memavailable_at_the_edge_of_the_reserve_does_not_alternate_cuts_and_growth(self):
        # BUSY_RESERVE 20 GiB: the host's 20% starts acting under 30 GiB and keeps acting to 35.
        scaler = at_ceiling()
        limits = [step(scaler, 100 + 30 * n, available, psi=psi(20), fleet_psi=psi(0.1), ramp=(4, 180))
                  for n, available in enumerate([29.9, 30.1, 29.9, 30.1, 34.9])]
        self.assertEqual(limits, [30, 15, 7, 3, 1])
        self.assertEqual(scaler.decision["memory_psi_source"], "host")
        # A restart keeps that; clear of 35 GiB, the slice's low reading decides again.
        restarted = host.Scaler(dict(worker_admission=scaler.decision, active_worker_limit=1))
        self.assertEqual(step(restarted, 300, 34.9, psi=psi(20), fleet_psi=psi(0.1), ramp=(4, 180)), 0)
        self.assertEqual(step(restarted, 400, 35.1, psi=psi(20), fleet_psi=psi(0.1), ramp=(4, 180)), 4)
        self.assertEqual(restarted.decision["memory_psi_source"], "fleet")

    def test_the_hold_band_setting_still_applies_to_the_acting_reading(self):
        store_config = dict(worker_psi_hold_growth=2)
        self.assertEqual(host.worker_psi_hold_growth(store_config), 2)
        scaler = at_ceiling()
        self.assertEqual(step(scaler, 100, 40, fleet_psi=psi(20)), 30)
        self.assertEqual(step(scaler, 130, 40, psi=psi(1), fleet_psi=psi(6), hold_growth=2, ramp=None), 32)
        self.assertTrue(scaler.decision["reason"].startswith("fleet memory pressure moderate, growing slowly"))


def admission_source(host_psi, fleet_psi, available):
    return host.admission_psi(fleet_psi, host_psi, available=int(available * GIB), reserve=BUSY_RESERVE)[1]


class SlicePressureReader(unittest.TestCase):
    def test_the_slice_reader_and_its_test_hook(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "memory.pressure"
            path.write_text("some avg10=0.10 avg60=0.20 avg300=0.30 total=1\n"
                            "full avg10=0.01 avg60=0.02 avg300=0.03 total=1\n")
            self.assertEqual(capabilities.fleet_memory_psi(path), dict(avg10=0.01, avg60=0.02, avg300=0.03))
            with patch.dict(os.environ, TAUCETI_FLEET_SLICE_MEMORY_PSI=str(path)):
                self.assertEqual(capabilities.fleet_memory_psi(), dict(avg10=0.01, avg60=0.02, avg300=0.03))
            self.assertIsNone(capabilities.fleet_memory_psi(Path(directory) / "missing"))

    def test_the_slice_is_found_from_the_user_manager_or_systemd(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            uid = os.getuid()
            manager = f"user.slice/user-{uid}.slice/user@{uid}.service"
            slice_dir = root / manager / "tauceti.slice" / "tauceti-fleet.slice"
            slice_dir.mkdir(parents=True)
            (slice_dir / "memory.pressure").write_text("full avg10=1.00 avg60=2.00 avg300=3.00 total=1\n")
            proc = root / "cgroup"
            proc.write_text(f"0::/{manager}/app.slice/tauceti-fleet.service\n")
            shown = Mock(return_value=Mock(returncode=0, stdout=f"/{manager}/tauceti.slice/tauceti-fleet.slice\n"))
            with patch.object(capabilities, "CGROUP_ROOT", root):
                # The user manager's path needs no systemctl.
                with patch.object(capabilities, "run", shown):
                    self.assertEqual(capabilities.fleet_slice_cgroup(proc), slice_dir)
                shown.assert_not_called()
                with patch.dict(os.environ, {"TAUCETI_FLEET_SLICE_MEMORY_PSI": ""}):
                    with patch.object(capabilities, "fleet_slice_cgroup", return_value=slice_dir):
                        self.assertEqual(capabilities.fleet_memory_psi(), dict(avg10=1.0, avg60=2.0, avg300=3.0))
                # Another user's manager is never this controller's slice.
                other = f"user.slice/user-{uid + 1}.slice/user@{uid + 1}.service"
                (root / other / "tauceti.slice" / "tauceti-fleet.slice").mkdir(parents=True)
                (root / other / "tauceti.slice" / "tauceti-fleet.slice" / "memory.pressure").write_text("")
                proc.write_text(f"0::/{other}/app.slice/x.service\n")
                with patch.object(capabilities, "run", Mock(return_value=Mock(returncode=1, stdout=""))):
                    self.assertIsNone(capabilities.fleet_slice_cgroup(proc))
                # An inaccessible path is no slice, not an error.
                proc.write_text(f"0::/{manager}/app.slice/tauceti-fleet.service\n")
                with (patch.object(capabilities, "run", Mock(return_value=Mock(returncode=1, stdout=""))),
                      patch.object(Path, "is_file", side_effect=PermissionError("denied"))):
                    self.assertIsNone(capabilities.fleet_slice_cgroup(proc))
                # A process outside any user manager: systemd's ControlGroup, if its file exists.
                proc.write_text("0::/system.slice/cron.service\n")
                with patch.object(capabilities, "run", shown):
                    self.assertEqual(capabilities.fleet_slice_cgroup(proc), slice_dir)
                    self.assertEqual(capabilities.fleet_slice_cgroup(root / "missing"), slice_dir)
                for failed in (Mock(return_value=Mock(returncode=0, stdout="\n")),
                               Mock(return_value=Mock(returncode=1, stdout="")),
                               Mock(return_value=Mock(returncode=0, stdout="/elsewhere/other.slice\n")),
                               Mock(side_effect=capabilities.FleetError("systemctl timed out"))):
                    with patch.object(capabilities, "run", failed):
                        self.assertIsNone(capabilities.fleet_slice_cgroup(proc))
                # A named directory without its pressure file is no slice either.
                (slice_dir / "memory.pressure").unlink()
                with patch.object(capabilities, "run", shown):
                    self.assertIsNone(capabilities.fleet_slice_cgroup(proc))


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

    def run_passes(self, passes, caps=None, psi_reader=None, workers=6, fleet_reader=None, statuses=None):
        """One controller pass per (MemAvailable GiB, worker pinned GiB[, PSI full avg10, avg60]) entry,
        5 s apart; without the PSI pair the host's PSI file is unreadable."""
        clock = [1_000_000.0]
        published, handlers = [], {}
        ids = [f"w{n}" for n in range(1, workers + 1)]

        def current():
            return passes[min(len(published), len(passes) - 1)]

        def publish(path, value):
            name = Path(path).name
            if name == "admission.json" and value["reason"] != "controller stopped":
                published.append((len(value["workers"]), value["reason"]))
            elif name == "status.json":
                if statuses is not None:
                    statuses.append(value)
                clock[0] += 5
                if len(published) == len(passes):
                    handlers[signal.SIGTERM]()

        def memory():
            return dict(pinned=current()[1] * GIB, working_set=current()[1] * GIB, swap=0, maximum=100 * GIB)

        def psi():
            if len(current()) < 4:
                return None
            return dict(avg10=float(current()[2]), avg60=float(current()[3]), avg300=float(current()[3]))

        with (
            patch.multiple(
                host,
                install_pressure_service=Mock(),
                resources=caps or (lambda: dict(memory_total=int(125.4 * GIB),
                                                memory_available=int(current()[0] * GIB))),
                cpu_sample=Mock(return_value=(10, 9)),
                collect_ci_results=Mock(),
                worker_config=Mock(return_value=ids),
                start_workers=Mock(),
                worker_statuses=lambda: [dict(id=w, state="running", alive=True, heartbeat_at=clock[0]) for w in ids],
                worker_memory=memory,
                host_memory_psi=psi_reader or psi,
                fleet_memory_psi=fleet_reader or (lambda: None),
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

    def test_an_unreadable_host_pauses_every_worker(self):
        store.update_host(workers_enabled=True, max_workers=6, ci_enabled=False)
        unreadable = Mock(return_value=dict(cpus=0, memory_total=0, memory_available=0, cgroup=None))
        published = self.run_passes([(0, 12), (0, 12)], caps=unreadable)
        self.assertEqual(published, [(0, "host memory measurement unavailable")] * 2)

    def test_a_restart_keeps_the_hard_limit_pause_until_85_percent(self):
        store.update_host(workers_enabled=True, max_workers=6, ci_enabled=False)
        store.atomic(host.state_dir() / "status.json", dict(
            worker_admission=dict(state="paused"), memory_pressure=["worker working set near hard memory limit"]))
        # 87% of the hard limit: below the 90% pause, above the 85% resume.
        published = self.run_passes([(40, 87), (40, 80)])
        self.assertEqual(published[0], (0, "worker working set near hard memory limit"))
        self.assertEqual(published[1][0], 0)
        self.assertTrue(published[1][1].startswith("host memory headroom recovering"))


    def test_pressure_cuts_holds_and_lets_growth_through(self):
        store.update_host(workers_enabled=True, max_workers=6, ci_enabled=False)
        published = self.run_passes([
            (40, 12, 1, 1),  # at the ceiling
            (40, 12, 30, 20),  # 20% PSI with ample MemAvailable: half at once
            *[(40, 12, 30, 20)] * 5,  # within the interval: held
            (40, 12, 30, 20),  # 30 s on, still high: half again
            *[(40, 12, 6, 6)] * 12,  # moderate pressure: held, not grown
            *[(40, 12, 1, 1)] * 7,  # low pressure: one more after the interval
        ])
        counts = [count for count, _ in published]
        self.assertEqual(counts[:8], [6, 3, 3, 3, 3, 3, 3, 1])
        self.assertTrue(published[1][1].startswith("host memory pressure high: 40.0 GiB available"))
        self.assertIn("20.0% (PSI full avg60, fleet slice unreadable); 3 of 6 workers allowed", published[1][1])
        self.assertEqual(set(counts[8:20]), {1})
        self.assertTrue(published[19][1].startswith("host memory pressure holding admission"))
        self.assertEqual(counts[20:], [2, 2, 2, 2, 2, 2, 3])

    def test_pressure_and_the_floor_together(self):
        store.update_host(workers_enabled=True, max_workers=6, ci_enabled=False)
        published = self.run_passes([
            (40, 12, 1, 1),
            (17, 12, 1, 1),  # 3 GiB short, low PSI: the floor cuts two, as without PSI
            (17, 12, 25, 25),  # the same shortfall and 25% PSI: half of the four left, at once
        ])
        self.assertEqual([count for count, _ in published], [6, 4, 2])
        self.assertTrue(published[2][1].startswith("host memory headroom below reserve: 17.0 GiB available"))

    def test_an_unreadable_pressure_file_keeps_the_memavailable_rule(self):
        store.update_host(workers_enabled=True, max_workers=6, ci_enabled=False)
        passes = [(40, 12), (17, 12), (21, 12), *[(40, 12)] * 8]
        plain = self.run_passes(passes)
        with tempfile.TemporaryDirectory() as directory:
            broken = Path(directory) / "memory"
            broken.write_text("full avg10=garbage\n")
            unreadable = self.run_passes(passes, psi_reader=lambda: capabilities.host_memory_psi(broken))
            missing = self.run_passes(passes, psi_reader=lambda: capabilities.host_memory_psi(Path(directory) / "x"))
        self.assertEqual(unreadable, plain)
        self.assertEqual(missing, plain)
        self.assertEqual([count for count, _ in plain], [6, 4, 4, 4, 4, 4, 4, 5, 5, 5, 5])

    def test_the_slice_reading_decides_and_status_records_both(self):
        store.update_host(workers_enabled=True, max_workers=6, ci_enabled=False)
        own = [0.1]
        statuses = []
        published = self.run_passes(
            [(40, 12, 12, 12), (40, 12, 12, 12), (40, 12, 30, 20)],
            fleet_reader=lambda: dict(avg10=own[0], avg60=own[0], avg300=own[0]), statuses=statuses)
        # Another user's 12% leaves all six; 20% on the host with ample memory and the slice low too.
        self.assertEqual([count for count, _ in published], [6, 6, 6])
        decision = statuses[0]["worker_admission"]
        self.assertEqual(decision["memory_psi_source"], "fleet")
        self.assertEqual(decision["host_memory_psi"]["avg60"], 12.0)
        self.assertEqual(decision["fleet_memory_psi"]["avg60"], 0.1)
        own[0] = 5.0
        published = self.run_passes([(40, 12, 1, 1), (40, 12, 30, 20)],
                                    fleet_reader=lambda: dict(avg10=own[0], avg60=own[0], avg300=own[0]))
        self.assertEqual(published[1][0], 3)
        self.assertTrue(published[1][1].startswith("host memory pressure high: 40.0 GiB available"))
        self.assertIn("host memory pressure 20.0% (PSI full avg60, fleet 5.0%); 3 of 6", published[1][1])

    def test_the_host_setting_lets_admission_creep_under_moderate_pressure(self):
        store.update_host(workers_enabled=True, max_workers=6, ci_enabled=False, worker_psi_hold_growth=1)
        published = self.run_passes([
            (40, 12, 1, 1),
            (40, 12, 30, 20),  # half: 3
            *[(40, 12, 6, 6)] * 12,  # moderate: one more each 30 s after the cut, where it would hold
        ])
        counts = [count for count, _ in published]
        self.assertEqual(counts[:2], [6, 3])
        self.assertEqual(counts[-1], 5)
        self.assertTrue(published[-1][1].startswith("host memory pressure moderate, growing slowly"))

    def test_a_reopening_is_paced_by_the_host_ramp(self):
        store.update_host(workers_enabled=True, max_workers=24, ci_enabled=False)
        published = self.run_passes([
            (40, 12, 1, 1),  # at the ceiling
            (40, 95, 1, 1),  # the workers' hard limit: every worker paused
            *[(80, 12, 1, 1)] * 48,  # recovered: the default ramp, 4 every 3 minutes (36 passes)
        ], workers=24)
        counts = [count for count, _ in published]
        self.assertEqual(counts[:2], [24, 0])
        grown = [n for n, (a, b) in enumerate(zip(counts, counts[1:]), 1) if b > a]
        self.assertEqual([counts[n] for n in grown], [4, 8])
        self.assertEqual(grown[1] - grown[0], 36)
        self.assertTrue(published[grown[0] + 6][1].startswith("host memory headroom recovering, pacing new rounds"))

    def test_the_host_ramp_setting(self):
        store.update_host(workers_enabled=True, max_workers=24, ci_enabled=False, worker_ramp_workers=0)
        published = self.run_passes([(40, 12, 1, 1), (40, 95, 1, 1), *[(80, 12, 1, 1)] * 40], workers=24)
        # Off: a sixth of the maximum every 30 s, as before.
        self.assertEqual(published[-1][0], 24)

if __name__ == "__main__":
    unittest.main()
