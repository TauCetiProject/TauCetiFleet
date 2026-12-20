import os
import signal
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import fleet_test_home  # noqa: F401  # isolates HOME, XDG and systemctl; keep before project imports

from tauceti_fleet import host, store

GIB = 1024**3
IDS = [f"w{n}" for n in range(1, 7)]
NOW = 1_000_000.0


def status(worker, state, **fields):
    return dict(dict(id=worker, state=state, alive=True, heartbeat_at=NOW - 1), **fields)


def order(statuses, previous=(), now=NOW):
    return host.admission_order(IDS, statuses, previous, now=now)


class AdmissionOrder(unittest.TestCase):
    """A reduced allowance keeps its cohort, then goes to held launches, rounds under way, the rest."""

    def test_no_status_keeps_the_configured_order(self):
        self.assertEqual(order(None), IDS)
        self.assertEqual(order([]), IDS)

    def test_held_launches_oldest_first_then_rounds_under_way(self):
        statuses = [
            status("w1", "idle"),
            status("w2", "waiting-capacity", next_action_at=NOW + 5),  # between rounds
            status("w3", "waiting-capacity", launch_held_since=NOW - 100),
            status("w4", "verifying", phase="fix"),
            status("w5", "waiting-capacity", launch_held_since=NOW - 200),
            status("w6", "running", phase="review"),
        ]
        self.assertEqual(order(statuses), ["w5", "w3", "w4", "w6", "w1", "w2"])

    def test_the_admitted_cohort_keeps_its_places(self):
        # Last pass admitted w4, w5 and w6. Whatever they do now, including starting a new survey,
        # they keep the first places, so held launches only take places the allowance adds. Within
        # the cohort, rounds under way come first, in case the allowance shrinks.
        statuses = [
            status("w1", "idle"),
            status("w2", "waiting-capacity", launch_held_since=NOW - 50),
            status("w3", "running", phase="fix"),
            status("w4", "surveying"),
            status("w5", "running", phase="fix"),
            status("w6", "idle"),
        ]
        self.assertEqual(order(statuses, ["w4", "w5", "w6"]), ["w5", "w4", "w6", "w2", "w3", "w1"])

    def test_a_cohort_member_without_status_keeps_its_place(self):
        # Admitted moments ago (or by the previous controller), it has not reported yet.
        statuses = [status("w2", "waiting-capacity", launch_held_since=NOW - 50)]
        self.assertEqual(order(statuses, ["w4"])[:2], ["w4", "w2"])
        self.assertEqual(order(None, ["w4"])[:1], ["w4"])

    def test_workers_awaiting_definitions_rank_last(self):
        statuses = [status("w5", "waiting-capacity", launch_held_since=NOW - 50), status("w6", "running")]
        self.assertEqual(host.admission_order(IDS, statuses, now=NOW, held={"w5", "w1"}),
                         ["w6", "w2", "w3", "w4", "w1", "w5"])

    def test_malformed_rows_are_ignored(self):
        statuses = [
            status(["w1"], "running"),
            status("w2", ["running"]),
            status("w3", None),
            dict(status("w4", "running"), alive="yes"),
            "w5",
            status("w6", "running"),
        ]
        self.assertEqual(order(statuses), ["w6", "w1", "w2", "w3", "w4", "w5"])

    def test_dead_workers_and_expired_holds_lose_their_rank(self):
        statuses = [
            # A held mark only counts while the worker still waits for capacity, for one hold.
            status("w1", "surveying", launch_held_since=NOW - 100),
            status("w2", "waiting-capacity", launch_held_since=NOW - host.LAUNCH_HOLD_SECONDS - 1),
            dict(status("w3", "waiting-capacity", launch_held_since=NOW - 100), alive=False),
            # The wrapper died before it could publish alive=false.
            status("w4", "running", heartbeat_at=NOW - host.ADMISSION_HEARTBEAT_SECONDS - 1),
            status("w5", "waiting-capacity", launch_held_since=True),
            status("w6", "running", phase="fix"),
            status("retired", "running"),  # no longer configured: never admitted
        ]
        self.assertEqual(order(statuses), ["w6", "w1", "w2", "w3", "w4", "w5"])
        # Nor does a dead worker keep a place in the cohort.
        self.assertEqual(order(statuses, ["w4"]), ["w6", "w1", "w2", "w3", "w4", "w5"])


class Allot(unittest.TestCase):
    """Reordering only swaps workers whose definitions are interchangeable."""

    def test_each_kind_keeps_its_configured_share(self):
        # Two slot groups interleaved in configured order: a, b, a, b, a, b.
        kinds = {worker: "ab"[n % 2] for n, worker in enumerate(IDS)}
        ranked = ["w5", "w3", "w1", "w2", "w4", "w6"]  # every group "a" worker ranked first
        self.assertEqual(host.allot(IDS, 2, ranked, kinds), ["w5", "w2"])
        self.assertEqual(host.allot(IDS, 3, ranked, kinds), ["w5", "w3", "w2"])

    def test_unknown_kinds_keep_their_configured_places(self):
        self.assertEqual(host.allot(IDS, 2, list(reversed(IDS)), {}), ["w2", "w1"])
        same = dict.fromkeys(IDS, "same")
        self.assertEqual(host.allot(IDS, 2, list(reversed(IDS)), same), ["w6", "w5"])


