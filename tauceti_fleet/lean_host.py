"""Coordinate compiler starts over serial ports; no network API or guest commands."""

import json
import math
import os
import re
import signal
import socket
import time
from pathlib import Path, PurePosixPath

from . import ci_priority, lean_pressure, lean_statistics
from .store import FleetError, atomic, read, state_dir


def slice_cpu(name):
    try:
        relative = next(
            line[3:] for line in Path("/proc/self/cgroup").read_text().splitlines() if line.startswith("0::")
        )
        group = Path("/sys/fs/cgroup") / relative.lstrip("/")
        parent = next(p for p in (group, *group.parents) if p.name == "tauceti-fleet.slice")
        stats = dict(
            line.split() for line in (parent / ("tauceti-fleet-" + name + ".slice/cpu.stat")).read_text().splitlines()
        )
        return int(stats["usage_usec"])
    except (OSError, ValueError, StopIteration, KeyError):
        return None


# The controller rewrites status.json every few seconds. An older relief flag
# may come from a controller which has stopped, so it lapses to the normal margin.
RELIEF_STATUS_SECONDS = 30
# Guest statistics older than this no longer describe its waiting compilers.
TELEMETRY_SECONDS = 10
# Relief starts once an ordinary guest's compilers have waited for starts this long
# without a gap of RELIEF_GAP_SECONDS. A build briefly short of RAM keeps the normal margin.
RELIEF_ENGAGE_SECONDS = 120
RELIEF_GAP_SECONDS = 60
# While a worker compiler has waited this long, ordinary CI uses the two-file margin, so
# worker and CI compilers compete on equal terms again, as without relief, and CI no
# longer takes every freed GiB first while a round's build waits.
RELIEF_WORKER_WAIT_SECONDS = 180
# The hold lapses for this long whenever the workers' RAM is below their (two-file) margin
# and no compiler runs on the host or in any guest: then no worker can start and nothing will
# free RAM, so holding would stall both sides until lean_pressure.MAX_WAIT_SECONDS (ref-568).
# The margin stays one-file for the whole window and for this long after each start it
# admits, because guest compilers poll for it every few seconds and re-check it after their
# broker grants a start.
IDLE_RELIEF_SECONDS = 10
# A guest reporting running compilers keeps the hold only while it shows progress within this
# long: a start the host granted it, or a start or finish above its session's high-water marks.
# Its statistics are its own claim, and a descendant holding an exited compiler's socket
# would otherwise keep the hold until the wait limit.
GUEST_RUNNING_TRUST_SECONDS = 600
# Idle relief waits this long for a guest's statistics frame which has partly arrived.
PARTIAL_FRAME_SECONDS = 1
# A granted start is settled once its guest's statistics show it (admitted rose above the count
# at the grant), or after GRANT_SETTLE_SECONDS: a broker uses a permit up to 10 s old by its own
# clock (lean_guest.Broker.grant), 12 s of host time with the 2 s of skew it tolerates, and
# then reports the start in statistics sent once a second, about 13.2 s in all. A consumption
# seen (the guest's request id moved past the grant) still waits START_VISIBLE_SECONDS for the
# start to show. Idle relief admits nothing while any grant is unsettled or was made within
# GRANT_SETTLE_SECONDS, and no other start is granted while its own start is unsettled.
GRANT_SETTLE_SECONDS = 15
START_VISIBLE_SECONDS = 2
# Compiler starts admitted within this window count against the RAM they will
# allocate, since a just-started compiler has not allocated yet.
RAMP_SECONDS = 0.25
# Peak RSS of a typical file: above 99.5% of the 23,622 files measured in
# docs/evidence/lean-peak-rss-2026-11-03.json (median 1.34 GiB, 99.5th percentile
# 1.94 GiB; 100 files exceed 2 GiB and 4 exceed 6 GiB).
TYPICAL_FILE_RSS_BYTES = 2 * 1024**3


def window_starts(available, headroom, floor):
    """Compiler starts one ramp window may hold.

    ``headroom`` is the guest's margin and ``floor`` the staging (one-file) margin,
    the smallest any guest keeps free. Each start counts as a typical file and must
    fit above the guest's margin; if one start in the window is the measured worst
    file and the others are typical, RAM above ``floor`` still covers them all, and
    since ``floor`` exceeds a worst file less a typical one, two worst files among
    them still fit in the RAM free when the window opened. Near the margin, with
    less than one worst file free above it, the earlier pacing (each start a worst
    file) applies unchanged, so starts are no faster when RAM is short, and a window
    never holds fewer starts than it did. A guest with a larger margin (ordinary CI)
    leaves the last start of a window to guests with the one-file margin (staging,
    relieved CI), as the earlier pacing did.
    """
    budget = available - headroom
    if budget <= 0:
        return 0
    worst = lean_pressure.WORST_FILE_RSS_BYTES
    earlier = math.ceil(budget / worst)
    if budget < worst:
        return earlier
    typical = min(math.ceil(budget / TYPICAL_FILE_RSS_BYTES),
                  1 + math.floor((available - floor - worst) / TYPICAL_FILE_RSS_BYTES))
    if headroom > floor:
        typical = min(typical, window_starts(available, floor, floor) - 1)
    return max(earlier, typical)


