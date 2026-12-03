import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import fleet_test_home  # noqa: F401  # isolates HOME, XDG and systemctl; keep before project imports

from tauceti_fleet import lean_pressure as gate


class LeanCPU(unittest.TestCase):
    def test_cold_history_samples_once_and_recent_history_never_sleeps(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict(os.environ, XDG_CACHE_HOME=directory),
            patch.object(gate.time, "monotonic", side_effect=[100, 101]),
            patch.object(gate, "cpu_sample", side_effect=[(100, 20), (200, 120), (300, 220), (400, 320)]),
            patch.object(gate, "memory", return_value=(100 * 1024**3, 90 * 1024**3)),
            patch.object(gate.random, "uniform", return_value=0.3),
            patch.object(gate.time, "sleep") as sleep,
        ):
            gate.wait_for_capacity()  # No history: one short probe, as before.
            sleep.assert_called_once_with(0.3)
            gate.wait_for_capacity()  # History from the last start: no sleep.
            sleep.assert_called_once_with(0.3)

    def test_cpu_history_measures_across_invocations_and_reuses_recent_samples(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict(os.environ, XDG_CACHE_HOME=directory),
            patch.object(gate.time, "monotonic", side_effect=[100, 100.1, 100.5, 100.6, 101, 120]),
            patch.object(
                gate, "cpu_sample", side_effect=[(100, 20), (150, 22), (200, 25), (210, 30), (300, 100), (400, 200)]
            ),
            patch.object(gate.time, "sleep", side_effect=AssertionError("CPU sampling slept")),
        ):
            self.assertIsNone(gate.cpu_usage())  # Cold start seeds counters, but measures nothing.
            self.assertIsNone(gate.cpu_usage())  # A bare baseline is never reused as idle.
            self.assertEqual(gate.cpu_usage(), 95)
            self.assertEqual(gate.cpu_usage(), 95)  # No noisy near-zero interval.
            self.assertEqual(gate.cpu_usage(), 25)
            self.assertIsNone(gate.cpu_usage())  # Stale baseline starts afresh.

    def test_busy_cached_cpu_waits_then_resumes_after_pressure_clears(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict(os.environ, XDG_CACHE_HOME=directory),
            patch.object(gate.time, "monotonic", side_effect=[100, 100.5, 103]),
            patch.object(gate, "cpu_sample", side_effect=[(100, 20), (200, 25), (700, 525)]),
            patch.object(gate, "memory", return_value=(100 * 1024**3, 90 * 1024**3)),
            patch.object(gate.random, "uniform", return_value=2.5),
            patch.object(gate.time, "sleep") as sleep,
        ):
            gate.cpu_usage()
            gate.wait_for_capacity()
            sleep.assert_called_once_with(2.5)

    def test_bad_cpu_history_does_not_delay_or_fail_compilation(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict(os.environ, XDG_CACHE_HOME=directory),
            patch.object(gate, "cpu_sample", return_value=(100, 20)),
        ):
            cache = Path(directory) / "lean-throttle/cpu.json"
            cache.parent.mkdir()
            for text in ("", "{", "null", "[]", '{"at": "bad"}', '{"at": 0, "sample": null, "percent": 95}'):
                cache.write_text(text)
                self.assertIsNone(gate.cpu_usage())

    def test_unwritable_cpu_history_falls_back_to_sampling(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict(os.environ, XDG_CACHE_HOME=str(Path(directory) / "file")),
            patch.object(gate, "cpu_sample", side_effect=[(100, 20), (200, 120)]),
            patch.object(gate, "memory", return_value=(100 * 1024**3, 90 * 1024**3)),
            patch.object(gate.random, "uniform", return_value=0.3),
            patch.object(gate.time, "sleep") as sleep,
        ):
            (Path(directory) / "file").write_text("not a directory")  # Any OSError, like a read-only home.
            gate.wait_for_capacity()
            sleep.assert_called_once_with(0.3)
