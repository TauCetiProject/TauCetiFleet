import math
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


def status(worker, state, **fields):
    return dict(id=worker, state=state, alive=True, **fields)


class AdmissionOrder(unittest.TestCase):
    """A reduced allowance goes to rounds under way, then to held launches, then to the rest."""

    def test_no_status_keeps_the_configured_order(self):
        self.assertEqual(host.admission_order(IDS, None), IDS)
        self.assertEqual(host.admission_order(IDS, []), IDS)

    def test_rounds_under_way_then_held_launches_oldest_first(self):
        statuses = [
            status("w1", "idle"),
            status("w2", "waiting-capacity", next_action_at=5.0),  # between rounds
            status("w3", "waiting-capacity", launch_held_since=200.0),
            status("w4", "verifying", phase="fix"),
            status("w5", "waiting-capacity", launch_held_since=100.0),
            status("w6", "running", phase="review"),
        ]
        self.assertEqual(host.admission_order(IDS, statuses), ["w4", "w6", "w5", "w3", "w1", "w2"])

    def test_stale_or_malformed_marks_rank_as_idle(self):
        statuses = [
            # A held mark only counts while the worker still waits for capacity.
            status("w2", "surveying", launch_held_since=100.0),
            dict(status("w3", "waiting-capacity", launch_held_since=100.0), alive=False),
            status("w4", "waiting-capacity", launch_held_since=math.nan),
            status("w5", "waiting-capacity", launch_held_since=True),
            status("w6", "running", phase="fix"),
            status("retired", "running"),  # no longer configured: never admitted
        ]
        self.assertEqual(host.admission_order(IDS, statuses), ["w6", "w1", "w2", "w3", "w4", "w5"])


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

    def run_passes(self, count, statuses):
        clock = [1_000_000.0]
        admissions, handlers = [], {}

        def publish(path, value):
            name = Path(path).name
            if name == "admission.json" and value["reason"] != "controller stopped":
                admissions.append(value["workers"])
            elif name == "status.json":
                clock[0] += 5
                if len(admissions) == count:
                    handlers[signal.SIGTERM]()

        with (
            patch.multiple(
                host,
                install_pressure_service=Mock(),
                resources=Mock(return_value=dict(memory_total=64 * GIB, memory_available=60 * GIB)),
                cpu_sample=Mock(return_value=(10, 9)),
                collect_ci_results=Mock(),
                worker_config=Mock(return_value=list(IDS)),
                start_workers=Mock(),
                worker_statuses=Mock(return_value=statuses),
                worker_memory=Mock(return_value=None),
                worker_headroom=Mock(return_value=4 * GIB),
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
        return admissions

    def test_reduced_allowance_goes_to_held_launches_before_idle_workers(self):
        store.update_host(workers_enabled=True, max_workers=2, ci_enabled=False)
        statuses = [
            status("w1", "idle"),
            status("w2", "idle"),
            status("w5", "waiting-capacity", launch_held_since=100.0),
            status("w6", "running", phase="fix"),
        ]
        admissions = self.run_passes(2, statuses)
        # The first pass has no status yet; the next gives the two slots to invested work.
        self.assertEqual(admissions, [["w1", "w2"], ["w6", "w5"]])

    def test_full_allowance_keeps_the_configured_order(self):
        store.update_host(workers_enabled=True, max_workers=6, ci_enabled=False)
        statuses = [status("w5", "waiting-capacity", launch_held_since=100.0)]
        self.assertEqual(self.run_passes(2, statuses), [IDS, IDS])


if __name__ == "__main__":
    unittest.main()
