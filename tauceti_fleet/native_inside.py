"""Standalone trusted bootstrap inside a native runner's private namespace."""

import json
import os
import secrets
import socket
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

LINK = Path("/fleet-link")
WORK = Path("/opt/actions-runner/_work")
SHARED_TREE = Path("/opt/tauceti-shared-tree")
SHARED_TREE_WAIT = 30
# The longest the host may hold a job's start for a shared-tree entry being built
# (ci_tree.HOLD_SECONDS_MAX); a hold answer asking for more is cut to this.
SHARED_TREE_HOLD_MAX = 3600
# Must admit a from-source build of the whole library, not just a cache-backed PR
# build: the nightly verification packs every output into a workspace-local Lake
# cache as well. A 56 GiB budget stopped that build at 97% of its jobs while
# cache-backed PR builds already peaked at 43 GiB. Host free space and inodes stay
# checked separately every two seconds.
DISK_BUDGET_GIB = 128
# A priority-only PR guest's budget, chosen by the host at launch (never by guest input) and
# passed to this bootstrap as TAUCETI_NATIVE_DISK_BUDGET_GIB, which the runner's environment omits. A cold build after a Mathlib bump
# (159,599 Lake jobs) reached 127.8 GiB at about 92% of its jobs on 26 Dec 2026, so such builds
# run with the priority label, and its guests get room for the whole build.
PRIORITY_DISK_BUDGET_GIB = 192
DISK_BUDGETS_GIB = (DISK_BUDGET_GIB, PRIORITY_DISK_BUDGET_GIB)
# Full roots contain tens of thousands of cache artifacts. A healthy populated
# runner already takes ~6s to scan; a 10s wall deadline fails under ordinary I/O
# contention. A 120 GiB root took 80 to 118 s at host load 220 to 450 and three
# 120 s timeouts retired a cold build (26 Dec 2026). Each scan starts 300 s
# after the previous one started, and the two-second poll enforces the deadline, so a scan
# killed at 180 s usually leaves about two minutes before the next one (less if a
# poll is delayed); scans never overlap.
# Space/inode headroom remains checked every two seconds below.
DISK_SCAN_INTERVAL = 300
DISK_SCAN_TIMEOUT = 180
DISK_SCAN_FAILURES = 3


def atomic(path, value):
    temporary = path.with_suffix('.next')
    temporary.write_text(json.dumps(value) + '\n')
    temporary.replace(path)


