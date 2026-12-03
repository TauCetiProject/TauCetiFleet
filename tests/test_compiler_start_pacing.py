"""The host paces CI compiler starts by a typical file's RAM, keeping room for one worst file."""

import json
import math
import os
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import fleet_test_home  # noqa: F401  # isolates HOME, XDG and systemctl; keep before project imports

from tauceti_fleet import ci_priority, lean_guest, lean_host, lean_pressure, store

GIB = 1024**3
TOTAL = 112 * GIB
WORST = lean_pressure.WORST_FILE_RSS_BYTES
TYPICAL = lean_host.TYPICAL_FILE_RSS_BYTES
ONE_FILE = ci_priority.headroom(TOTAL, staging=True)
TWO_FILE = ci_priority.headroom(TOTAL)


def earlier(available, headroom):
    """The pacing before: every start in the window counted as the worst file."""
    return max(0, math.ceil((available - headroom) / WORST))


class WindowStarts(unittest.TestCase):
    def grid(self):
        for tenth in range(0, 1200):
            for headroom in (ONE_FILE, TWO_FILE):
                yield tenth * GIB // 10, headroom

    def test_nothing_starts_at_or_below_the_margin(self):
        for headroom in (ONE_FILE, TWO_FILE):
            self.assertEqual(lean_host.window_starts(headroom, headroom, ONE_FILE), 0)
            self.assertEqual(lean_host.window_starts(headroom - GIB, headroom, ONE_FILE), 0)
            self.assertEqual(lean_host.window_starts(0, headroom, ONE_FILE), 0)

    def test_never_fewer_starts_than_before(self):
        for available, headroom in self.grid():
            self.assertGreaterEqual(lean_host.window_starts(available, headroom, ONE_FILE),
                                    earlier(available, headroom))

    def test_extra_starts_leave_room_for_a_worst_file_above_the_staging_margin(self):
        extra = 0
        for available, headroom in self.grid():
            n = lean_host.window_starts(available, headroom, ONE_FILE)
            if n > earlier(available, headroom):
                extra += 1
                # Typical starts fit above the guest's own margin ...
                self.assertLess((n - 1) * TYPICAL, available - headroom)
                # ... and one worst file among them still leaves the one-file margin free.
                self.assertLessEqual(WORST + (n - 1) * TYPICAL, available - ONE_FILE)
        self.assertGreater(extra, 0)

    def test_two_worst_files_among_the_extra_starts_fit_in_free_ram(self):
        for available, headroom in self.grid():
            n = lean_host.window_starts(available, headroom, ONE_FILE)
            if n > earlier(available, headroom):
                self.assertLessEqual(2 * WORST + (n - 2) * TYPICAL, available)

    def test_ordinary_ci_leaves_the_last_start_to_staging_and_relief(self):
        for tenth in range(0, 1200):
            available = tenth * GIB // 10
            low = lean_host.window_starts(available, ONE_FILE, ONE_FILE)
            if low > 1:
                self.assertLess(lean_host.window_starts(available, TWO_FILE, ONE_FILE), low)

    def test_tauchonki_nightly_window_admits_twice_as_many(self):
        # 2 Dec 2026 14:08Z: 28-30 GiB available, nightly relieved to the one-file margin.
        self.assertEqual(earlier(28 * GIB, ONE_FILE), 3)
        self.assertEqual(lean_host.window_starts(28 * GIB, ONE_FILE, ONE_FILE), 5)
        self.assertEqual(earlier(30 * GIB, ONE_FILE), 3)
        self.assertEqual(lean_host.window_starts(30 * GIB, ONE_FILE, ONE_FILE), 6)
        # The same RAM at the two-file margin: two starts before, and one fewer than staging.
        self.assertEqual(earlier(30 * GIB, TWO_FILE), 2)
        self.assertEqual(lean_host.window_starts(30 * GIB, TWO_FILE, ONE_FILE), 5)

    def test_near_the_margin_starts_are_no_faster(self):
        # Under one worst file above the guest's own margin, or too little room above the
        # staging margin for a worst file and a typical one, a window holds what it did before.
        near = 0
        for available, headroom in self.grid():
            if available - headroom < WORST or available - ONE_FILE < WORST + TYPICAL:
                near += 1
                self.assertEqual(lean_host.window_starts(available, headroom, ONE_FILE),
                                 earlier(available, headroom))
        self.assertGreater(near, 0)
        # tauchonki stalled with 12-17 GiB free on 2 Dec 2026 (01:22-01:28 AEDT); at the
        # two-file margin, starts stay one per window up to a worst file above it.
        for gib in (17, 20, 22, 25, 27):
            self.assertLessEqual(lean_host.window_starts(gib * GIB, TWO_FILE, ONE_FILE), 1)