def memory_relief(status, now):
    """Whether the controller lets starved ordinary CI use staging's one-file RAM margin.

    The controller sets ``ci_starved_memory_relief`` on hosts which run workers
    (host.ci_memory_relief); the publisher then applies it per guest
    (Publisher.step). A stale or missing status keeps the two-file margin. The
    flag has a new name because publishers before it read ``ci_memory_relief`` as
    "no worker round is running" and would relieve every guest at once.
    """
    at = status.get("observed_at")
    return (status.get("ci_starved_memory_relief") is True and type(at) in (int, float)
            and 0 <= now - at <= RELIEF_STATUS_SECONDS)


def worker_cpu():
    """Low-priority workers yield to CI; their CPU use must not block CI starts."""
    return slice_cpu("workers")


class Publisher:
    def __init__(self, *, collect=True):
        self.clients = {}
        self.previous = lean_pressure.cpu_sample()
        self.previous_worker = worker_cpu()
        self.cpu_baseline = None
        self.pending = {}
        self.buffers = {}
        self.granted = {}
        self.granted_at = {}
        self.recent = []
        self.turn = 0
        # Per guest: monotonic start and last sighting of its unbroken compiler backlog.
        self.backlog_since = {}
        self.backlog_seen = {}
        # Idle relief (Publisher.idle_relief): when it lapses, and its last start.
        self.idle_relief_until = -math.inf
        self.idle_start_at = -math.inf
        self.idle_start_path = None
        # Last start granted to any guest; per guest, its unsettled grants (Publisher.settled);
        # the idle relief grant, until settled; since when each guest's input ends in a partial line.
        # None until the first step, which counts as a grant: a publisher started meanwhile
        # cannot see what its predecessor granted (Publisher.restore).
        self.last_any_grant_at = None
        self.grants = {}
        self.idle_grant = None
        self.partial_since = {}
        self.two_file_until = {}
        self.connected_at = {}
        # Per guest: collector session and its highest admitted and completed counts.
        self.remote_high = {}
        # Per guest: monotonic time its statistics last showed a compiler start or finish,
        # or none running.
        self.remote_progress_at = {}
        try:
            saved = read(state_dir() / "lean-statistics.json", {})
            if not isinstance(saved, dict):
                saved = {}
        except FleetError:
            saved = {}
        now = time.time()

        def timestamp(value):
            return type(value) in (int, float) and math.isfinite(value) and 0 < value <= now + 5

        since = saved.get("admission_seen_since")
        self.admission_seen_since = since if timestamp(since) else now
        admissions = saved.get("last_admission_seen", {})
        admissions = admissions if isinstance(admissions, dict) else {}
        self.last_admission_seen = {
            k: admissions.get(k) if timestamp(admissions.get(k)) else None for k in ("workers", "ci")
        }
        self.statistics = None
        self.remote_statistics = (
            {p: v for p, v in saved.get("sources", {}).items() if isinstance(p, str) and lean_statistics.valid(v)}
            if isinstance(saved.get("sources", {}), dict)
            else {}
        )
        self.remote_statistics_times = (
            saved.get("source_times", {}) if isinstance(saved.get("source_times"), dict) else {}
        )
        self.last_workers = (
            saved.get("workers") if lean_statistics.valid(saved.get("workers")) else lean_statistics.empty()
        )
        if saved.get("restart_loss_accounting") != 2:
            # Earlier reports could not distinguish a cancelled wait from an
            # observation interrupted by our own restart. Preserve it as unknown.
            self.last_workers = dict(
                self.last_workers, lost=self.last_workers["lost"] + self.last_workers["abandoned"], abandoned=0
            )
        self.archived_statistics = (
            saved.get("archived") if lean_statistics.valid(saved.get("archived")) else lean_statistics.empty()
        )
        self.archived_keys = (
            [x for x in saved.get("archived_keys", [])[-1024:] if isinstance(x, str) and len(x) < 512]
            if isinstance(saved.get("archived_keys", []), list)
            else []
        )
        self.legacy = saved.get("legacy", {}) if isinstance(saved.get("legacy"), dict) else {}
        try:
            if collect:
                self.statistics = lean_statistics.Collector(
                    Path("/run/user") / str(os.getuid()) / "tauceti-lean-statistics.sock", initial=self.last_workers
                )
                self.statistics.listen()
        except OSError:
            self.statistics = None

    def close(self):
        if self.statistics:
            try:
                self.statistics.close()
            except (OSError, KeyError, ValueError):
                pass
        for client in self.clients.values():
            client.close()
        self.clients.clear()

    def step(self):
        if self.statistics:
            try:
                self.statistics.poll()
            except (OSError, KeyError, ValueError):
                try:
                    self.statistics.close()
                except (OSError, KeyError, ValueError):
                    pass
                self.statistics = None
        current = lean_pressure.cpu_sample()
        workers = worker_cpu()
        elapsed = max(1, current[0] - self.previous[0])
        worker_percent = (
            max(0, workers - self.previous_worker) * os.sysconf("SC_CLK_TCK") / 10000 / elapsed
            if workers is not None and self.previous_worker is not None
            else 0
        )
        total, available = lean_pressure.memory()
        value = dict(
            version=1,
            at=time.time(),
            cpu_percent=max(0, lean_pressure.cpu_percent(self.previous, current) - worker_percent),
            memory_total=total,
            memory_available=available,
            statistics=1,
        )
        self.previous = current
        self.previous_worker = workers
        paths = set((state_dir() / "vms").glob("*/pressure.sock"))
        try:
            status = read(state_dir() / "status.json", {})
            if not isinstance(status, dict):
                status = {"unavailable": True}
        except FleetError:
            status = {"unavailable": True}
        owned = (
            {str(Path(v["directory"]) / "pressure.sock") for v in status["ci_vms"] if v.get("directory")}
            if isinstance(status.get("ci_vms"), list)
            else None
        )
        staging_paths = {Path(v["directory"]) / "pressure.sock" for v in ci_priority.receipts(status)
                         if v.get("directory") and ci_priority.staging(v)}
        relief = memory_relief(status, time.time())
        worker_wait = self.worker_oldest_wait()
        # Unknown worker waits (no collector) also suspend relief.
        workers_waiting_long = worker_wait is None or worker_wait >= RELIEF_WORKER_WAIT_SECONDS
        relieved = 0
        starved = 0
        for path in list(self.remote_statistics):
            if Path(path) not in paths and (path not in owned if owned is not None else not status):
                self.archive_statistics(path)
        for state in (self.remote_progress_at, self.remote_high):
            for path in set(state) - {str(p) for p in paths}:
                state.pop(path)
        for path in set(self.clients) - paths:
            self.drop(path)
            if owned is not None and str(path) not in owned:
                self.archive_statistics(str(path))
        ordered = sorted(paths)
        if ordered:
            self.turn = (self.turn + 1) % len(ordered)
            ordered = ordered[self.turn :] + ordered[: self.turn]
        ordered.sort(key=lambda path: path not in staging_paths)
        # Read every guest's requests and statistics before deciding anything from them.
        for path in ordered:
            try:
                self.receive(path)
            except OSError:
                # A slow or hostile guest cannot stall the other guests.
                self.drop(path)
        now = time.monotonic()
        if self.last_any_grant_at is None:
            self.restore(now)
        for path in list(self.grants):
            self.grants[path] = [g for g in self.grants[path] if not self.settled(path, g, now)]
            if not self.grants[path]:
                del self.grants[path]
        idle_relief, idle_start = (self.idle_relief(now) if workers_waiting_long and worker_wait is not None
                                   else (False, False))
        if idle_relief:
            workers_waiting_long = False
        # A brief ramp allowance covers compilers which were just admitted but
        # have not allocated yet. It reserves no physical CPUs or guest RAM.
        self.recent = [at for at in self.recent if now - at < RAMP_SECONDS]
        floor = ci_priority.headroom(total, staging=True)
        for path in ordered:
            if path not in self.clients:
                continue
            try:
                request, waiting = self.pending.get(path, (0, 0))
                staging = path in staging_paths
                backlog = self.backlog(path, request or self.reported_waiting(path), now)
                starved += not staging and backlog
                # While a staging guest waits, ordinary CI keeps the two-file margin, so the
                # band between the margins stays staging's. Staging guests are served first.
                one_file = (not staging and relief and backlog and not workers_waiting_long
                            and not any(self.pending.get(p, (0, 0))[0] for p in staging_paths))
                relieved += one_file
                headroom = ci_priority.headroom(total, staging=staging or one_file)
                # Staging (the head batch) needs only one worst-file margin, so it is admitted
                # after ordinary CI stops and waits only when the shared ceiling is nearly full.
                credits = max(0, window_starts(available, headroom, floor) - len(self.recent))
                if not staging and value["cpu_percent"] > lean_pressure.CPU_LIMIT_PERCENT:
                    credits = 0
                # Starts which fit the two-file margin need no idle relief, and get no more than it allows.
                held = window_starts(available, ci_priority.headroom(total), floor) - len(self.recent)
                # A guest granted a start the two-file margin allowed sees that margin for
                # GRANT_SETTLE_SECONDS, so the compiler re-checks it, as without idle relief.
                pinned = now < self.two_file_until.get(path, -math.inf)
                idle_grant = one_file and idle_relief and held <= 0 and not pinned
                margin_one_file = one_file
                if one_file and idle_relief:
                    # Idle relief admits one compiler at a time, and only while none runs:
                    # it only has to restart progress. Only then does the guest see the one-file
                    # margin (its compilers ask for a start only once the margin admits one).
                    credits = (min(credits, 1) if idle_start else 0) if idle_grant else min(credits, held)
                    margin_one_file = idle_grant
                # The guest given idle relief's last start keeps the one-file margin while that
                # compiler re-checks it after its broker grant, whatever decides new grants.
                recheck = path == self.idle_start_path and now - self.idle_start_at < IDLE_RELIEF_SECONDS
                if self.idle_grant is not None:
                    # Until idle relief's start shows, any other start could join it on one reading.
                    if self.settled(*self.idle_grant, now, shown=False):
                        self.idle_grant = None
                    else:
                        credits = 0
                unacknowledged = request != self.granted.get(path) or now - self.granted_at.get(path, 0) >= 2
                permit = request if credits and request and unacknowledged else 0
                remaining = sum(bool(self.pending.get(p, (0, 0))[0]) for p in ordered[ordered.index(path) :]
                                if (p in staging_paths) == staging)
                starts = min(256, waiting, math.ceil(credits / max(1, remaining))) if permit else 0
                if starts and idle_grant and self.legacy_running():
                    # A worker compiler too old for the collector may have started since the last scan.
                    permit = starts = 0
                frame = (json.dumps(dict(ci_priority.frame(value, staging=staging, one_file=margin_one_file or recheck),
                                         permit=permit,
                                         starts=starts), allow_nan=False) + "\n").encode()
                self.clients[path].sendall(frame)
                if permit:
                    self.granted[path] = permit
                    self.granted_at[path] = now
                if starts:
                    # A broker refuses a permit for no starts; it starts nothing.
                    self.recent.extend([now] * starts)
                    self.last_any_grant_at = now
                    idle_start = False
                    # It shows once the guest's admitted count covers it and its earlier unsettled grants.
                    high = self.remote_high.get(str(path))
                    earlier = sum(g["starts"] for g in self.grants.get(path, ()))
                    self.grants.setdefault(path, []).append(dict(
                        request=permit, last_id=permit, at=now, consumed=None, starts=starts, since=high and high[0],
                        admitted=high and high[1] + earlier + starts))
                    # A host grant is progress the guest cannot invent.
                    self.remote_progress_at[str(path)] = now
                    if one_file and idle_relief and not idle_grant:
                        self.two_file_until[path] = now + GRANT_SETTLE_SECONDS
                    if idle_grant:
                        self.idle_grant = (path, self.grants[path][-1])
                        # A publisher started meanwhile keeps the block (Publisher.restore).
                        atomic(state_dir() / "lean-idle-relief.json", dict(granted_at=time.time()))
                        self.idle_start_at = now
                        self.idle_start_path = path
                        idle_start = False
                        self.idle_relief_until = max(self.idle_relief_until, now + IDLE_RELIEF_SECONDS)
            except OSError:
                # Close after a partial frame too; the receiver discards that frame.
                self.drop(path)
        if time.time() - getattr(self, "reported_at", 0) >= 1:
            atomic(
                state_dir() / "lean-host-pressure.json",
                dict(value, guests=len(self.clients), waiting_guests=sum(bool(n) for n, _ in self.pending.values()),
                     staging_priority=dict(guests=sum(path in staging_paths for path in self.clients),
                                           cpu_sleeps=False, memory_sleeps=True,
                                           headroom_gib=ci_priority.headroom(total, staging=True) / 1024**3,
                                           normal_headroom_gib=ci_priority.headroom(total) / 1024**3),
                     start_pacing=dict(window_seconds=RAMP_SECONDS, window_starts=len(self.recent),
                                       typical_file_gib=TYPICAL_FILE_RSS_BYTES / 1024**3,
                                       worst_file_gib=lean_pressure.WORST_FILE_RSS_BYTES / 1024**3),
                     ci_memory_relief=dict(active=relief, guests=relieved, starved_guests=starved,
                                           worker_oldest_wait=worker_wait,
                                           held_for_workers=bool(relief and starved and workers_waiting_long))),
            )
            self.reported_at = time.time()
            workers = (
                self.statistics.snapshot()
                if self.statistics
                else dict(self.last_workers, waiting_now=0, running_now=0, oldest_wait=0.0)
            )
            self.observe_admissions("workers", self.last_workers, workers)
            self.last_workers = workers
            if time.time() - getattr(self, "legacy_at", 0) >= 5:
                previous_stats = self.legacy
                self.legacy = legacy_compilers(
                    {v["pid"] for v in self.statistics.clients.values()} if self.statistics else set()
                )
                previous = getattr(self, "legacy_waiters", {})
                self.legacy_waiters = {p: previous.get(p, time.monotonic()) for p in self.legacy.pop("_pids", [])}
                self.legacy["oldest_observed"] = max(
                    (time.monotonic() - t for t in self.legacy_waiters.values()), default=0.0
                )
                elapsed = time.time() - previous_stats.get("sampled_at", 0)
                elapsed = elapsed if 0 <= elapsed <= 10 else 0
                self.legacy["sampled_wait_seconds"] = (
                    previous_stats.get("sampled_wait_seconds", 0.0) + previous_stats.get("waiting", 0) * elapsed
                )
                self.legacy["sampled_run_seconds"] = (
                    previous_stats.get("sampled_run_seconds", 0.0) + previous_stats.get("running", 0) * elapsed
                )
                self.legacy["sampled_since"] = previous_stats.get("sampled_since", time.time())
                self.legacy["sampled_at"] = time.time()
                self.legacy_at = time.time()
            fresh = {
                path
                for path in self.remote_statistics
                if Path(path) in self.clients
                and type(self.remote_statistics_times.get(path)) in (int, float)
                and 0 <= time.time() - self.remote_statistics_times[path] <= 10
            }
            ci_rows = [
                v if p in fresh else dict(v, waiting_now=0, running_now=0, oldest_wait=0.0)
                for p, v in self.remote_statistics.items()
            ]
            value = dict(
                version=1,
                restart_loss_accounting=2,
                admission_seen_since=self.admission_seen_since,
                last_admission_seen=self.last_admission_seen,
                cpu_usage=self.cpu_usage(),
                at=time.time(),
                workers=workers,
                ci=lean_statistics.merge([self.archived_statistics, *ci_rows]),
                sources=self.remote_statistics,
                archived=self.archived_statistics,
                archived_keys=self.archived_keys,
                source_times=self.remote_statistics_times,
                telemetry_guests=len(fresh),
                connected_guests=len(self.clients),
                worker_collector_available=self.statistics is not None,
                wait_bucket_upper_seconds=[*lean_statistics.BINS, None],
                legacy=getattr(self, "legacy", {}),
            )
            atomic(state_dir() / "lean-statistics.json", value)
            report = {k: v for k, v in value.items() if k not in ("sources", "source_times", "archived", "archived_keys")}
            # Preserve VM identity without exposing the private serial-socket path.
            report["instances"] = {
                Path(path).parent.name: dict(
                    observed_at=self.remote_statistics_times.get(path),
                    **{key: stats[key] for key in ("waiting_now", "running_now", "completed", "oldest_wait", "wait_seconds", "run_seconds", "lost")},
                )
                for path, stats in self.remote_statistics.items()
                if re.fullmatch(r"[a-f0-9]{16}", Path(path).parent.name) and lean_statistics.valid(stats)
            }
            atomic(state_dir() / "lean-statistics-report.json", report)

    def receive(self, path):
        """Connect to a guest and read its pending admission request and statistics."""
        if path not in self.clients:
            client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.clients[path] = client
            client.settimeout(0.001)
            client.connect(str(path))
            self.connected_at[path] = time.time()
        # Read what has arrived, so a frame split across reads is whole before decisions use it.
        # A few reads bound the time a flooding guest takes.
        for _ in range(4):
            try:
                chunk = self.clients[path].recv(4096)
            except TimeoutError:
                return
            if not chunk:
                raise OSError("guest disconnected")
            self.parse(path, chunk)

    def parse(self, path, chunk):
        buffer = self.buffers.get(path, b"") + chunk
        if len(buffer) > 8192:
            raise OSError("oversized admission request")
        crossed = b"\n" in buffer
        while b"\n" in buffer:
            request, buffer = buffer.split(b"\n", 1)
            if request.startswith(b"S"):
                self.observe_statistics(str(path), request[1:])
                continue
            fields = request.split(b":")
            if (
                len(fields) not in (1, 2)
                or any(not f.isdigit() for f in fields)
                or len(fields[0]) > 18
                or len(fields[-1]) > 18
            ):
                raise OSError("invalid admission request")
            self.pending[path] = (int(fields[0]), min(256, int(fields[1])) if len(fields) == 2 else 1)
            # The broker moves to a new request id once it has used a permit, or to 0 when that
            # served its last waiter (or its waiters left): either may be a use.
            request_id = int(fields[0])
            for grant in self.grants.get(path, ()):
                if request_id != grant["last_id"]:
                    if request_id != grant["request"]:
                        grant["consumed"] = time.monotonic()
                    grant["last_id"] = request_id
        self.buffers[path] = buffer
        if not buffer:
            self.partial_since.pop(path, None)
        elif crossed:
            # A new frame has begun: it gets its own wait.
            self.partial_since[path] = time.monotonic()
        else:
            self.partial_since.setdefault(path, time.monotonic())

    def drop(self, path):
        client = self.clients.pop(path, None)
        if client:
            client.close()
        for state in (self.pending, self.buffers, self.granted, self.granted_at, self.backlog_since, self.backlog_seen,
                      self.partial_since, self.connected_at):
            state.pop(path, None)

    def idle_relief(self, now):
        """Whether the hold for waiting workers lapses because no compiler can start or will free RAM,
        and whether it may admit a compiler now.

        The hold lapses while a worker compiler's wrapper sees less RAM than its (two-file)
        margin in the workers' slice and no compiler runs (compilers_idle), and for
        IDLE_RELIEF_SECONDS after. It admits a start only while no compiler runs, every
        granted start is settled, and none was granted within GRANT_SETTLE_SECONDS.
        """
        workers = self.worker_memory()
        if workers is None or workers[1] >= ci_priority.headroom(workers[0]):
            return False, False
        idle = self.compilers_idle(now)
        if idle:
            self.idle_relief_until = max(self.idle_relief_until, now + IDLE_RELIEF_SECONDS)
        lapsed = now < self.idle_relief_until
        start = (lapsed and idle and now - self.last_any_grant_at >= GRANT_SETTLE_SECONDS and not self.grants
                 # A statistics frame still arriving may report a compiler running; a guest
                 # trickling one defers starts for at most PARTIAL_FRAME_SECONDS.
                 and not any(self.buffers.get(path) and now - since < PARTIAL_FRAME_SECONDS
                             for path, since in self.partial_since.items()))
        return lapsed, start

    def restore(self, now):
        """Keep a predecessor's idle relief start blocking other starts, and wait
        GRANT_SETTLE_SECONDS before an idle start, for starts its predecessor granted."""
        self.last_any_grant_at = now
        try:
            at = read(state_dir() / "lean-idle-relief.json", {}).get("granted_at")
        except (FleetError, AttributeError):
            return
        age = time.time() - at if type(at) in (int, float) else math.inf
        if 0 <= age < GRANT_SETTLE_SECONDS:
            self.idle_grant = (None, dict(at=now - age, consumed=None))
            self.idle_start_at = now - age

    def settled(self, path, grant, now, *, shown=True):
        """Whether a granted start shows in its guest's statistics (with ``shown``), or can no
        longer start unseen."""
        high = self.remote_high.get(str(path))
        if shown and high is not None and grant["since"] == high[0] and grant["admitted"] is not None \
                and high[1] >= grant["admitted"]:
            return True
        # A permit is used within a few seconds of the grant or never; possible uses seen later
        # (waiters coming and going) stop counting once twice GRANT_SETTLE_SECONDS have passed.
        return now - grant["at"] >= GRANT_SETTLE_SECONDS and (
            grant["consumed"] is None or now - grant["consumed"] >= START_VISIBLE_SECONDS
            or now - grant["at"] >= 2 * GRANT_SETTLE_SECONDS)

    def legacy_running(self):
        """Worker compilers a fresh process scan finds running, whether or not they report to the
        collector (one may have started since the collector was polled)."""
        return legacy_compilers(set())["running"]

    def worker_memory(self):
        """(total, available) RAM as a worker compiler's wrapper measures it, or None when unknown.

        This publisher runs in the CI slice, whose own MemoryMax can bind before the ceiling
        the slices share; the wrappers measure the workers' slice and its ancestors.
        """
        try:
            relative = next(
                line[3:] for line in Path("/proc/self/cgroup").read_text().splitlines() if line.startswith("0::")
            )
            group = PurePosixPath(relative)
            parent = next(p for p in (group, *group.parents) if p.name == "tauceti-fleet.slice")
            workers = parent / "tauceti-fleet-workers.slice"
            if not (Path("/sys/fs/cgroup") / str(workers).lstrip("/") / "memory.current").is_file():
                return None
            return lean_pressure.memory(str(workers))
        except (OSError, ValueError, StopIteration, KeyError):
            return None

    def reported_waiting(self, path):
        """Whether the guest's fresh statistics report compilers waiting to start.

        A compiler asks the guest broker for a permit only after the host frame shows
        capacity, so compilers held back by the two-file margin send no request. Their
        wrapper still reports the wait, once a second, in the guest's statistics.
        """
        sample = self.remote_statistics.get(str(path))
        at = self.remote_statistics_times.get(str(path))
        return (isinstance(sample, dict) and type(at) in (int, float)
                and 0 <= time.time() - at <= TELEMETRY_SECONDS and sample.get("waiting_now", 0) > 0)

    def backlog(self, path, waiting, now):
        """Whether the guest's compilers have waited for starts for RELIEF_ENGAGE_SECONDS.

        ``waiting`` is a broker request or reported waiting compilers. Gaps up to
        RELIEF_GAP_SECONDS (a moment with every waiter admitted) do not reset it.
        """
        if waiting:
            if now - self.backlog_seen.get(path, now) > RELIEF_GAP_SECONDS:
                self.backlog_since.pop(path, None)
            self.backlog_since.setdefault(path, now)
            self.backlog_seen[path] = now
        elif path in self.backlog_since and now - self.backlog_seen[path] > RELIEF_GAP_SECONDS:
            self.backlog_since.pop(path)
            self.backlog_seen.pop(path)
        since = self.backlog_since.get(path)
        return since is not None and now - since >= RELIEF_ENGAGE_SECONDS

    def worker_oldest_wait(self):
        """Longest present wait of a worker compiler in seconds, or None when unknown.

        Uses the snapshot taken with the last report (at most a second old). Compilers
        too old to report to the collector count through the legacy process scan.
        """
        if not self.statistics:
            return None
        reported = self.last_workers.get("oldest_wait", 0.0)
        legacy = getattr(self, "legacy", {}).get("oldest_observed", 0.0)
        values = [v for v in (reported, legacy) if type(v) in (int, float) and math.isfinite(v)]
        return max(values, default=0.0)

    def worker_compilers_running(self):
        """Worker compilers running now, from the collector and the legacy scan, or None when unknown."""
        if not self.statistics:
            return None
        values = [self.statistics.running(), getattr(self, "legacy", {}).get("running", 0)]
        return sum(v for v in values if type(v) is int and v > 0)

    def compilers_idle(self, now):
        """Whether no worker compiler runs and no connected guest's fresh statistics report one running.

        Unknown worker counts (no collector) count as running, and a connected guest without
        fresh statistics (still booting, or an old guest) keeps the hold, since its starts
        cannot be seen.
        Guest statistics are the guest's own claim, so a guest whose compilers have neither
        started nor finished for GUEST_RUNNING_TRUST_SECONDS no longer keeps the hold.
        """
        if self.worker_compilers_running() != 0:
            return False
        for path in self.clients:
            sample = self.remote_statistics.get(str(path))
            at = self.remote_statistics_times.get(str(path))
            if not (isinstance(sample, dict) and type(at) in (int, float)
                    and 0 <= time.time() - at <= TELEMETRY_SECONDS and at >= self.connected_at.get(path, math.inf)):
                # Without fresh statistics on this connection a guest's starts cannot be seen.
                return False
            if (sample.get("running_now", 0) > 0
                    and now - self.remote_progress_at.get(str(path), now) < GUEST_RUNNING_TRUST_SECONDS):
                return False
        return True

    def cpu_usage(self):
        now = time.monotonic()
        counters = {name: slice_cpu(name) for name in ("workers", "ci")}
        previous = self.cpu_baseline
        self.cpu_baseline = (now, counters)
        result = dict(at=time.time())
        for name, value in counters.items():
            before = previous[1].get(name) if previous else None
            elapsed = now - previous[0] if previous else 0
            result[name] = ((value - before) / 1e6 / elapsed
                            if value is not None and before is not None and value >= before and 0 < elapsed <= 10
                            else None)
        return result

    def observe_admissions(self, kind, prior, sample):
        """Track confirmed counter increases, not permits or merged totals.

        Guest clocks are independent, so report the host observation time. A
        first snapshot from an older collector seeds a baseline, not activity.
        """
        same_session = prior.get("since") == sample["since"]
        previous = prior.get("admitted", 0) if same_session else 0
        if sample["admitted"] > previous and (same_session or sample["since"] >= self.admission_seen_since):
            self.last_admission_seen[kind] = time.time()

    def archive_statistics(self, path):
        previous = self.remote_statistics.pop(path, None)
        self.remote_statistics_times.pop(path, None)
        if previous:
            key = f"{path}@{float(previous['since']):.6f}"
            if key in self.archived_keys:
                return
            previous = dict(previous, waiting_now=0, running_now=0, oldest_wait=0.0)
            self.archived_statistics = lean_statistics.merge([self.archived_statistics, previous])
            self.archived_keys = [*self.archived_keys, key][-1024:]

    def observe_statistics(self, path, payload):
        # Telemetry is untrusted and observational. Bound JSON nesting before
        # decoding, and isolate every decoder/validation error from admission.
        try:
            if payload[:1] != b"{" or len(payload) > 4096 or payload.count(b"[") > 2 or payload.count(b"{") > 2:
                return
            sample = json.loads(payload)
            if not lean_statistics.valid(sample):
                return
            if f"{path}@{float(sample['since']):.6f}" in self.archived_keys:
                return
            prior = self.remote_statistics.get(path, {})
            self.observe_admissions("ci", prior, sample)
            # Only this host's clock and a counter rising within one collector session renew the
            # trust in a running claim: a new session (or a counter falling) does not.
            # A running claim is trusted while the host granted this guest a start, or its
            # admitted or completed count rose above its high-water mark in the current collector
            # session, within GUEST_RUNNING_TRUST_SECONDS. A new session, a falling count, or
            # none running then the same claim again renews nothing.
            high = self.remote_high.get(path)
            counts = (sample["admitted"], sample["completed"])
            if high is None or high[0] != sample["since"]:
                self.remote_high[path] = (sample["since"], *counts)
            else:
                if any(n > h for n, h in zip(counts, high[1:])):
                    self.remote_progress_at[path] = time.monotonic()
                self.remote_high[path] = (high[0], *(max(n, h) for n, h in zip(counts, high[1:])))
            self.remote_progress_at.setdefault(path, time.monotonic())
            if prior.get("since") != sample["since"]:
                self.archive_statistics(path)
            self.remote_statistics[path] = sample
            self.remote_statistics_times[path] = time.time()
        except Exception:
            pass


