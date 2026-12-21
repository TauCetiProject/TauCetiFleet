import os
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
            (gate, "notice", lambda message, warning=False: self.notices.append((warning, message))),
            (gate.random, "uniform", lambda low, high: 5),
        ):
            p = patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        p = patch.dict(os.environ, XDG_CACHE_HOME=str(self.root / "cache"))
        p.start()
        self.addCleanup(p.stop)

    def held(self):
        return self.clock.now - 1000

    def fresh(self, available):
        # Each read is a fresh frame: the host signal works, with this much host RAM free.
        def sample(**_):
            return (20, 112 * GIB, available, False, False, False)

        return patch.object(gate, "host_pressure", side_effect=sample)

    def test_missing_signal_starts_on_local_ram_after_grace_with_warning(self):
        with patch.object(gate, "memory", return_value=(32 * GIB, 20 * GIB)):
            gate.wait_for_capacity("A.lean")
        self.assertGreaterEqual(self.held(), gate.SIGNAL_GRACE_SECONDS)
        self.assertLess(self.held(), gate.SIGNAL_GRACE_SECONDS + 10)
        warning, message = self.notices[-1]
        self.assertTrue(warning)
        self.assertTrue(message.startswith("A.lean: host pressure signal unavailable"), message)

    def test_unreachable_broker_counts_as_an_outage_even_while_pressure_skips_probes(self):
        ready = count()
        with (
            self.fresh(100 * GIB),
            patch.object(gate, "capacity_available", side_effect=lambda: next(ready) % 2 == 0),
            patch.object(gate, "memory", return_value=(32 * GIB, 20 * GIB)),
        ):
            gate.wait_for_capacity("A.lean")
        self.assertLess(self.held(), gate.SIGNAL_GRACE_SECONDS + 10)
        self.assertIn("admission broker unavailable", self.notices[-1][1])

    def test_exhausted_guest_keeps_waiting_through_an_outage(self):
        memory = [(32 * GIB, GIB)] * 2000
        with patch.object(gate, "memory", side_effect=[*memory, (32 * GIB, 20 * GIB)]):
            gate.wait_for_capacity("A.lean")
        self.assertGreater(self.held(), gate.MAX_WAIT_SECONDS)

    def test_fresh_host_pressure_waits_up_to_the_bound_and_reports_periodically(self):
        # 15 GiB free on the host: short of ordinary CI's two-file margin, enough for one file.
        with (
            self.fresh(15 * GIB),
            patch.object(gate, "capacity_available", return_value=False),
            patch.object(gate, "memory", return_value=(32 * GIB, 20 * GIB)),
        ):
            gate.wait_for_capacity("A.lean")
        self.assertGreaterEqual(self.held(), gate.MAX_WAIT_SECONDS)
        self.assertLess(self.held(), gate.MAX_WAIT_SECONDS + 10)
        progress = [m for w, m in self.notices if not w]
        self.assertEqual(len(progress), gate.MAX_WAIT_SECONDS // gate.NOTICE_SECONDS - 1)
        self.assertEqual(self.notices[-1][0], True)
        self.assertIn("starting after", self.notices[-1][1])

    def test_exhausted_host_holds_compilers_past_the_bound(self):
        frames = count()

        def sample(**_):
            return (20, 112 * GIB, GIB if next(frames) < 2000 else 15 * GIB, False, False, False)

        with (
            patch.object(gate, "host_pressure", side_effect=sample),
            patch.object(gate, "capacity_available", return_value=False),
            patch.object(gate, "memory", return_value=(32 * GIB, 20 * GIB)),
        ):
            gate.wait_for_capacity("A.lean")
        self.assertGreater(self.held(), gate.MAX_WAIT_SECONDS + 100)

    def test_waiters_past_the_bound_start_one_per_spacing(self):
        with (
            self.fresh(15 * GIB),
            patch.object(gate, "capacity_available", return_value=False),
            patch.object(gate, "memory", return_value=(32 * GIB, 20 * GIB)),
        ):
            self.assertTrue(gate.may_start_unchecked(None))
            self.assertFalse(gate.may_start_unchecked(None))
            self.clock.sleep(gate.FALLBACK_SPACING_SECONDS)
            self.assertTrue(gate.may_start_unchecked(None))

    def test_pressure_that_clears_starts_promptly_and_silently(self):
        answers = count()
        with (
            self.fresh(100 * GIB),
            patch.object(gate, "capacity_available", side_effect=lambda: next(answers) >= 3),
            patch.object(gate, "admission_granted", return_value=True),
        ):
            gate.wait_for_capacity("A.lean")
        self.assertLess(self.held(), 30)
        self.assertEqual(self.notices, [])


class Notice(unittest.TestCase):
    def test_notice_reaches_lake_stderr_but_not_the_compiler_output(self):
        # A stand-in `lake` whose stderr is the build log; it captures its child's stderr, as Lake does.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            lake = root / "lake"
            lake.write_text('#!/bin/sh\nout=$("$@" 2>&1)\nstatus=$?\nprintf "%s" "$out"\nexit $status\n')
            lake.chmod(0o755)
            code = "import sys; sys.path.insert(0, sys.argv[1]); from tauceti_fleet import lean_pressure as p; p.notice('held 300 s\\n100%', warning=True)"
            result = subprocess.run(
                [str(lake), "python3", "-c", code, str(Path(gate.__file__).parents[1])],
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual((result.returncode, result.stdout), (0, ""))
            self.assertEqual(result.stderr, "::warning::tauceti-lean: held 300 s 100%25\n")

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