def hook(kind):
    # Preserve the terminal event before optional diagnostics. The controller can
    # recover this identity even if it was restarting when the unit exited.
    with (LINK / "events.jsonl").open("a") as stream:
        stream.write(json.dumps(dict(kind=kind, run_id=os.environ.get("GITHUB_RUN_ID"), at=time.time())) + '\n')
        stream.flush()
        os.fsync(stream.fileno())
    if kind == "ci_started":
        try:
            refresh_shared_tree()
        except Exception as error:  # noqa: BLE001 - the tree is an optimisation; never fail the job
            print(f"Shared CI tree: refresh failed ({type(error).__name__}); keeping the guest's entry")
    workspace = os.environ.get("GITHUB_WORKSPACE")
    if kind == "ci_completed" and workspace:
        source = Path(workspace) / "pr/.lake/telemetry"
        destination = LINK / "telemetry"
        for name in ("phases.tsv", "lake-build.log", "ci-host-resources.json"):
            try:
                fd = os.open(source / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                with os.fdopen(fd, "rb") as incoming:
                    if not stat.S_ISREG(os.fstat(incoming.fileno()).st_mode):
                        continue
                    content = incoming.read(8 * 1024**2)
                with (destination / name).open("wb") as outgoing:
                    outgoing.write(content)
            except OSError:
                pass


def refresh_shared_tree(wait=SHARED_TREE_WAIT):
    """Ask the host to bind the newest shared-tree entry, if newer than the guest's, and wait.

    The guest's entry was leased when it was staged, perhaps long before this job; this runs
    before any step reads the tree. Without an answer the job keeps the entry it has. While the
    builder makes a newer entry, the host may answer `hold`: the job acknowledges it and waits for
    the final answer until the host's `bind_by_monotonic`, after which the host never binds, and
    `wait` more seconds.
    """
    if not SHARED_TREE.is_dir():
        return None
    request = secrets.token_hex(8)
    deadline = time.monotonic() + wait
    # The host never binds after deadline_monotonic: host and guest share CLOCK_MONOTONIC.
    with (LINK / "events.jsonl").open("a") as stream:
        stream.write(json.dumps(dict(kind="shared_tree_refresh", request=request, at=time.time(),
                                     deadline_monotonic=deadline)) + '\n')
        stream.flush()
    held = False
    while time.monotonic() < deadline:
        try:
            answer = json.loads((LINK / f"shared-tree-lease-{request}.json").read_text())
        except (OSError, ValueError):
            answer = None
        if isinstance(answer, dict) and answer.get("request") == request and answer.get("hold"):
            if not held:
                held = True
                # Host and guest share CLOCK_MONOTONIC: one kernel, no time namespace.
                bind_by = answer.get("bind_by_monotonic")
                remaining = bind_by - time.monotonic() if isinstance(bind_by, (int, float)) else 0
                remaining = max(0, min(remaining, SHARED_TREE_HOLD_MAX))
                deadline = max(deadline, time.monotonic() + remaining + wait)
                # The host binds after a hold only once it reads this, so a guest that had stopped
                # waiting is never bound under a running job. events.jsonl is the one control-link
                # file the runner user may write.
                with (LINK / "events.jsonl").open("a") as stream:
                    stream.write(json.dumps(dict(kind="shared_tree_hold_ack", request=request, at=time.time())) + '\n')
                    stream.flush()
                print(f"Shared CI tree: a newer entry is being built; holding this job up to {remaining / 60:.0f} minutes "
                      f"for it ({answer.get('stale_jobs')} jobs already run on an older entry, limit {answer.get('limit')})",
                      flush=True)
        elif isinstance(answer, dict) and answer.get("request") == request:
            if answer.get("refreshed"):
                print(f"Shared CI tree: now entry {answer.get('entry')} (was {answer.get('previous')})")
            else:
                print(f"Shared CI tree: kept entry {answer.get('entry')} ({answer.get('reason')})")
            return answer
        time.sleep(1 if held else .2)
    print("Shared CI tree: no answer from the host; keeping the guest's entry")
    return None


def pressure():
    import tauceti_lean_guest as g
    g.SOCKET.unlink(missing_ok=True)
    broker = g.Broker()
    try:
        broker.statistics = g.lean_statistics.Collector('/usr/local/share/tauceti/lean-statistics.sock')
        broker.statistics.listen()
    except Exception:
        broker.statistics = None
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(str(g.SOCKET))
        g.SOCKET.chmod(0o666)
        listener.listen(256)
        broker.run(int(os.environ['TAUCETI_NATIVE_PRESSURE_FD']), listener)


def disk_budget_gib(environment=None):
    """The host's budget for this instance; anything but a known value is the ordinary one."""
    value = (os.environ if environment is None else environment).get('TAUCETI_NATIVE_DISK_BUDGET_GIB', '')
    return int(value) if value in {str(budget) for budget in DISK_BUDGETS_GIB} else DISK_BUDGET_GIB


class DiskUsage:
    """One bounded scan at a time; polling never blocks cheap resource checks."""
    def __init__(self, budget_gib=DISK_BUDGET_GIB):
        self.budget_bytes = budget_gib * 1024**3
        self.child = None
        self.lock = threading.Lock()
        self.next_scan = 0
        self.started = None
        self.allocated = None
        self.measured_at = None
        self.error = None
        self.failures = 0
        self.scan_seconds = None
        # Scans accepted although du met vanishing or unreadable files (exit 1): in total, and
        # in a row. A long streak can mean a subtree du never reads, hidden from the budget.
        self.partial_scans = 0
        self.partial_streak = 0

    def failed(self, error):
        # Keep the last verified measurement and its original timestamp. The
        # error/failure fields expose staleness; repeated failures still retire
        # the runner, and host free-space checks do not depend on this scan.
        self.error = error
        self.failures += 1

    def poll(self):
        now = time.monotonic()
        with self.lock:
            if self.child is not None:
                code = self.child.poll()
                if code is not None or now - self.started >= DISK_SCAN_TIMEOUT:
                    self.scan_seconds = max(0, now - self.started)
                    if code is None:
                        self.child.kill()
                    stdout, _ = self.child.communicate(timeout=1)
                    self.child = None
                    try:
                        # GNU du exits 1 when a file vanishes or cannot be read mid-scan, but
                        # still prints the total of everything else. A busy Lake build (a stock
                        # cache restore, doc-gen4) makes that constant, and three such scans in
                        # a row retired runners mid-job (24 Nov 2026). Accept that total; any
                        # other status, or no total, is still a failure.
                        if code is None:
                            raise ValueError("disk usage scan timed out")
                        if code not in (0, 1) or not (stdout or "").strip():
                            raise ValueError("disk usage scan failed")
                        allocated = int(stdout.split()[0])
                        if allocated < 0:
                            raise ValueError("invalid disk usage")
                        self.allocated, self.measured_at = allocated, time.time()
                        self.error, self.failures = None, 0
                        if code == 1:
                            self.partial_scans += 1
                            self.partial_streak += 1
                        else:
                            self.partial_streak = 0
                    except (ValueError, IndexError) as error:
                        self.failed(str(error))
            if self.child is None and now >= self.next_scan:
                self.next_scan = now + DISK_SCAN_INTERVAL
                self.started = now
                try:
                    self.child = subprocess.Popen(
                        # The shared tree is a read-only bind of the host filesystem, so -x
                        # alone would count the pool's bytes against this instance.
                        ['/usr/bin/du', '-sx', '--block-size=1', '--exclude=/fleet-link',
                         '--exclude=/opt/tauceti-shared-tree', '/'],
                        # A busy workspace can produce many disappearing-file
                        # diagnostics. Never leave an unread stderr pipe that
                        # can block du before it emits its one-line summary.
                        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
                except OSError as error:
                    self.failed(str(error))

    def snapshot(self):
        return dict(disk_allocated=self.allocated, disk_measured_at=self.measured_at,
                    disk_measurement_age=None if self.measured_at is None else max(0, time.time() - self.measured_at),
                    disk_scan_running=self.child is not None, disk_scan_error=self.error,
                    disk_scan_failures=self.failures, disk_scan_seconds=self.scan_seconds,
                    disk_scan_partial_total=self.partial_scans, disk_scan_partial_streak=self.partial_streak,
                    disk_scan_timeout_seconds=DISK_SCAN_TIMEOUT, disk_scan_interval_seconds=DISK_SCAN_INTERVAL,
                    disk_budget_bytes=self.budget_bytes)

    def close(self):
        with self.lock:
            if self.child is not None:
                self.child.kill()
                self.child.communicate(timeout=1)
                self.child = None


def progress(stop, usage):
    try:
        measure_progress(stop, usage)
    except Exception:
        # A failed monitor cannot silently disable resource bounds.
        stop.set()
    finally:
        usage.close()


def measure_progress(stop, usage):
    while not stop.wait(2):
        disk = os.statvfs('/')
        usage.poll()
        value = dict(at=time.time(), workspace_storage="disk", host_disk_available=disk.f_bavail * disk.f_frsize,
                     host_disk_available_inodes=disk.f_favail, phases=None, **usage.snapshot())
        for file in WORK.glob('*/*/pr/.lake/telemetry/phases.tsv'):
            try:
                fd = os.open(file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                with os.fdopen(fd, 'rb') as incoming:
                    if stat.S_ISREG(os.fstat(incoming.fileno()).st_mode):
                        value['phases'] = incoming.read(4096).decode(errors='replace')
            except OSError:
                pass
        atomic(LINK / 'native-progress.json', value)
        reason = None
        if value['host_disk_available'] < 8 * 1024**3:
            reason = 'host disk headroom'
        elif disk.f_favail == 0:
            reason = 'host inode exhaustion'
        elif usage.allocated is not None and usage.allocated > usage.budget_bytes:
            reason = 'native disk budget'
        elif usage.failures >= DISK_SCAN_FAILURES:
            reason = 'disk usage monitor unavailable'
        if reason:
            atomic(LINK / 'native-resource-error.json', dict(at=time.time(), reason=reason, **usage.snapshot()))
            stop.set()


def boot():
    os.chmod('/', 0o755)
    os.chmod(LINK, 0o755)
    os.chmod('/home/runner', 0o755)
    os.chmod('/tmp', 0o1777)
    os.chmod('/usr/bin/sudo', 0o4755)
    os.chown(WORK, 1000, 1000)
    (LINK / 'events.jsonl').touch()
    os.chown(LINK / 'events.jsonl', 1000, 1000)
    (LINK / 'telemetry').mkdir(exist_ok=True)
    os.chown(LINK / 'telemetry', 1000, 1000)
    # The host stages the Lean startup file only for slots that run the Lean gate
    # (not infra); without it, jobs see neither the gate's environment nor its marker.
    gated = Path('/opt/tauceti-lean-env').exists()
    Path('/usr/local/share/tauceti').mkdir(parents=True, exist_ok=True)
    if gated:
        Path('/usr/local/share/tauceti/host-pressure.required').touch()
    for name, kind in (('start','ci_started'), ('complete','ci_completed')):
        target = Path('/opt/hook-'+name+'.sh')
        target.write_text('#!/bin/bash\nexec /usr/bin/python3 /usr/local/bin/tauceti_native_inside.py '+kind+'\n')
        target.chmod(0o755)
    envfile = Path('/opt/actions-runner/.env')
    lean = ('LAKE_OVERRIDE_LEAN=true\nLEAN=/usr/local/bin/tauceti-lean\n'
            'TAUCETI_LEAN_WRAPPER=/usr/local/bin/tauceti-lean\nBASH_ENV=/opt/tauceti-lean-env\n')
    # The infra image adds its own runner settings (its tool cache location).
    extra = Path('/opt/tauceti-runner.env')
    envfile.write_text('ACTIONS_RUNNER_HOOK_JOB_STARTED=/opt/hook-start.sh\n'
                       'ACTIONS_RUNNER_HOOK_JOB_COMPLETED=/opt/hook-complete.sh\n'
                       + (lean if gated else '') + (extra.read_text() if extra.is_file() else ''))
    os.chown(envfile, 1000, 1000)
    pressure_fd = int(os.environ['TAUCETI_NATIVE_PRESSURE_FD'])
    receiver = subprocess.Popen([sys.executable, __file__, 'pressure-loop'], pass_fds=(pressure_fd,))
    stop = threading.Event()
    usage = DiskUsage(disk_budget_gib())
    sampler = threading.Thread(target=progress, args=(stop, usage), daemon=True)
    sampler.start()
    try:
        jit = (LINK / 'jit').read_text()
        (LINK / 'jit').unlink()
        # Runner CommandSettings consumes and removes this input. Keep JIT
        # credentials out of the host's world-readable process command lines.
        environment = dict(os.environ, HOME='/home/runner', ACTIONS_RUNNER_INPUT_JITCONFIG=jit)
        environment.pop('TAUCETI_NATIVE_PRESSURE_FD', None)
        environment.pop('TAUCETI_NATIVE_DISK_BUDGET_GIB', None)
        runner = subprocess.Popen(['/usr/sbin/runuser', '-u', 'runner', '--', './run.sh'],
                                  cwd='/opt/actions-runner', env=environment)
        while runner.poll() is None:
            # This bootstrap is namespace PID 1. Reap adopted children without
            # stealing the two Popen objects' own exit statuses.
            with usage.lock:
                children = Path(f'/proc/self/task/{os.getpid()}/children').read_text().split()
                owned = {runner.pid, receiver.pid}
                if usage.child is not None:
                    owned.add(usage.child.pid)
                for child in children:
                    if int(child) not in owned:
                        try:
                            os.waitpid(int(child), os.WNOHANG)
                        except ChildProcessError:
                            pass
            if stop.is_set() or (LINK / 'native-resource-error.json').exists():
                runner.terminate()
                raise RuntimeError('Native resource bound reached; retire as infrastructure failure')
            if receiver.poll() is not None:
                runner.terminate()
                raise RuntimeError('Native pressure receiver exited; retire this instance as infrastructure failure')
            time.sleep(.5)
        return runner.wait()
    finally:
        stop.set()
        sampler.join(timeout=3)
        receiver.terminate()
        receiver.wait(timeout=5)
        try:
            with (LINK / 'telemetry/runner-diagnostic.log').open('wb') as destination:
                for path in sorted(Path('/opt/actions-runner/_diag').glob('*.log'))[-4:]:
                    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                    with os.fdopen(fd, 'rb') as stream:
                        if stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                            stream.seek(max(0, os.fstat(stream.fileno()).st_size - 256 * 1024))
                            destination.write(stream.read(256 * 1024))
        except OSError:
            pass


if __name__ == '__main__':
    action = sys.argv[1] if len(sys.argv) > 1 else 'boot'
    if action == 'pressure':
        pressure()
    elif action == 'pressure-loop':
        while True:
            subprocess.run([sys.executable, __file__, 'pressure'], check=False,
                           pass_fds=(int(os.environ['TAUCETI_NATIVE_PRESSURE_FD']),))
            time.sleep(2)
    elif action in ('ci_started','ci_completed'):
        hook(action)
    elif action == 'shared-tree-refresh':
        refresh_shared_tree()
    else:
        raise SystemExit(boot())