class PublisherPacing(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        environment = patch.dict(os.environ, TAUCETI_FLEET_STATE=str(self.root))
        environment.start()
        self.addCleanup(environment.stop)
        self.clock = 1000.0
        self.cpu = [0, 0]
        self.available = 30 * GIB
        directory = self.root / "vms" / "nightly"
        directory.mkdir(parents=True)
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(listener.close)
        listener.bind(str(directory / "pressure.sock"))
        listener.listen()
        listener.settimeout(1)
        store.atomic(self.root / "status.json", dict(ci_vms=[dict(directory=str(directory), ci_kinds=["nightly"])]))
        with patch.object(lean_pressure, "cpu_sample", side_effect=self.cpu_sample):
            self.publisher = lean_host.Publisher(collect=False)
        self.addCleanup(self.publisher.close)
        self.step(0)
        self.client, _ = listener.accept()
        self.addCleanup(self.client.close)
        self.client.settimeout(1)
        self.client.recv(65536)
        self.request = 0

    def cpu_sample(self):
        self.cpu[0] += 100
        self.cpu[1] += 90
        return tuple(self.cpu)

    def step(self, advance):
        self.clock += advance
        with patch.object(lean_pressure, "cpu_sample", side_effect=self.cpu_sample), \
                patch.object(lean_host, "worker_cpu", return_value=0), \
                patch.object(lean_host.time, "time", return_value=self.clock), \
                patch.object(lean_host.time, "monotonic", return_value=self.clock), \
                patch.object(lean_pressure, "memory", return_value=(TOTAL, self.available)):
            self.publisher.step()

    def ask(self, waiting, advance):
        self.request += 1
        self.client.sendall(f"{self.request}:{waiting}\n".encode())
        self.step(advance)
        return json.loads(self.client.recv(65536).decode().splitlines()[-1])

    def test_a_window_holds_typical_starts_then_reopens(self):
        frame = self.ask(42, 1)
        self.assertEqual(frame["memory_margin"], "two_file")
        self.assertEqual(frame["starts"], lean_host.window_starts(30 * GIB, TWO_FILE, ONE_FILE))
        self.assertEqual(frame["starts"], 5)
        report = store.read(self.root / "lean-host-pressure.json")["start_pacing"]
        self.assertEqual(report["window_starts"], 5)
        self.assertEqual(report["typical_file_gib"], 2)
        # The window is full until its starts age out.
        self.assertEqual(self.ask(42, lean_host.RAMP_SECONDS / 2)["permit"], 0)
        self.assertEqual(self.ask(42, lean_host.RAMP_SECONDS)["starts"], 5)

    def test_a_partly_used_window_grants_the_rest(self):
        self.assertEqual(self.ask(4, 1)["starts"], 4)
        self.assertEqual(self.ask(42, 0.05)["starts"], 1)
        self.assertEqual(self.ask(42, 0.05)["permit"], 0)

    def test_tight_ram_falls_back_to_one_start_per_worst_file(self):
        self.available = int(TWO_FILE + 1.5 * GIB)
        self.assertEqual(self.ask(42, 1)["starts"], 1)


class GuestBatch(unittest.TestCase):
    def meminfo(self, gib):
        path = Path(tempfile.mkdtemp()) / "meminfo"
        self.addCleanup(path.unlink)
        path.write_text(f"MemTotal: {64 * GIB // 1024} kB\nMemAvailable: {int(gib * GIB) // 1024} kB\n")
        return path

    def test_a_batch_fits_one_worst_file_and_typical_files_in_guest_ram(self):
        self.assertEqual(lean_guest.batch_limit(self.meminfo(10)), 1)
        self.assertEqual(lean_guest.batch_limit(self.meminfo(4)), 1)
        self.assertEqual(lean_guest.batch_limit(self.meminfo(16)), 4)
        for gib in range(9, 64):
            n = lean_guest.batch_limit(self.meminfo(gib))
            self.assertLessEqual(lean_guest.WORST_FILE_RSS_BYTES + (n - 1) * TYPICAL, max(gib * GIB, WORST))
        self.assertEqual(lean_guest.WORST_FILE_RSS_BYTES, WORST)
        self.assertEqual(lean_guest.TYPICAL_FILE_RSS_BYTES, TYPICAL)

    def test_unreadable_meminfo_releases_one(self):
        self.assertEqual(lean_guest.batch_limit(Path("/nonexistent/meminfo")), 1)

    def test_a_large_host_grant_releases_only_what_the_guest_can_hold(self):
        broker = lean_guest.Broker()
        peers = []
        for _ in range(16):
            a, b = socket.socketpair()
            self.addCleanup(a.close)
            self.addCleanup(b.close)
            b.settimeout(0.1)
            broker.clients.append(a)
            peers.append(b)
        with patch.object(lean_guest, "batch_limit", return_value=3):
            broker.grant(dict(version=1, at=__import__("time").time(), permit=broker.request, starts=16))
        released = 0
        for peer in peers:
            try:
                released += peer.recv(1) == b"1"
            except TimeoutError:
                pass
        self.assertEqual(released, 3)
        self.assertEqual(len(broker.clients), 13)


if __name__ == "__main__":
    unittest.main()
