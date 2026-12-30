"""A starved ordinary CI build uses staging's one-file RAM margin on hosts which run workers."""

import json
import os
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import fleet_test_home  # noqa: F401  # isolates HOME, XDG and systemctl; keep before project imports

from tauceti_fleet import ci_priority, host, hostos, lean_host, lean_pressure, lean_statistics, store

hostos.MACOS = False

GIB = 1024**3
TOTAL = 112 * GIB
# Between the one-file (about 10.1 GiB) and two-file (about 19 GiB) margins of a 112 GiB ceiling.
BETWEEN = 15


class ControllerRelief(unittest.TestCase):
    def test_hosts_with_workers_allow_relief_whatever_worker_admission_does(self):
        # Under nightly load admission flaps and rounds stay in flight; neither holds relief off.
        self.assertTrue(host.ci_memory_relief(dict(workers_enabled=True)))

    def test_host_without_workers_keeps_the_normal_margin(self):
        self.assertFalse(host.ci_memory_relief(dict(workers_enabled=False)))


class PublisherRelief(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        environment = patch.dict(os.environ, TAUCETI_FLEET_STATE=str(self.root))
        environment.start()
        self.addCleanup(environment.stop)
        self.clock = 1000.0
        self.cpu = [0, 0]
        self.busy_cpu = False
        self.available = BETWEEN * GIB
        self.receipts = []
        self.listeners = {}
        self.clients = {}
        self.request = 0
        self.worker_wait = 0.0
        # (total, available) in the workers' slice; None measures it as the CI slice's.
        self.workers = None
        # Worker compilers the legacy process scan finds running.
        self.legacy_running = 0

    def guest(self, name, kinds):
        directory = self.root / "vms" / name
        directory.mkdir(parents=True)
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(listener.close)
        listener.bind(str(directory / "pressure.sock"))
        listener.listen()
        listener.settimeout(1)
        self.listeners[name] = listener
        self.receipts.append(dict(directory=str(directory), ci_kinds=kinds))

    def status(self, *, relief, age=2, **extra):
        self.last_status = dict(relief=relief, age=age, **extra)
        value = dict(ci_vms=self.receipts, observed_at=self.clock - age, **extra)
        if relief is not None:
            value["ci_starved_memory_relief"] = relief
        store.atomic(self.root / "status.json", value)

    def cpu_sample(self):
        self.cpu[0] += 100
        self.cpu[1] += 5 if self.busy_cpu else 90
        return tuple(self.cpu)

    def step(self):
        with patch.object(lean_pressure, "cpu_sample", side_effect=self.cpu_sample), \
                patch.object(lean_host, "worker_cpu", return_value=0), \
                patch.object(lean_host.time, "time", return_value=self.clock), \
                patch.object(lean_host.time, "monotonic", return_value=self.clock), \
                patch.object(lean_pressure, "memory", return_value=(TOTAL, self.available)), \
                patch.object(lean_host, "legacy_compilers",
                             side_effect=lambda known: dict(waiting=0, running=self.legacy_running, _pids=[])):
            self.publisher.step()
        # Past the quarter-second ramp allowance of the previous step's grants.
        self.clock += 1

    def start(self):
        with patch.object(lean_pressure, "cpu_sample", side_effect=self.cpu_sample):
            self.publisher = lean_host.Publisher(collect=False)
        self.addCleanup(self.publisher.close)
        # The real collector needs a user runtime directory; tests set the worker wait directly.
        self.publisher.worker_oldest_wait = lambda: self.worker_wait
        self.publisher.worker_memory = lambda: self.workers or (TOTAL, self.available)
        self.step()
        for name, listener in self.listeners.items():
            client, _ = listener.accept()
            self.addCleanup(client.close)
            client.settimeout(1)
            self.clients[name] = client
        self.frames()

    def frames(self):
        result = {}
        for name, client in self.clients.items():
            lines = client.recv(65536).decode().splitlines()
            result[name] = json.loads(lines[-1])
        return result

    def ask(self, waiting):
        """Each named guest sends a fresh request; the publisher answers in one step."""
        for name, client in self.clients.items():
            self.request += 1
            n = waiting.get(name, 0)
            client.sendall(f"{self.request if n else 0}:{n}\n".encode())
        self.step()
        return self.frames()

    def starve(self, waiting, seconds=lean_host.RELIEF_ENGAGE_SECONDS, every=30):
        """Keep the named guests' compilers waiting for ``seconds``, asking every ``every`` seconds."""
        target = self.clock + seconds
        frames = self.ask(waiting)
        while self.clock < target:
            self.clock = min(target, self.clock + every - 1)
            # The controller keeps its status fresh meanwhile.
            self.status(**self.last_status)
            frames = self.ask(waiting)
        return frames

    def report(self):
        return store.read(self.root / "lean-host-pressure.json")["ci_memory_relief"]

    def test_a_starved_nightly_gets_permits_down_to_the_staging_margin(self):
        self.guest("nightly", ["nightly"])
        self.status(relief=True)
        self.start()
        nightly = self.starve(dict(nightly=42))["nightly"]
        self.assertTrue(nightly["permit"])
        # (15 - 10.1) GiB of credits: no more than one worst-file margin is left free.
        self.assertEqual(nightly["starts"], 1)
        self.assertEqual(nightly["priority"], "normal")
        self.assertEqual(nightly["memory_margin"], "one_file")
        self.assertEqual(nightly["cpu_percent"], nightly["observed_cpu_percent"])
        self.assertEqual(self.report(), dict(active=True, guests=1, starved_guests=1, worker_oldest_wait=0.0,
                                             held_for_workers=False))

    def test_compilers_held_back_by_the_two_file_margin_count_through_statistics(self):
        # They wait outside the guest broker, so the guest sends no request; its
        # statistics still report them once a second.
        self.guest("nightly", ["nightly"])
        self.status(relief=True)
        self.start()
        sample = dict(lean_statistics.empty(), observed=42, waited=42, waiting_now=42)
        target = self.clock + lean_host.RELIEF_ENGAGE_SECONDS
        while True:
            self.status(relief=True)
            self.clients["nightly"].sendall(b"0:0\nS" + json.dumps(sample).encode() + b"\n")
            self.step()
            nightly = self.frames()["nightly"]
            if self.clock > target:
                break
            self.clock += 5
        self.assertEqual(nightly["memory_margin"], "one_file")
        self.assertEqual(self.report()["starved_guests"], 1)
        # Stale statistics stop counting: the backlog lapses after the gap.
        self.clock += lean_host.RELIEF_GAP_SECONDS + lean_host.TELEMETRY_SECONDS
        self.status(relief=True)
        self.assertEqual(self.ask({})["nightly"]["memory_margin"], "two_file")

    def test_old_publishers_never_see_the_new_flag(self):
        # Publishers before it read ci_memory_relief as "no worker round is running".
        self.assertNotIn("ci_memory_relief=", Path(host.__file__).read_text())
        self.assertFalse(lean_host.memory_relief(dict(ci_memory_relief=True, observed_at=self.clock), self.clock))

    def test_a_brief_backlog_keeps_the_normal_margin(self):
        self.guest("nightly", ["nightly"])
        self.status(relief=True)
        self.start()
        frames = self.starve(dict(nightly=42), seconds=lean_host.RELIEF_ENGAGE_SECONDS - 10)
        self.assertEqual(frames["nightly"]["permit"], 0)
        self.assertEqual(frames["nightly"]["memory_margin"], "two_file")
        self.assertEqual(self.report()["starved_guests"], 0)

    def test_a_short_gap_keeps_the_backlog_and_a_long_one_resets_it(self):
        self.guest("nightly", ["nightly"])
        self.status(relief=True)
        self.start()
        self.starve(dict(nightly=42))
        # Every waiter admitted for a moment: the next compilers still count as starved.
        self.ask({})
        self.clock += lean_host.RELIEF_GAP_SECONDS - 5
        self.status(relief=True)
        self.assertTrue(self.ask(dict(nightly=42))["nightly"]["permit"])
        # No waiter for longer than the gap: the backlog starts again.
        self.ask({})
        self.clock += lean_host.RELIEF_GAP_SECONDS + 5
        self.status(relief=True)
        self.assertEqual(self.ask({})["nightly"]["memory_margin"], "two_file")
        self.assertEqual(self.ask(dict(nightly=42))["nightly"]["permit"], 0)
        # Silence the gap check cannot see (no step in between) resets it as well.
        self.starve(dict(nightly=42))
        self.clock += lean_host.RELIEF_GAP_SECONDS + 5
        self.status(relief=True)
        self.assertEqual(self.ask(dict(nightly=42))["nightly"]["permit"], 0)

    def test_a_long_worker_compiler_wait_suspends_relief_until_it_starts(self):
        self.guest("nightly", ["nightly"])
        self.status(relief=True)
        self.start()
        self.assertTrue(self.starve(dict(nightly=42))["nightly"]["permit"])
        self.worker_wait = lean_host.RELIEF_WORKER_WAIT_SECONDS
        nightly = self.ask(dict(nightly=42))["nightly"]
        self.assertEqual(nightly["permit"], 0)
        self.assertEqual(nightly["memory_margin"], "two_file")
        self.assertEqual(self.report(), dict(active=True, guests=0, starved_guests=1,
                                             worker_oldest_wait=lean_host.RELIEF_WORKER_WAIT_SECONDS,
                                             held_for_workers=True))
        # The worker compiler started; the backlog was kept, so relief resumes at once.
        self.worker_wait = 5.0
        self.assertTrue(self.ask(dict(nightly=42))["nightly"]["permit"])

    def test_unknown_worker_waits_hold_relief_off(self):
        self.guest("nightly", ["nightly"])
        self.status(relief=True)
        self.start()
        self.worker_wait = None
        self.assertEqual(self.starve(dict(nightly=42))["nightly"]["permit"], 0)
        self.assertTrue(self.report()["held_for_workers"])

    def two_sided_wait(self, requesting=("pr",), guests=(("pr", ["pr"]), ("nightly", ["nightly"]))):
        """Starved guests (``requesting``) and an idle one, with workers waiting long.

        Returns ``ask`` and ``running``. ``ask(requests=None)`` sends a fresh request from each
        guest named in ``requests`` (default ``requesting``) and every guest's statistics
        (``running`` compilers each; None sends none), steps, and returns the PR frame; every
        frame is in ``self.last_frames``. The statistics count each start as admitted.
        """
        for name, kinds in guests:
            self.guest(name, kinds)
        self.status(relief=True)
        self.start()
        running = {name: 0 for name, _ in guests}
        running["workers"] = 0
        self.publisher.worker_compilers_running = lambda: running["workers"]
        admitted = self.admitted = {name: 0 for name, _ in guests}
        self.since = lean_statistics.empty()["since"]

        # As a broker does, each guest keeps its request id until it uses a permit for it.
        ids = {}

        def ask(requests=None):
            requests = requesting if requests is None else requests
            self.status(relief=True)
            for name, client in self.clients.items():
                if name not in ids or getattr(self, "last_frames", {}).get(name, {}).get("permit") == ids[name]:
                    self.request += 1
                    ids[name] = self.request
                message = f"{ids[name]}:96\n".encode() if name in requests else b"0:0\n"
                if running[name] is not None:
                    admitted[name] = max(admitted[name], running[name])
                    sample = dict(lean_statistics.empty(), since=self.since, observed=96 + admitted[name], waited=96,
                                  admitted=admitted[name], waiting_now=96 if name in requests else 0,
                                  running_now=running[name])
                    message += b"S" + json.dumps(sample).encode() + b"\n"
                client.sendall(message)
            self.step()
            self.last_frames = self.frames()
            return self.last_frames["pr"]

        self.starve({name: 96 for name in requesting})
        self.worker_wait = lean_pressure.MAX_WAIT_SECONDS / 2
        # The guests used the permits relief granted while starving: their next request ids
        # show it (a busy CPU admits ordinary CI nothing meanwhile). Then wait out the settling
        # time, as those starts never show in the statistics.
        self.busy_cpu = True
        ask()
        self.busy_cpu = False
        self.clock += 2 * lean_host.GRANT_SETTLE_SECONDS
        return ask, running

    def test_relief_breaks_a_two_sided_wait_when_no_compiler_runs(self):
        # ref-568: below the workers' two-file margin with nothing running, no worker can
        # start and nothing frees RAM, so holding relief for workers would stall both sides.
        ask, running = self.two_sided_wait()
        granted_at = self.clock
        pr = ask()
        self.assertEqual((pr["starts"], pr["memory_margin"]), (1, "one_file"))
        self.assertFalse(self.report()["held_for_workers"])
        # Until its statistics show the admitted compiler, the margin stays one-file (it
        # re-checks the margin after its broker grant) but admits no other start.
        for _ in range(3):
            pr = ask()
            self.assertEqual((pr["permit"], pr["memory_margin"]), (0, "one_file"))
        idle_until = self.clock - 1 + lean_host.IDLE_RELIEF_SECONDS
        # It runs, so it will free RAM: no more starts, and workers compete on equal terms
        # again once the window ends.
        running["pr"] = 1
        while self.clock < idle_until:
            pr = ask()
            self.assertEqual((pr["permit"], pr["memory_margin"]), (0, "one_file"))
        self.assertEqual(ask()["memory_margin"], "two_file")
        self.assertTrue(self.report()["held_for_workers"])
        # It finished: the next compiler starts once GRANT_SETTLE_SECONDS have passed since
        # the last grant.
        running["pr"] = 0
        while self.clock < granted_at + lean_host.GRANT_SETTLE_SECONDS:
            self.assertEqual(ask()["permit"], 0)
        self.assertTrue(ask()["permit"])
        # A worker compiler or another guest's compiler running keeps the hold too.
        self.clock += lean_host.GRANT_SETTLE_SECONDS
        running["workers"] = 1
        self.assertEqual(ask()["memory_margin"], "two_file")
        running.update(workers=0, nightly=1)
        self.assertEqual(ask()["memory_margin"], "two_file")
        running["nightly"] = 0
        self.assertEqual(ask()["memory_margin"], "one_file")
        # Enough RAM for a worker compiler to start: the hold applies, nothing running or not.
        self.clock += lean_host.GRANT_SETTLE_SECONDS
        self.available = 25 * GIB
        self.assertGreater(self.available, ci_priority.headroom(TOTAL))
        self.assertEqual(ask()["memory_margin"], "two_file")
        self.assertTrue(self.report()["held_for_workers"])
        # Unknown worker compilers (no collector) count as running.
        self.available = BETWEEN * GIB
        running["workers"] = None
        self.assertEqual(ask()["memory_margin"], "two_file")

    def test_a_guest_without_statistics_keeps_the_hold(self):
        # Its starts cannot be seen (still booting, or an old guest).
        ask, running = self.two_sided_wait()
        running["nightly"] = None
        self.clock += lean_host.TELEMETRY_SECONDS
        for _ in range(3):
            pr = ask()
            self.assertEqual((pr["permit"], pr["memory_margin"]), (0, "two_file"))
        running["nightly"] = 0
        self.assertTrue(ask()["permit"])

    def test_idle_relief_retries_a_start_which_never_shows(self):
        # Both guests are starved: one start between them.
        ask, running = self.two_sided_wait(requesting=("pr", "nightly"))
        granted_at = self.clock
        ask()
        self.assertEqual(sorted(f["starts"] for f in self.last_frames.values()), [0, 1])
        # The admitted compiler never shows (its guest-side check refused it).
        while self.clock < granted_at + lean_host.GRANT_SETTLE_SECONDS:
            ask()
            self.assertEqual([f["permit"] for f in self.last_frames.values()], [0, 0])
            self.assertEqual({f["memory_margin"] for f in self.last_frames.values()}, {"one_file"})
        ask()
        self.assertEqual(sorted(f["starts"] for f in self.last_frames.values()), [0, 1])

    def test_the_admitted_compiler_keeps_its_margin_for_its_recheck(self):
        ask, running = self.two_sided_wait()
        granted_at = self.clock
        self.assertTrue(ask()["permit"])
        # Workers gain room, so new grants follow the hold again, but the compiler just
        # admitted re-checks the one-file margin after its broker grant.
        self.workers = (TOTAL, 20 * GIB)
        while self.clock < granted_at + lean_host.IDLE_RELIEF_SECONDS:
            pr = ask()
            self.assertEqual((pr["permit"], pr["memory_margin"]), (0, "one_file"))
        self.assertEqual(ask()["memory_margin"], "two_file")

    def test_idle_relief_does_not_pace_starts_the_hold_allows(self):
        # CI's own (smaller) ceiling has room for a start at its two-file margin, while the
        # workers' larger margin does not: the hold would admit these, so idle relief must not
        # slow them to one per window.
        ask, running = self.two_sided_wait()
        self.available = 20 * GIB
        self.assertGreater(self.available, ci_priority.headroom(TOTAL))
        self.workers = (2 * TOTAL, 20 * GIB)
        self.assertLess(self.workers[1], ci_priority.headroom(2 * TOTAL))
        for _ in range(3):
            self.assertTrue(ask()["permit"])

    def test_idle_relief_reads_a_statistics_frame_split_across_reads(self):
        ask, running = self.two_sided_wait()
        running["nightly"] = None
        sample = dict(lean_statistics.empty(), since=self.since, observed=1, admitted=1, running_now=1)
        line = b"S" + json.dumps(sample).encode()
        # Padding makes the first read (4096 bytes) end inside the frame.
        line = line[:-1] + b" " * (4096 - len(line)) + b"}"
        self.clients["nightly"].sendall(b"0:0\n" + line[:3000])
        self.clients["nightly"].sendall(line[3000:] + b"\n")
        self.assertEqual(ask()["permit"], 0)

    def test_idle_relief_reads_this_steps_statistics_first(self):
        # A guest's compiler starting is reported in the same step as the PR's request: the
        # publisher must not admit against the stale idle state.
        ask, running = self.two_sided_wait()
        running["nightly"] = 1
        pr = ask()
        self.assertEqual((pr["permit"], pr["memory_margin"]), (0, "two_file"))
        self.assertTrue(self.report()["held_for_workers"])

    def test_idle_relief_measures_the_workers_slice(self):
        # The publisher runs in the CI slice, whose own limit can bind first: below CI's
        # two-file margin there, yet a worker compiler's wrapper sees room to start.
        ask, running = self.two_sided_wait()
        self.workers = (TOTAL, 20 * GIB)
        self.assertGreater(self.workers[1], ci_priority.headroom(TOTAL))
        pr = ask()
        self.assertEqual((pr["permit"], pr["memory_margin"]), (0, "two_file"))
        self.assertTrue(self.report()["held_for_workers"])
        # Against the workers' own ceiling, their margin is larger: the same RAM leaves no room.
        self.workers = (2 * TOTAL, 20 * GIB)
        self.assertLess(self.workers[1], ci_priority.headroom(2 * TOTAL))
        self.assertTrue(ask()["permit"])
        # Unknown worker RAM keeps the hold.
        self.clock += lean_host.GRANT_SETTLE_SECONDS
        self.publisher.worker_memory = lambda: None
        self.assertEqual(ask()["memory_margin"], "two_file")

    def test_an_idle_start_blocks_other_starts_until_it_shows(self):
        # Codex's first ordering: idle relief grants a start, then a staging guest asks while
        # that start has not shown. Both would pass their checks on the same RAM reading.
        ask, running = self.two_sided_wait(guests=(("pr", ["pr"]), ("staging", ["staging"])))
        self.assertTrue(ask()["permit"])
        granted_at = self.clock - 1
        # Its statistics are delayed: three seconds with nothing shown.
        for _ in range(3):
            self.clock -= 0.7
            ask(requests=("pr", "staging"))
            self.assertEqual(self.last_frames["staging"]["permit"], 0)
        # It shows, but has not allocated yet (a compiler reports its start before it execs):
        # staging still waits out GRANT_SETTLE_SECONDS, so idle relief adds no overlap.
        running["pr"] = 1
        while self.clock < granted_at + lean_host.GRANT_SETTLE_SECONDS:
            ask(requests=("pr", "staging"))
            self.assertEqual(self.last_frames["staging"]["permit"], 0)
        ask(requests=("pr", "staging"))
        self.assertTrue(self.last_frames["staging"]["permit"])

    def test_an_idle_start_unseen_blocks_others_for_the_settling_time(self):
        ask, running = self.two_sided_wait(guests=(("pr", ["pr"]), ("staging", ["staging"])))
        granted_at = self.clock
        self.assertTrue(ask()["permit"])
        while self.clock < granted_at + lean_host.GRANT_SETTLE_SECONDS:
            ask(requests=("staging",))
            self.assertEqual(self.last_frames["staging"]["permit"], 0)
        ask(requests=("staging",))
        self.assertTrue(self.last_frames["staging"]["permit"])

    def test_a_late_used_grant_blocks_idle_relief_until_its_start_can_show(self):
        # Codex's second ordering: staging is granted a start; its broker uses the permit late
        # (a delayed frame, and a guest clock two seconds behind lets it use a permit 12 s old),
        # and reports the start in statistics a second later.
        ask, running = self.two_sided_wait(guests=(("pr", ["pr"]), ("staging", ["staging"])))
        granted_at = self.clock
        # Staging asks while pr has nothing waiting, so staging takes the start.
        ask(requests=("staging",))
        permit = self.last_frames["staging"]["permit"]
        self.assertTrue(permit)
        # The broker keeps asking with the same request id: it has not used the permit.
        def staging_waits(request):
            self.status(relief=True)
            self.request += 1
            self.clients["pr"].sendall(f"{self.request}:96\n".encode() + stats(0, 0))
            self.clients["staging"].sendall(f"{request}:1\n".encode() + stats(0, staging_admitted[0]))
            self.step()
            self.last_frames = self.frames()
            return self.last_frames["pr"]

        staging_admitted = [0]

        def stats(running_now, admitted):
            sample = dict(lean_statistics.empty(), since=self.since, observed=96 + admitted, waited=96,
                          admitted=admitted, running_now=running_now)
            return b"S" + json.dumps(sample).encode() + b"\n"

        # RAM is short meanwhile, so the publisher does not grant the same request again.
        self.available = int(ci_priority.headroom(TOTAL, staging=True))
        self.clock = granted_at + 1
        while self.clock < granted_at + 14:
            self.assertEqual(staging_waits(permit)["permit"], 0)
            self.assertEqual(self.last_frames["staging"]["permit"], 0)
        # Used 14 s after the grant: the next id moves on, and its start has not shown yet.
        self.assertEqual(staging_waits(permit + 1)["permit"], 0)
        self.available = BETWEEN * GIB
        self.assertGreaterEqual(self.clock, granted_at + lean_host.GRANT_SETTLE_SECONDS)
        # Past GRANT_SETTLE_SECONDS, yet within START_VISIBLE_SECONDS of the use: still nothing.
        self.assertEqual(staging_waits(0)["permit"], 0)
        # Its start shows: something runs, so the hold applies.
        staging_admitted[0] = 1
        self.status(relief=True)
        self.request += 1
        self.clients["pr"].sendall(f"{self.request}:96\n".encode() + stats(0, 0))
        self.clients["staging"].sendall(b"0:0\n" + stats(1, 1))
        self.step()
        self.assertEqual(self.frames()["pr"]["permit"], 0)

    def test_idle_relief_waits_briefly_for_a_statistics_frame_still_arriving(self):
        ask, running = self.two_sided_wait()
        idle = dict(lean_statistics.empty(), since=self.since, observed=96, waited=96)
        busy = dict(idle, observed=97, admitted=1, running_now=1)
        idle_line = b"S" + json.dumps(idle).encode() + b"\n"
        busy_line = b"S" + json.dumps(busy).encode() + b"\n"

        def step(nightly=b""):
            self.request += 1
            self.status(relief=True)
            self.clients["pr"].sendall(f"{self.request}:96\n".encode()
                                       + b"S" + json.dumps(dict(idle, waiting_now=96)).encode() + b"\n")
            if nightly:
                self.clients["nightly"].sendall(nightly)
            self.step()
            return self.frames()["pr"]

        # An idle report, then the start of another.
        self.assertEqual(step(idle_line + idle_line[:50])["permit"], 0)
        self.clock += 0.5
        # The rest of that report and the start of one showing a compiler running: the new
        # frame gets its own wait, not the first one's.
        self.assertEqual(step(idle_line[50:] + busy_line[:50])["permit"], 0)
        self.clock -= 0.5
        self.assertEqual(step(busy_line[50:])["permit"], 0)
        self.assertEqual(step()["permit"], 0)
        # A frame which never completes defers starts for PARTIAL_FRAME_SECONDS only.
        self.clock += lean_host.TELEMETRY_SECONDS + lean_host.GRANT_SETTLE_SECONDS
        self.assertEqual(step(idle_line + idle_line[:50])["permit"], 0)
        self.assertTrue(step()["permit"])

    def test_idle_relief_rescans_for_legacy_worker_compilers_before_a_start(self):
        ask, running = self.two_sided_wait()
        # Idle seen with nothing asking; then a worker compiler too old to report to the
        # collector starts, just before the PR asks.
        ask(requests=())
        self.legacy_running = 1
        self.assertEqual(ask()["permit"], 0)
        self.legacy_running = 0
        self.assertTrue(ask()["permit"])

    def test_a_permit_for_no_starts_reserves_nothing(self):
        ask, running = self.two_sided_wait()
        ask(requests=())
        # A request for no compilers gets a permit the broker refuses: it starts nothing.
        self.request += 1
        self.status(relief=True)
        self.clients["pr"].sendall(f"{self.request}:0\n".encode())
        self.step()
        pr = self.frames()["pr"]
        self.assertTrue(pr["permit"])
        self.assertEqual(pr["starts"], 0)
        self.assertTrue(ask()["permit"])

    def test_a_start_the_two_file_margin_allowed_rechecks_that_margin(self):
        # CI's own ceiling admits a start at its two-file margin while the workers' does not.
        # That compiler re-checks the margin after its broker grant; if RAM has fallen by then,
        # it must still see the two-file margin, as without idle relief.
        ask, running = self.two_sided_wait()
        self.workers = (2 * TOTAL, 20 * GIB)
        self.available = 20 * GIB
        granted_at = self.clock
        pr = ask()
        self.assertTrue(pr["permit"])
        self.assertEqual(pr["memory_margin"], "two_file")
        self.available = BETWEEN * GIB
        while self.clock < granted_at + lean_host.GRANT_SETTLE_SECONDS:
            pr = ask()
            self.assertEqual((pr["permit"], pr["memory_margin"]), (0, "two_file"))
        pr = ask()
        self.assertEqual((pr["starts"], pr["memory_margin"]), (1, "one_file"))

    def test_a_grant_whose_guest_then_asks_for_nothing_may_have_been_used(self):
        # The broker reports 0 once a permit served its last waiter: that may be a late use.
        ask, running = self.two_sided_wait(guests=(("pr", ["pr"]), ("staging", ["staging"])))
        granted_at = self.clock
        ask(requests=("staging",))
        permit = self.last_frames["staging"]["permit"]
        self.assertTrue(permit)
        self.available = int(ci_priority.headroom(TOTAL, staging=True))
        self.clock = granted_at + 1
        while self.clock < granted_at + 14:
            ask(requests=("pr", "staging"))
            self.assertEqual(self.last_frames["staging"]["permit"], 0)
        # 14 s after the grant the broker has no waiter left.
        ask(requests=("pr",))
        self.available = BETWEEN * GIB
        self.assertGreaterEqual(self.clock, granted_at + lean_host.GRANT_SETTLE_SECONDS)
        self.assertEqual(ask(requests=("pr",))["permit"], 0)
        # START_VISIBLE_SECONDS after that possible use, nothing showed: idle relief resumes.
        self.assertTrue(ask(requests=("pr",))["permit"])

    def test_a_restarted_publisher_keeps_the_block_of_an_idle_start(self):
        ask, running = self.two_sided_wait(guests=(("pr", ["pr"]), ("staging", ["staging"])))
        granted_at = self.clock
        self.assertTrue(ask()["permit"])
        # The publisher restarts (a live update) a few seconds later.
        self.clock += 3
        self.publisher.close()
        self.start()
        self.publisher.worker_compilers_running = lambda: running["workers"]
        self.last_frames = {}
        while self.clock < granted_at + lean_host.GRANT_SETTLE_SECONDS:
            ask(requests=("pr", "staging"))
            self.assertEqual(self.last_frames["staging"]["permit"], 0)
            self.assertEqual(self.last_frames["pr"]["permit"], 0)
        ask(requests=("staging",))
        self.assertTrue(self.last_frames["staging"]["permit"])

    def test_a_restarted_publisher_waits_before_an_idle_start(self):
        # It cannot see what its predecessor granted.
        ask, running = self.two_sided_wait()
        self.publisher.close()
        self.start()
        self.publisher.worker_compilers_running = lambda: running["workers"]
        self.last_frames = {}
        started = self.clock - 1
        # Its first step counts as a grant. (Its compilers' backlog, kept only in memory,
        # would build again over RELIEF_ENGAGE_SECONDS; this test starts with it built.)
        self.publisher.backlog_since = {p: started - lean_host.RELIEF_ENGAGE_SECONDS for p in self.publisher.clients}
        self.publisher.backlog_seen = {p: started for p in self.publisher.clients}
        while self.clock < started + lean_host.GRANT_SETTLE_SECONDS:
            self.assertEqual(ask()["permit"], 0)
        self.assertTrue(ask()["permit"])

    def test_the_final_scan_counts_worker_compilers_the_collector_knows(self):
        # One may have started since the collector was polled.
        with patch.object(lean_pressure, "cpu_sample", side_effect=self.cpu_sample):
            publisher = lean_host.Publisher(collect=False)
        self.addCleanup(publisher.close)
        seen = []
        with patch.object(lean_host, "legacy_compilers",
                          side_effect=lambda known: seen.append(set(known)) or dict(running=1)):
            self.assertEqual(publisher.legacy_running(), 1)
        self.assertEqual(seen, [set()])

    def test_statistics_from_a_previous_connection_do_not_count(self):
        ask, running = self.two_sided_wait()
        ask(requests=())
        # The nightly guest's serial link reconnects; it has sent nothing on the new one yet.
        path = next(p for p in self.publisher.clients if p.parent.name == "nightly")
        self.publisher.drop(path)
        self.clients["nightly"].close()
        self.request += 1
        self.status(relief=True)
        self.clients["pr"].sendall(f"{self.request}:96\n".encode())
        self.step()
        client, _ = self.listeners["nightly"].accept()
        self.addCleanup(client.close)
        client.settimeout(1)
        self.clients["nightly"] = client
        self.assertEqual(self.frames()["pr"]["permit"], 0)
        self.last_frames = {}
        self.assertTrue(ask()["permit"])

    def test_a_guest_running_claim_keeps_the_hold_however_long(self):
        # A guest's statistics are its own claim; a stuck or lying guest keeps the hold, as on
        # main, rather than risk a start beside a compiler that is still running.
        ask, running = self.two_sided_wait()
        running["nightly"] = 1
        target = self.clock + lean_pressure.MAX_WAIT_SECONDS
        while self.clock < target:
            pr = ask()
            self.assertEqual((pr["permit"], pr["memory_margin"]), (0, "two_file"))
            self.clock += 29

    def test_an_owned_guest_whose_link_is_down_keeps_the_hold(self):
        ask, running = self.two_sided_wait()
        ask(requests=())
        # The nightly guest's pressure socket stops accepting: its compilers cannot be seen.
        self.listeners["nightly"].close()
        path = next(p for p in self.publisher.clients if p.parent.name == "nightly")
        self.publisher.drop(path)
        self.clients["nightly"].close()
        del self.clients["nightly"]
        for _ in range(3):
            self.assertEqual(ask()["permit"], 0)

    def test_a_grant_before_idle_relief_rechecks_the_margin_it_was_granted_under(self):
        # Workers hold relief with room of their own, so the PR is granted at the two-file
        # margin. RAM then falls and idle relief begins before the released compilers re-check:
        # they must still see the two-file margin.
        ask, running = self.two_sided_wait()
        self.available = 30 * GIB
        self.workers = (TOTAL, 30 * GIB)
        granted_at = self.clock
        pr = ask()
        self.assertTrue(pr["permit"])
        self.assertEqual(pr["memory_margin"], "two_file")
        self.available = BETWEEN * GIB
        self.workers = None
        while self.clock < granted_at + lean_host.GRANT_SETTLE_SECONDS:
            pr = ask()
            self.assertEqual((pr["permit"], pr["memory_margin"]), (0, "two_file"))
        self.assertEqual(ask()["memory_margin"], "one_file")

    def test_a_pinned_guest_never_gets_a_negative_start_count(self):
        ask, running = self.two_sided_wait()
        self.workers = (2 * TOTAL, 20 * GIB)
        self.available = 20 * GIB
        self.assertTrue(ask()["permit"])
        # Below the two-file margin, with a start still in the ramp allowance.
        self.available = 19 * GIB
        self.workers = (2 * TOTAL, 19 * GIB)
        self.publisher.recent = [self.clock]
        pr = ask()
        self.assertEqual((pr["permit"], pr["starts"]), (0, 0))

    def test_an_idle_start_is_recorded_before_its_permit_is_sent(self):
        ask, running = self.two_sided_wait()
        sent = []
        self.publisher.record_idle_grant = lambda now: sent.append(now) or False
        # The record cannot be written: no permit.
        self.assertEqual(ask()["permit"], 0)
        self.assertTrue(sent)
        del self.publisher.record_idle_grant
        self.assertTrue(ask()["permit"])
        record = store.read(self.root / "lean-idle-relief.json")
        self.assertEqual(record, dict(boot_id=lean_host.boot_id(), granted_monotonic=self.clock - 1))

    def test_a_record_from_another_boot_does_not_block(self):
        ask, running = self.two_sided_wait(guests=(("pr", ["pr"]), ("staging", ["staging"])))
        store.atomic(self.root / "lean-idle-relief.json", dict(boot_id="another", granted_monotonic=self.clock))
        self.publisher.close()
        self.start()
        self.publisher.worker_compilers_running = lambda: running["workers"]
        self.last_frames = {}
        ask(requests=("staging",))
        self.assertTrue(self.last_frames["staging"]["permit"])

    def test_worker_compilers_running_reads_the_collector_and_legacy_scan(self):
        with patch.object(lean_pressure, "cpu_sample", side_effect=self.cpu_sample):
            publisher = lean_host.Publisher(collect=False)
        self.addCleanup(publisher.close)
        self.assertIsNone(publisher.worker_compilers_running())

        class Collector:
            count = 0

            def running(self):
                return self.count

        publisher.statistics = Collector()
        publisher.legacy = {}
        self.assertEqual(publisher.worker_compilers_running(), 0)
        publisher.statistics.count = 2
        publisher.legacy = dict(running=1)
        self.assertEqual(publisher.worker_compilers_running(), 3)
        publisher.statistics = None

    def test_worker_memory_measures_the_workers_slice(self):
        root = self.root / "cgroup"
        fleet = "user.slice/user-1000.slice/user@1000.service/tauceti.slice/tauceti-fleet.slice"
        (root / fleet / "tauceti-fleet-workers.slice").mkdir(parents=True)
        (root / fleet / "tauceti-fleet-workers.slice" / "memory.current").write_text("0\n")
        own = self.root / "self-cgroup"
        own.write_text(f"0::/{fleet}/tauceti-fleet-ci.slice/tauceti-host-pressure.service\n")
        with patch.object(lean_pressure, "cpu_sample", side_effect=self.cpu_sample):
            publisher = lean_host.Publisher(collect=False)
        self.addCleanup(publisher.close)
        real = Path

        def path(value, *rest):
            value = {"/proc/self/cgroup": own, "/sys/fs/cgroup": root}.get(str(value), value)
            return real(value, *rest)

        with patch.object(lean_host, "Path", side_effect=path), \
                patch.object(lean_pressure, "memory", return_value=(TOTAL, 7 * GIB)) as memory:
            self.assertEqual(publisher.worker_memory(), (TOTAL, 7 * GIB))
            memory.assert_called_once_with(f"/{fleet}/tauceti-fleet-workers.slice")
            (root / fleet / "tauceti-fleet-workers.slice" / "memory.current").unlink()
            self.assertIsNone(publisher.worker_memory())
            own.write_text("0::/user.slice\n")
            self.assertIsNone(publisher.worker_memory())

    def test_worker_oldest_wait_reads_the_collector_and_legacy_scan(self):
        with patch.object(lean_pressure, "cpu_sample", side_effect=self.cpu_sample):
            publisher = lean_host.Publisher(collect=False)
        self.addCleanup(publisher.close)
        self.assertIsNone(publisher.worker_oldest_wait())
        publisher.statistics = object()
        publisher.last_workers = dict(publisher.last_workers, oldest_wait=12.5)
        self.assertEqual(publisher.worker_oldest_wait(), 12.5)
        publisher.legacy = dict(oldest_observed=200.0)
        self.assertEqual(publisher.worker_oldest_wait(), 200.0)
        publisher.statistics = None

    def test_transitions_both_ways(self):
        self.guest("nightly", ["nightly"])
        self.status(relief=False)
        self.start()
        self.assertEqual(self.starve(dict(nightly=42))["nightly"]["permit"], 0)
        self.status(relief=True)
        self.assertTrue(self.ask(dict(nightly=42))["nightly"]["permit"])
        self.status(relief=False)
        nightly = self.ask(dict(nightly=42))["nightly"]
        self.assertEqual(nightly["permit"], 0)
        self.assertEqual(nightly["memory_margin"], "two_file")
        self.assertEqual(self.report()["active"], False)
        self.assertEqual(self.report()["guests"], 0)

    def test_open_worker_admission_does_not_end_relief(self):
        # Admission flaps under load; it no longer decides relief.
        self.guest("nightly", ["nightly"])
        self.status(relief=True, active_worker_limit=60)
        store.atomic(self.root / "admission.json", dict(version=1, expires_at=self.clock + 25, workers=["w1"]))
        self.start()
        self.assertTrue(self.starve(dict(nightly=42))["nightly"]["permit"])

    def test_never_admits_below_the_staging_margin(self):
        self.guest("nightly", ["nightly"])
        self.status(relief=True)
        self.available = int(ci_priority.headroom(TOTAL, staging=True))
        self.start()
        self.assertEqual(self.starve(dict(nightly=42))["nightly"]["permit"], 0)

    def test_relief_keeps_the_cpu_limit_for_ordinary_ci(self):
        self.guest("nightly", ["nightly"])
        self.status(relief=True)
        self.busy_cpu = True
        self.start()
        self.assertEqual(self.starve(dict(nightly=42))["nightly"]["permit"], 0)

    def test_a_waiting_staging_guest_keeps_the_band_to_itself(self):
        self.guest("nightly", ["nightly"])
        self.guest("staging", ["staging"])
        self.status(relief=True)
        # 19 GiB: just below the two-file margin, two one-file credits. Staging takes one;
        # the one left would admit the nightly if a waiting staging guest did not hold relief off.
        self.available = 19 * GIB
        self.assertLess(self.available, ci_priority.headroom(TOTAL))
        self.start()
        self.starve(dict(nightly=42))
        frames = self.ask(dict(nightly=42, staging=1))
        self.assertTrue(frames["staging"]["permit"])
        self.assertEqual(frames["staging"]["starts"], 1)
        self.assertEqual(frames["nightly"]["permit"], 0)
        self.assertEqual(frames["nightly"]["memory_margin"], "two_file")
        # An idle staging guest leaves relief in force.
        frames = self.ask(dict(nightly=42))
        self.assertTrue(frames["nightly"]["permit"])
        self.assertEqual(frames["staging"]["permit"], 0)

    def test_stale_or_missing_relief_fails_closed(self):
        self.guest("nightly", ["nightly"])
        self.status(relief=True, age=lean_host.RELIEF_STATUS_SECONDS + 5)
        self.start()
        self.starve(dict(nightly=42))
        self.status(relief=True, age=lean_host.RELIEF_STATUS_SECONDS + 5)
        self.assertEqual(self.ask(dict(nightly=42))["nightly"]["permit"], 0)
        self.status(relief="yes")
        self.assertEqual(self.ask(dict(nightly=42))["nightly"]["permit"], 0)

    def test_host_without_workers_is_unchanged(self):
        # The controller of a CI-only host never sets the flag.
        self.guest("nightly", ["nightly"])
        self.status(relief=False, workers_enabled=False, memory_pressure=[])
        self.start()
        self.assertEqual(self.starve(dict(nightly=42))["nightly"]["permit"], 0)
        self.status(relief=None)
        self.assertEqual(self.ask(dict(nightly=42))["nightly"]["permit"], 0)


class GuestRelief(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.target = self.root / "pressure.json"
        required = self.root / "required"
        required.touch()
        for name, value in (("HOST_PRESSURE", self.target), ("HOST_REQUIRED", required)):
            p = patch.object(lean_pressure, name, value)
            p.start()
            self.addCleanup(p.stop)

    def allowed(self, **policy):
        observation = dict(version=1, at=100, cpu_percent=20, memory_total=TOTAL, memory_available=BETWEEN * GIB)
        self.target.write_text(json.dumps(dict(ci_priority.frame(observation, **policy), received_monotonic=100)))
        with patch.object(lean_pressure.time, "time", return_value=100), \
                patch.object(lean_pressure.time, "monotonic", return_value=100), \
                patch.object(lean_pressure, "memory", return_value=(TOTAL, 30 * GIB)):
            return lean_pressure.capacity_available()

    def test_ordinary_guest_wrapper_accepts_the_one_file_margin_only_during_relief(self):
        self.assertFalse(self.allowed())
        self.assertTrue(self.allowed(one_file=True))
        self.assertTrue(self.allowed(staging=True))


if __name__ == "__main__":
    unittest.main()