def legacy_compilers(known):
    counts = dict(waiting=0, running=0, _pids=[])
    for p in Path("/proc").iterdir():
        if not p.name.isdigit() or int(p.name) in known:
            continue
        try:
            if p.stat().st_uid != os.getuid():
                continue
            if "tauceti-fleet-workers.slice" not in (p / "cgroup").read_text():
                continue
            name = (p / "comm").read_text(errors="replace").strip()
            if name == "lean":
                with (p / "cmdline").open("rb") as stream:
                    args = stream.read(2048).split(b"\0")
                # The language server and its per-file workers are not compilers, and an
                # unreaped zombie (empty command line) holds no memory.
                if any(args) and b"--server" not in args and b"--worker" not in args:
                    counts["running"] += 1
                continue
            if not name.startswith("python"):
                continue
            with (p / "cmdline").open("rb") as stream:
                args = stream.read(2048).split(b"\0", 3)
            if (
                len(args) > 1
                and b"python" in args[0]
                and Path(os.fsdecode(args[1])).name in ("lean", "lean-real", "tauceti-lean")
                and (p / "wchan").read_text().strip() == "hrtimer_nanosleep"
            ):
                counts["waiting"] += 1
                counts["_pids"].append(int(p.name))
        except OSError:
            pass
    return counts


def main():
    stopping = False

    def stop(*_):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    publisher = Publisher()
    try:
        while not stopping:
            time.sleep(0.1)
            try:
                publisher.step()
            except (OSError, ValueError, KeyError) as error:
                # Old snapshots expire at the receiver. Never keep advertising
                # spare capacity after host measurement fails.
                print(f"tauceti-host-pressure: {error}", flush=True)
    finally:
        publisher.close()


if __name__ == "__main__":
    main()