class DaemonAdmission(unittest.TestCase):
    """The controller publishes the reordered allowance, using the previous pass's status."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        env = patch.dict(os.environ, {
            "TAUCETI_FLEET_" + key.upper(): str(Path(temporary.name) / key) for key in ("config", "state", "data")
        })
        env.start()
        self.addCleanup(env.stop)

    def run_passes(self, rounds, kinds=None):
        """One controller pass per entry of `rounds`: the worker status that pass reads afterwards."""
        clock = [NOW]
        admissions, handlers = [], {}

        def publish(path, value):
            name = Path(path).name
            if name == "admission.json" and value["reason"] != "controller stopped":
                admissions.append(value["workers"])
            elif name == "status.json":
                clock[0] += 5
                if len(admissions) == len(rounds):
                    handlers[signal.SIGTERM]()

        def statuses():
            return [dict(row, heartbeat_at=clock[0]) for row in rounds[max(0, len(admissions) - 1)]]

        with (
            patch.multiple(
                host,
                install_pressure_service=Mock(),
                resources=Mock(return_value=dict(memory_total=64 * GIB, memory_available=60 * GIB)),
                cpu_sample=Mock(return_value=(10, 9)),
                collect_ci_results=Mock(),
                worker_config=Mock(return_value=list(IDS)),
                start_workers=Mock(),
                worker_statuses=statuses,
                worker_memory=Mock(return_value=None),
                worker_headroom=Mock(return_value=4 * GIB),
                event=Mock(),
                atomic=publish,
                worker_kinds=Mock(return_value=dict.fromkeys(IDS, "same") if kinds is None else kinds),
            ),
            patch.object(host.vm, "slots_in_use", return_value=[]),
            patch.object(host.vm, "outstanding", return_value=False),
            patch.object(host.signal, "signal", side_effect=handlers.__setitem__),
            patch.object(host.time, "sleep"),
            patch.object(host.time, "time", side_effect=lambda: clock[0]),
        ):
            host.daemon()
        return admissions

    def test_a_fixed_allowance_admits_one_cohort_and_no_more(self):
        store.update_host(workers_enabled=True, max_workers=2, ci_enabled=False)
        idle = [status("w1", "idle"), status("w2", "idle")]
        # w1 and w2 start surveys under the first decision; w3 and w4 hold launches by then.
        surveying = [
            status("w1", "surveying"),
            status("w2", "surveying"),
            status("w3", "waiting-capacity", launch_held_since=NOW),
            status("w4", "waiting-capacity", launch_held_since=NOW),
        ]
        admissions = self.run_passes([idle, surveying, surveying])
        # The allowance does not grow, so the cohort it admitted keeps both places: two fixed
        # places never release a second cohort five seconds later.
        self.assertEqual(admissions, [["w1", "w2"], ["w1", "w2"], ["w1", "w2"]])

    def test_dead_workers_places_go_to_held_launches(self):
        store.update_host(workers_enabled=True, max_workers=2, ci_enabled=False)
        later = [
            dict(status("w1", "idle"), alive=False),
            dict(status("w2", "idle"), alive=False),
            status("w5", "waiting-capacity", launch_held_since=NOW),
            status("w6", "running"),
        ]
        self.assertEqual(self.run_passes([later, later]), [["w1", "w2"], ["w5", "w6"]])
        # Workers of unknown kind keep their configured places.
        self.assertEqual(self.run_passes([later, later], kinds={}), [["w1", "w2"], ["w1", "w2"]])

    def test_a_handover_keeps_the_current_cohort(self):
        store.update_host(workers_enabled=True, max_workers=2, ci_enabled=False)
        store.atomic(host.state_dir() / "admission.json", dict(version=1, expires_at=NOW + 60, workers=["w4", "w5"]))
        rows = [status("w4", "running"), status("w5", "surveying"), status("w1", "idle")]
        self.assertEqual(self.run_passes([rows, rows]), [["w4", "w5"], ["w4", "w5"]])
        # An expired decision is not a cohort.
        store.atomic(host.state_dir() / "admission.json", dict(version=1, expires_at=NOW - 1, workers=["w4", "w5"]))
        self.assertEqual(self.run_passes([rows, rows])[0], ["w1", "w2"])

    def test_full_allowance_keeps_the_configured_order(self):
        store.update_host(workers_enabled=True, max_workers=6, ci_enabled=False)
        statuses = [status("w5", "waiting-capacity", launch_held_since=NOW)]
        self.assertEqual(self.run_passes([statuses, statuses]), [IDS, IDS])


class ScalerAdmission(unittest.TestCase):
    """After a memory pause empties the cohort, the ramp's places go to invested work first."""

    def test_pause_then_ramp(self):
        statuses = [
            status("w1", "idle"),
            status("w2", "idle"),
            status("w5", "waiting-capacity", launch_held_since=NOW - 30),
            status("w6", "running", phase="fix"),
        ]
        scaler = host.Scaler()
        args = dict(enabled=True, ci_busy=False, available=40 * GIB, reserve=20 * GIB, idle=0, maximum=6)
        self.assertEqual(scaler.step(now=NOW, **dict(args, available=0))[0], 0)
        cohort = order(statuses)[:0]
        target = scaler.step(now=NOW + 30, **args)[0]
        cohort = order(statuses, cohort)[:target]
        self.assertEqual(cohort, ["w5"])
        # Within the interval the cohort holds; the next increase adds the round under way.
        self.assertEqual(order(statuses, cohort)[:scaler.step(now=NOW + 35, **args)[0]], ["w5"])
        self.assertEqual(order(statuses, cohort)[:scaler.step(now=NOW + 60, **args)[0]], ["w5", "w6"])


if __name__ == "__main__":
    unittest.main()
