import subprocess
import tempfile
import unittest
from itertools import count
from pathlib import Path
from unittest.mock import patch

import fleet_test_home  # noqa: F401  # isolates HOME, XDG and systemctl; keep before project imports

from tauceti_fleet import lean_pressure as gate

GIB = 1024**3


class Clock:
    """A wait clock that advances by each pause's length."""

    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class BoundedWait(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.required = self.root / "required"
        self.required.touch()
        self.clock = Clock()
        self.notices = []
        for target, name, value in (
            (gate, "HOST_PRESSURE", self.root / "pressure.json"),
            (gate, "HOST_REQUIRED", self.required),
            (gate, "ADMISSION_SOCKET", self.root / "admission.sock"),
            (gate, "_clock", self.clock),
            (gate, "pause", lambda seconds, reason: self.clock.sleep(seconds)),
            (gate, "notice", self.notices.append),
            (gate.random, "uniform", lambda low, high: 5),
        ):
            p = patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)

    def fresh(self, available):
        # Each read is a fresh frame: the host signal works, but RAM is short or not.
        def sample(**_):
            return (20, 112 * GIB, available, False, False, False)

        return patch.object(gate, "host_pressure", side_effect=sample)

    def test_missing_signal_starts_on_guest_ram_after_grace_with_warning(self):
        with patch.object(gate, "memory", return_value=(32 * GIB, 20 * GIB)):
            gate.wait_for_capacity("A.lean")
        self.assertGreaterEqual(self.clock.now - 1000, gate.SIGNAL_GRACE_SECONDS)
        self.assertLess(self.clock.now - 1000, gate.SIGNAL_GRACE_SECONDS + 10)
        self.assertIn("host pressure signal unavailable", self.notices[-1])
        self.assertTrue(self.notices[-1].startswith("::warning::A.lean"))

    def test_unreachable_broker_counts_as_an_outage(self):
        with (
            self.fresh(100 * GIB),
            patch.object(gate, "capacity_available", return_value=True),
            patch.object(gate, "memory", return_value=(32 * GIB, 20 * GIB)),
        ):
            gate.wait_for_capacity("A.lean")
        self.assertLess(self.clock.now - 1000, gate.SIGNAL_GRACE_SECONDS + 10)
        self.assertIn("admission broker unavailable", self.notices[-1])

    def test_exhausted_guest_keeps_waiting_through_an_outage(self):
        memory = [(32 * GIB, GIB)] * 2000
        with patch.object(gate, "memory", side_effect=[*memory, (32 * GIB, 20 * GIB)]):
            gate.wait_for_capacity("A.lean")
        self.assertGreater(self.clock.now - 1000, gate.MAX_WAIT_SECONDS)

    def test_fresh_host_pressure_waits_up_to_the_bound_and_reports_periodically(self):
        with (
            self.fresh(GIB),
            patch.object(gate, "capacity_available", return_value=False),
            patch.object(gate, "memory", return_value=(32 * GIB, 20 * GIB)),
        ):
            gate.wait_for_capacity("A.lean")
        held = self.clock.now - 1000
        self.assertGreaterEqual(held, gate.MAX_WAIT_SECONDS)
        self.assertLess(held, gate.MAX_WAIT_SECONDS + 10)
        progress = [n for n in self.notices if "held" in n and "waiting" in n]
        self.assertEqual(len(progress), gate.MAX_WAIT_SECONDS // gate.NOTICE_SECONDS - 1)
        self.assertIn("starting after", self.notices[-1])

    def test_pressure_that_clears_starts_promptly_and_silently(self):
        answers = count()
        with (
            self.fresh(100 * GIB),
            patch.object(gate, "capacity_available", side_effect=lambda: next(answers) >= 3),
            patch.object(gate, "admission_granted", return_value=True),
        ):
            gate.wait_for_capacity("A.lean")
        self.assertLess(self.clock.now - 1000, 30)
        self.assertEqual(self.notices, [])


class Notice(unittest.TestCase):
    def test_notice_reaches_lake_stderr_but_not_the_compiler_output(self):
        # A stand-in `lake` whose stderr is the build log; it captures its child's stderr, as Lake does.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            lake = root / "lake"
            lake.write_text('#!/bin/sh\nout=$("$@" 2>&1)\nstatus=$?\nprintf "%s" "$out"\nexit $status\n')
            lake.chmod(0o755)
            code = "import sys; sys.path.insert(0, sys.argv[1]); from tauceti_fleet import lean_pressure as p; p.notice('held 300 s')"
            log = root / "lake.log"
            with log.open("w") as stderr:
                result = subprocess.run(
                    [str(lake), "python3", "-c", code, str(Path(gate.__file__).parents[1])],
                    stderr=stderr,
                    stdout=subprocess.PIPE,
                    text=True,
                    timeout=30,
                )
            self.assertEqual((result.returncode, result.stdout), (0, ""))
            self.assertEqual(log.read_text(), "tauceti-lean: held 300 s\n")

    def test_notice_outside_lake_is_silent(self):
        code = (
            "import sys; sys.path.insert(0, sys.argv[1]); from tauceti_fleet import lean_pressure as p; p.notice('x')"
        )
        result = subprocess.run(
            ["python3", "-c", code, str(Path(gate.__file__).parents[1])],
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
        self.assertEqual(result.stderr, "")


if __name__ == "__main__":
    unittest.main()
