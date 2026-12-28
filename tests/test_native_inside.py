"""Disk watchdog checks remain live while bounded background scans run."""
import json
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import fleet_test_home  # noqa: F401  # isolates HOME, XDG and systemctl; keep before project imports

from tauceti_fleet import hostos

from tauceti_fleet import native_inside as inside
from tauceti_fleet import native_runner as native

hostos.MACOS = False

GIB = 1024**3


class DiskMonitor(unittest.TestCase):
    def test_slow_scan_does_not_block_or_overlap_and_is_killed_at_deadline(self):
        child = Mock(pid=42)
        child.poll.return_value = None
        child.communicate.return_value = ('', '')
        monitor = inside.DiskUsage()
        with patch.object(inside.subprocess, 'Popen', return_value=child) as spawn, patch.object(inside.time, 'monotonic', return_value=0) as clock:
            monitor.poll()
            clock.return_value = 2
            monitor.poll()
            spawn.assert_called_once()
            child.communicate.assert_not_called()
            clock.return_value = inside.DISK_SCAN_TIMEOUT
            monitor.poll()
            child.kill.assert_called_once()
            self.assertIsNone(monitor.snapshot()['disk_allocated'])
            self.assertIn('timed out', monitor.error)
            clock.return_value = inside.DISK_SCAN_INTERVAL - 1
            monitor.poll()
            spawn.assert_called_once()
            clock.return_value = inside.DISK_SCAN_INTERVAL
            monitor.poll()
            self.assertEqual(spawn.call_count, 2)
            monitor.close()

    def test_scan_failure_is_unknown_and_retries_are_bounded(self):
        child = Mock(pid=42)
        child.poll.return_value = 1
        child.communicate.return_value = ('', 'permission denied')
        monitor = inside.DiskUsage()
        with patch.object(inside.subprocess, 'Popen', return_value=child), patch.object(inside.time, 'monotonic', return_value=0) as clock:
            for at in (0, 2, inside.DISK_SCAN_INTERVAL, inside.DISK_SCAN_INTERVAL + 2,
                       inside.DISK_SCAN_INTERVAL * 2, inside.DISK_SCAN_INTERVAL * 2 + 2):
                clock.return_value = at
                monitor.poll()
            self.assertEqual(monitor.failures, inside.DISK_SCAN_FAILURES)
            self.assertIsNone(monitor.allocated)
            self.assertIsNotNone(monitor.error)

    def test_total_is_kept_when_files_vanish_during_the_scan(self):
        # GNU du exits 1 when files disappear mid-scan but still prints its total.
        for code, output, allocated, failures in ((1, '12345\t/\n', 12345, 0), (1, '', None, 1), (2, '12345\t/\n', None, 1)):
            with self.subTest(code=code, output=output):
                child = Mock(pid=42)
                child.poll.return_value = code
                child.communicate.return_value = (output, None)
                monitor = inside.DiskUsage()
                with patch.object(inside.subprocess, 'Popen', return_value=child), patch.object(inside.time, 'monotonic', return_value=0) as clock:
                    monitor.poll()
                    clock.return_value = 2
                    monitor.poll()
                self.assertEqual(monitor.allocated, allocated)
                self.assertEqual(monitor.failures, failures)

    def test_partial_scans_are_counted_in_total_and_in_a_row(self):
        monitor = inside.DiskUsage()
        clock = [0]
        seen = []
        # A failed scan (exit 2) measures nothing, so it neither extends nor ends the streak.
        for code in (1, 1, 2, 1, 0, 1):
            child = Mock(pid=42)
            child.poll.return_value = code
            child.communicate.return_value = ('12345\t/\n', None)
            with patch.object(inside.subprocess, 'Popen', return_value=child), patch.object(inside.time, 'monotonic', side_effect=lambda: clock[0]):
                monitor.poll()
                clock[0] += 2
                monitor.poll()
                clock[0] += inside.DISK_SCAN_INTERVAL
            value = monitor.snapshot()
            seen.append((value['disk_scan_partial_total'], value['disk_scan_partial_streak']))
        self.assertEqual(seen, [(1, 1), (2, 2), (2, 2), (3, 3), (3, 0), (4, 1)])
        self.assertEqual(monitor.snapshot()['disk_scan_failures'], 0)

    def test_success_reports_one_whole_instance_allocation_then_waits(self):
        child = Mock(pid=42)
        child.poll.return_value = 0
        child.communicate.return_value = ('12345\t/\n', '')
        monitor = inside.DiskUsage()
        with patch.object(inside.subprocess, 'Popen', return_value=child) as spawn, patch.object(inside.time, 'monotonic', return_value=0) as clock:
            monitor.poll()
            clock.return_value = 2
            monitor.poll()
            self.assertEqual(monitor.allocated, 12345)
            self.assertEqual(monitor.failures, 0)
            spawn.assert_called_once()
            command = spawn.call_args.args[0]
            self.assertEqual(command.count('/'), 1)
            self.assertNotIn(str(inside.WORK), command)

    def test_scan_can_finish_after_the_old_ten_second_deadline(self):
        child = Mock(pid=42)
        child.poll.side_effect = [None, 0]
        child.communicate.return_value = ('12345\t/\n', None)
        monitor = inside.DiskUsage()
        with patch.object(inside.subprocess, 'Popen', return_value=child) as spawn, patch.object(inside.time, 'monotonic', return_value=0) as clock:
            monitor.poll()
            clock.return_value = 30
            monitor.poll()
            self.assertTrue(monitor.snapshot()['disk_scan_running'])
            child.kill.assert_not_called()
            clock.return_value = 45
            monitor.poll()
            self.assertEqual(monitor.allocated, 12345)
            self.assertEqual(monitor.failures, 0)
            self.assertFalse(monitor.snapshot()['disk_scan_running'])
            self.assertEqual(monitor.snapshot()['disk_scan_seconds'], 45)
            self.assertEqual(monitor.snapshot()['disk_scan_timeout_seconds'], inside.DISK_SCAN_TIMEOUT)
            spawn.assert_called_once()

    def test_failed_scan_retains_last_good_value_without_refreshing_its_age(self):
        monitor = inside.DiskUsage()
        monitor.allocated, monitor.measured_at = 12345, 100
        with patch.object(inside.time, 'time', return_value=160):
            monitor.failed('disk usage scan timed out')
            value = monitor.snapshot()
        self.assertEqual(value['disk_allocated'], 12345)
        self.assertEqual(value['disk_measured_at'], 100)
        self.assertEqual(value['disk_measurement_age'], 60)
        self.assertEqual(value['disk_scan_failures'], 1)
        self.assertEqual(value['disk_scan_error'], 'disk usage scan timed out')

    def test_diagnostic_flood_cannot_block_the_scanner(self):
        spawn = subprocess.Popen
        children = []

        def scanner(_argv, **kwargs):
            self.assertIs(kwargs['stderr'], subprocess.DEVNULL)
            child = spawn([sys.executable, '-c',
                           'import os; os.write(2, b"x" * 1024**2); print("12345\\t/")'], **kwargs)
            children.append(child)
            return child

        monitor = inside.DiskUsage()
        try:
            with patch.object(inside.subprocess, 'Popen', side_effect=scanner):
                monitor.poll()
                children[0].wait(timeout=5)
                monitor.poll()
            self.assertEqual(monitor.allocated, 12345)
            self.assertEqual(monitor.failures, 0)
        finally:
            monitor.close()

    def test_low_space_stops_job_even_while_scan_is_running(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(inside, 'LINK', Path(directory)), patch.object(inside, 'WORK', Path(directory)):
            stop = threading.Event()
            monitor = inside.DiskUsage()
            monitor.child = Mock()
            monitor.child.poll.return_value = None
            monitor.started = 0
            disk = SimpleNamespace(f_bavail=7, f_frsize=GIB, f_favail=10)
            with patch.object(stop, 'wait', return_value=False), patch.object(inside.os, 'statvfs', return_value=disk), patch.object(inside.time, 'monotonic', return_value=2):
                # Exit the loop once its cheap check has marked the local failure.
                stop.wait.side_effect = [False, True]
                inside.measure_progress(stop, monitor)
            self.assertTrue(stop.is_set())
            failure = json.loads((Path(directory)/'native-resource-error.json').read_text())
            self.assertEqual(failure['reason'], 'host disk headroom')
            monitor.child.communicate.assert_not_called()

    def test_budget_and_unavailable_monitor_stop_the_instance(self):
        for allocated, failures, reason in (((inside.DISK_BUDGET_GIB + 1)*GIB, 0, 'native disk budget'), (None, 3, 'disk usage monitor unavailable')):
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as directory, patch.object(inside, 'LINK', Path(directory)), patch.object(inside, 'WORK', Path(directory)):
                stop = threading.Event()
                monitor = inside.DiskUsage()
                monitor.allocated, monitor.failures = allocated, failures
                disk = SimpleNamespace(f_bavail=100, f_frsize=GIB, f_favail=100)
                with patch.object(stop, 'wait', side_effect=[False, True]), patch.object(monitor, 'poll'), patch.object(inside.os, 'statvfs', return_value=disk):
                    inside.measure_progress(stop, monitor)
                self.assertTrue(stop.is_set())
                self.assertEqual(json.loads((Path(directory)/'native-resource-error.json').read_text())['reason'], reason)

    def test_the_host_chosen_budget_applies_and_guest_values_cannot_raise_it(self):
        self.assertEqual(inside.disk_budget_gib({}), inside.DISK_BUDGET_GIB)
        self.assertEqual(inside.disk_budget_gib(dict(TAUCETI_NATIVE_DISK_BUDGET_GIB="192")), 192)
        for value in ("1000", "192.0", " 192", "-1", ""):
            self.assertEqual(inside.disk_budget_gib(dict(TAUCETI_NATIVE_DISK_BUDGET_GIB=value)), inside.DISK_BUDGET_GIB)
        for budget, stopped in ((inside.DISK_BUDGET_GIB, True), (inside.PRIORITY_DISK_BUDGET_GIB, False)):
            with self.subTest(budget=budget), tempfile.TemporaryDirectory() as directory, patch.object(inside, 'LINK', Path(directory)), patch.object(inside, 'WORK', Path(directory)):
                stop = threading.Event()
                monitor = inside.DiskUsage(budget)
                # Between the two budgets: a cold Mathlib-bump build reached 127.8 GiB at 92% (26 Dec 2026).
                monitor.allocated = 140 * GIB
                disk = SimpleNamespace(f_bavail=100, f_frsize=GIB, f_favail=100)
                with patch.object(stop, 'wait', side_effect=[False, True]), patch.object(monitor, 'poll'), patch.object(inside.os, 'statvfs', return_value=disk):
                    inside.measure_progress(stop, monitor)
                self.assertEqual(stop.is_set(), stopped)
                self.assertEqual(json.loads((Path(directory)/'native-progress.json').read_text())['disk_budget_bytes'], budget * GIB)

    def test_a_slow_scan_under_heavy_load_is_not_a_failure(self):
        # A 120 GiB root took up to 118 s at load 220 to 450, and runs past 120 s timed out.
        child = Mock(pid=42)
        child.poll.side_effect = [None, 0]
        child.communicate.return_value = ('12345\t/\n', None)
        monitor = inside.DiskUsage()
        with patch.object(inside.subprocess, 'Popen', return_value=child), patch.object(inside.time, 'monotonic', return_value=0) as clock:
            monitor.poll()
            clock.return_value = 150
            monitor.poll()
            child.kill.assert_not_called()
            clock.return_value = 170
            monitor.poll()
        self.assertEqual((monitor.allocated, monitor.failures), (12345, 0))
        self.assertEqual(inside.DISK_SCAN_TIMEOUT, 180)
        # The schedule leaves room after a scan killed at the deadline (nominally two minutes).
        self.assertGreaterEqual(inside.DISK_SCAN_INTERVAL - inside.DISK_SCAN_TIMEOUT, 120)

    def test_native_observation_discounts_only_clean_file_cache(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(native, 'CGROUP_ROOT', Path(directory)):
            group = Path(directory)/'native'
            group.mkdir()
            (group/'memory.current').write_text(str(23*GIB))
            (group/'memory.stat').write_text(f'file {20*GIB}\nshmem {2*GIB}\nfile_dirty {GIB}\nfile_writeback {GIB}\n')
            result = Mock(stdout='ControlGroup=/native\nActiveState=active\nSubState=running\n')
            with patch.object(native, 'run', return_value=result):
                value, inactive = native.usage(dict(unit='native.service'))
            self.assertFalse(inactive)
            self.assertEqual(value['memory_bytes'], 23*GIB)
            self.assertEqual(value['memory_clean_file_bytes'], 16*GIB)
            self.assertEqual(value['memory_working_bytes'], 7*GIB)
