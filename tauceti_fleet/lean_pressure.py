#!/usr/bin/env python3
"""Wait for spare RAM/CPU before execing Lean. Standalone, also bundled by TauCetiFleet."""

from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import random
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

# Measured on 2026-11-03: all 23,622 TauCeti files at 10418ac7ac, Lean 4.36.0-rc2.
# Worst: RepresentationTheory/CharacterTable/Dixon/ClassData/Alternating/Five.lean.
# See docs/evidence/lean-peak-rss-2026-11-03.json for the full measurement.
WORST_FILE_RSS_BYTES = 9_431_461_888
MEMORY_FLOOR_PERCENT = 60
CPU_LIMIT_PERCENT = 90
MARKER = ".tauceti-lean.json"
HOST_PRESSURE = Path("/usr/local/share/tauceti/host-pressure.json")
HOST_REQUIRED = Path("/usr/local/share/tauceti/host-pressure.required")
MAX_SAMPLE_AGE = 10
ADMISSION_SOCKET = Path("/usr/local/share/tauceti/admission.sock")
# A held compiler has not reached the watchdog's timeout, so these bound the wait itself.
# Without a fresh host signal or a reachable admission broker (host publisher, serial link or
# guest receiver down), fall back to the guest-local one-worst-file check after this long.
SIGNAL_GRACE_SECONDS = 300
# After this long, start whenever the local one-worst-file check passes, whatever the shared
# margins, CPU use or admission queue say. The watchdog bounds the compile itself (3000 s).
MAX_WAIT_SECONDS = 3000
# How often a held compiler reports itself in the build log.
NOTICE_SECONDS = 300
# Starts that bypass the host's checks are spaced per guest, so earlier ones show in free RAM.
FALLBACK_SPACING_SECONDS = 30
_clock = time.monotonic  # The wait's own clock, independent of sample timestamps.
_TRACE = None


class Trace:
    """Optional inherited socket; accounting never changes compiler process semantics."""

    def __init__(self):
        self.client = None
        try:
            path = (
                Path("/usr/local/share/tauceti/lean-statistics.sock")
                if HOST_REQUIRED.exists()
                else Path("/run/user") / str(os.getuid()) / "tauceti-lean-statistics.sock"
            )
            if path.exists():
                client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                client.settimeout(0.01)
                client.connect(str(path))
                client.set_inheritable(True)
                self.client = client
        except Exception:
            if "client" in locals():
                try:
                    client.close()
                except Exception:
                    pass

    def event(self, phase):
        if self.client:
            try:
                self.client.sendall(f"{phase}:{time.monotonic():.6f}\n".encode())
            except Exception:
                try:
                    self.client.close()
                except Exception:
                    pass
                self.client = None


def pause(seconds, reason):
    if _TRACE:
        _TRACE.event(reason)
    try:
        time.sleep(seconds)
    finally:
        if _TRACE:
            _TRACE.event("prepare")


def host_pressure(*, include_priority=False, include_memory_policy=False):
    """None means host measurements are unavailable, never permission to start."""
    try:
        value = json.loads(HOST_PRESSURE.read_text())
        age = time.monotonic() - value["received_monotonic"]
        source_age = time.time() - value["at"]
        cpu = value.get("observed_cpu_percent", value["cpu_percent"])
        total = value["memory_total"]
        available = value.get("measured_memory_available", value.get("observed_memory_available", value["memory_available"]))
        if (
            value.get("version") != 1
            or not 0 <= age <= MAX_SAMPLE_AGE
            or not -2 <= source_age <= MAX_SAMPLE_AGE
            or any(type(x) not in (int, float) or not math.isfinite(x) for x in (cpu, total, available))
            or not 0 <= cpu <= 100
            or not 0 <= available <= total
            or total <= 0
        ):
            return None
        result = (cpu, total, available)
        staging = value.get("priority") == "staging"
        if include_memory_policy:
            # The host may give ordinary CI staging's one-file margin while worker rounds are paused.
            one_file = staging or value.get("memory_margin") == "one_file"
            return (*result, staging, staging and value.get("memory_admission") == "unrestricted", one_file)
        return (*result, staging) if include_priority else result
    except (OSError, ValueError, TypeError, KeyError):
        return None


def capacity_available():
    """Staging skips RAM admission; other CI retains host and guest guards."""
    if HOST_REQUIRED.exists():
        sample = host_pressure(include_memory_policy=True)
        if sample is None:
            return False
        cpu, total, available, staging, unrestricted_memory, one_file = sample
        if unrestricted_memory:
            return True
        # A guest's percentage usage is unrelated to spare host capacity. This
        # guard only protects a genuinely exhausted guest/cgroup, e.g. an old
        # guest during rollout, rather than imposing a second utilization cap.
        if memory()[1] < WORST_FILE_RSS_BYTES:
            return False
        return (staging or cpu <= CPU_LIMIT_PERCENT) and 100 * (1 - available / total) <= memory_limit(total, staging=one_file)
    return None


def memory(relative=None):
    """Available host RAM, bounded by enclosing cgroups' reclaimable headroom.

    Measures this process's cgroup unless ``relative`` names another cgroup path.
    """
    fields = {
        k: int(v.split()[0]) * 1024
        for k, v in (line.split(":", 1) for line in Path("/proc/meminfo").read_text().splitlines())
    }
    total, available = fields["MemTotal"], fields["MemAvailable"]
    if relative is None:
        relative = next(
            (line[3:] for line in Path("/proc/self/cgroup").read_text().splitlines() if line.startswith("0::")), None
        )
    if relative is None:
        return total, available
    root = Path("/sys/fs/cgroup")
    # Native offline sandboxes already expose /usr read-only. Their supervisor
    # publishes the same cgroup counters there without exposing writable host
    # cgroups. Preserve the existing one-file absolute OOM guard and policy.
    native = Path("/usr/local/share/tauceti/native-memory")
    if (native / "memory.max").is_file():
        root = native
    group = root / relative.lstrip("/")
    while group.is_relative_to(root):
        # memory.high triggers reclaim/throttling; it is not a capacity cap.
        # Treating a dynamic soft threshold as total RAM can make every wrapper
        # wait while spare host memory sits unused. Keep all hard ancestor caps.
        maximum = group / "memory.max"
        if maximum.exists() and (value := maximum.read_text().strip()) != "max":
            limit = int(value)
            stats = dict(line.split() for line in (group / "memory.stat").read_text().splitlines())
            # Active clean file pages are reclaimable too. Counting them as
            # permanently used could stall every waiter on a warm artifact cache
            # until a new allocation triggers reclaim, which none would start.
            reclaimable = max(
                0,
                int(stats["file"])
                - int(stats.get("shmem", 0))
                - int(stats.get("file_dirty", 0))
                - int(stats.get("file_writeback", 0)),
            )
            used = int((group / "memory.current").read_text()) - reclaimable
            total, available = min(total, limit), min(available, max(0, limit - used))
        group = group.parent
    if total <= 0:
        raise ValueError("memory capacity is unavailable")
    return total, min(total, available)


def memory_limit(total, *, staging=False):
    if WORST_FILE_RSS_BYTES <= 0:
        raise ValueError("worst-file RSS measurement has not been installed")
    # Round down and leave an extra percentage point: strictly more than two files.
    return max(MEMORY_FLOOR_PERCENT, math.floor(100 - (100 if staging else 200) * WORST_FILE_RSS_BYTES / total) - 1)


def cpu_sample():
    # guest/guest_nice are already included in user/nice. Do not count them twice.
    values = [int(v) for v in Path("/proc/stat").read_text().splitlines()[0].split()[1:9]]
    return sum(values), values[3] + values[4]


def cpu_percent(before, after):
    elapsed = after[0] - before[0]
    if elapsed <= 0:
        raise ValueError("CPU counters did not advance")
    return max(0, min(100, 100 * (1 - (after[1] - before[1]) / elapsed)))


def cpu_usage():
    """CPU use from counters shared between invocations, or None without a usable history.

    None means the caller must sample for itself: a missing, stale or unreadable history
    never admits a compiler as if the host were idle.
    """
    try:
        base = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "lean-throttle"
        base.mkdir(parents=True, exist_ok=True)
        with (base / "cpu.json").open("a+") as cache:
            fcntl.flock(cache, fcntl.LOCK_EX)
            now = time.monotonic()
            current = cpu_sample()
            percent = None
            cache.seek(0)
            try:
                saved = json.loads(cache.read(4096))
                age = now - saved["at"]
                previous = saved["sample"]
                known = saved["percent"]
                valid = (
                    0 <= age <= 10
                    and len(previous) == 2
                    and all(type(x) is int and x >= 0 for x in previous)
                    and current[0] >= previous[0]
                    and current[1] >= previous[1]
                    and (known is None or (type(known) in (int, float) and 0 <= known <= 100))
                )
                if valid and age < 0.25:
                    # Too short an interval to measure; reuse a measured value, never a bare baseline.
                    return known
                if valid and current[0] > previous[0]:
                    percent = cpu_percent(previous, current)
            except (ValueError, TypeError, KeyError):
                pass
            cache.seek(0)
            cache.truncate()
            json.dump(dict(at=now, sample=current, percent=percent), cache)
            return percent
    except OSError:
        return None


def notice(message, *, warning=False):
    """Write one line to the build log, never into the compiler's own captured output.

    Lake captures a compiler's stderr, shows it only when the job ends, and `lake build --iofail`
    fails the job on it. Write to Lake's own stderr instead, so the line appears while the
    compiler is still held and changes no job's result. Only pipes and terminals are written:
    a regular file keeps Lake's own offset, so Lake would overwrite the line. A full pipe drops
    the line rather than blocking. Outside Lake, stay silent.
    """
    text = "tauceti-lean: " + message
    if warning:
        text = "::warning::" + text.replace("%", "%25")
    line = (text.replace("\r", " ").replace("\n", " ") + "\n").encode()
    try:
        parent = os.getppid()
        if Path(f"/proc/{parent}/comm").read_text().strip() != "lake":
            return
        fd = os.open(f"/proc/{parent}/fd/2", os.O_WRONLY | os.O_APPEND | os.O_NONBLOCK | os.O_CLOEXEC)
        try:
            mode = os.fstat(fd).st_mode
            if stat.S_ISFIFO(mode) or stat.S_ISCHR(mode):
                os.write(fd, line)
        finally:
            os.close(fd)
    except (OSError, ValueError):
        pass


def admission_granted():
    """True when the broker grants a start, False when it does not, None when it is unreachable."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            if _TRACE:
                _TRACE.event("admission")
            client.settimeout(30)
            try:
                client.connect(str(ADMISSION_SOCKET))
            except OSError:
                return None
            return client.recv(1) == b"1"
    except OSError:
        return False
    finally:
        if _TRACE:
            _TRACE.event("prepare")


def fallback_slot():
    """Claim this guest's next start that bypasses the host's checks, at most one per spacing."""
    try:
        base = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "lean-throttle"
        base.mkdir(parents=True, exist_ok=True)
        with (base / "fallback.json").open("a+") as record:
            fcntl.flock(record, fcntl.LOCK_EX)
            now = _clock()
            record.seek(0)
            try:
                last = float(json.loads(record.read(4096))["at"])
            except (ValueError, TypeError, KeyError):
                last = None
            if last is not None and 0 <= now - last < FALLBACK_SPACING_SECONDS:
                return False
            record.seek(0)
            record.truncate()
            json.dump(dict(at=now), record)
            return True
    except OSError:
        # No shared record (read-only cache): the RAM checks still apply to each start.
        return True


def may_start_unchecked(sample):
    """The absolute RAM guards that still hold a start once the host's checks are bypassed.

    Local RAM must hold one measured worst file, and so must the host's while its signal is
    fresh. Starts are spaced per guest so a batch of waiters does not start at once.
    """
    if memory()[1] < WORST_FILE_RSS_BYTES:
        return False
    if sample is not None and sample[2] < WORST_FILE_RSS_BYTES:
        return False
    return fallback_slot()


def wait_for_capacity(label="Lean"):
    waiting = False
    # Successful compiler output is a build failure under `lake build --iofail`.
    debug = os.environ.get("TAUCETI_LEAN_PRESSURE_DEBUG") == "1"
    started = _clock()
    signal_seen = started  # Last fresh host pressure sample.
    broker_failing = None  # Start of the current run of failed broker connections.
    noticed = started
    while True:
        now = _clock()
        held = now - started
        guarded = HOST_REQUIRED.exists()
        if held >= MAX_WAIT_SECONDS and may_start_unchecked(host_pressure() if guarded else None):
            # Margins and fairness may starve a start indefinitely; real exhaustion still holds it.
            notice(f"{label}: starting after {held:.0f} s held by the Lean pressure check", warning=True)
            return
        if waiting and now - noticed >= NOTICE_SECONDS:
            noticed = now
            notice(f"{label}: held {held:.0f} s waiting for host capacity (starts anyway after {MAX_WAIT_SECONDS} s)")
        host_ready = capacity_available()
        if host_ready is not None:
            sample = host_pressure(include_priority=True)
            if sample is not None:
                signal_seen = _clock()
            if host_ready:
                broker = admission_granted()
                if broker is None:
                    broker_failing = _clock() if broker_failing is None else broker_failing
                else:
                    broker_failing = None
                if broker and capacity_available():
                    return
            # A missing host signal or broker is an outage, not pressure. A probe skipped for
            # real pressure leaves the broker's state as it was.
            now = _clock()
            outage = (
                ("host pressure signal", signal_seen)
                if now - signal_seen >= SIGNAL_GRACE_SECONDS
                else ("admission broker", broker_failing)
                if broker_failing is not None and now - broker_failing >= SIGNAL_GRACE_SECONDS
                else None
            )
            if outage and may_start_unchecked(sample):
                notice(
                    f"{label}: {outage[0]} unavailable for {now - outage[1]:.0f} s; starting on local RAM checks",
                    warning=True,
                )
                return
            if not waiting and debug:
                print(
                    "tauceti-lean: waiting for fresh host capacity or guest RAM headroom", file=sys.stderr, flush=True
                )
            waiting = True
            reason = (
                "signal"
                if sample is None
                else "cpu"
                if sample[0] > CPU_LIMIT_PERCENT and not sample[3]
                else "ram"
                if not host_ready
                else "admission"
            )
            pause(random.uniform(1, 5), reason)
            continue
        cpu = cpu_usage()
        if cpu is None:
            before = cpu_sample()
            pause(random.uniform(0.2, 0.5), "probe")
            cpu = cpu_percent(before, cpu_sample())
        total, available = memory()
        used = 100 * (1 - available / total)
        limit = memory_limit(total)
        if cpu <= CPU_LIMIT_PERCENT and used <= limit:
            if waiting and debug:
                print("tauceti-lean: capacity available; starting Lean", file=sys.stderr, flush=True)
            return
        if not waiting and debug:
            print(
                f"tauceti-lean: waiting (CPU {cpu:.1f}% / {CPU_LIMIT_PERCENT}%, "
                f"memory {used:.1f}% / {limit}%); retrying with random 1–5s sleeps",
                file=sys.stderr,
                flush=True,
            )
        waiting = True
        pause(
            random.uniform(1, 5),
            "cpu+ram" if cpu > CPU_LIMIT_PERCENT and used > limit else "cpu" if cpu > CPU_LIMIT_PERCENT else "ram",
        )


def is_wrapper(binary):
    with Path(binary).open("rb") as stream:
        header = stream.read(4096)
    # Stable across docstring, shebang, and implementation changes. Also matches
    # the first deployed revision, which had no dedicated magic comment.
    return header.startswith(b"#!") and b'MARKER = ".tauceti-lean.json"' in header


def unwrapped(binary):
    binary = Path(binary).resolve()
    seen = set()
    while is_wrapper(binary):
        if binary in seen:
            raise ValueError(f"compiler wrapper cycle: {binary}")
        seen.add(binary)
        marker = binary.parent.parent / MARKER
        if not marker.is_file():
            raise ValueError(f"wrapped compiler has no saved original: {binary}")
        binary = Path(json.loads(marker.read_text())["lean"]).resolve()
    return binary


def real_lean():
    # An overlay invocation knows its real compiler even after `lake env` adds its
    # bin directory to PATH. Never ask that PATH's `lean` and recurse into ourselves.
    marker = Path(sys.argv[0]).resolve().parent.parent / MARKER
    if marker.is_file():
        return unwrapped(Path(json.loads(marker.read_text())["lean"]))
    # An explicitly selected Lake binary defines its compiler even when the
    # working directory nominates a different toolchain.
    try:
        parent = Path(f"/proc/{os.getppid()}/exe").resolve(strict=True)
        if parent.name == "lake" and (parent.parent / "lean").is_file():
            return unwrapped(parent.parent / "lean")
    except OSError:
        pass
    clean = dict(os.environ)
    clean.pop("LEAN_SYSROOT", None)
    if elan := shutil.which("elan"):
        result = subprocess.run([elan, "which", "lean"], env=clean, text=True, capture_output=True, check=True)
        binary = result.stdout.strip()
    else:
        binary = None
        source = Path(__file__).read_bytes()
        for directory in os.get_exec_path():
            candidate = Path(directory) / "lean"
            if not candidate.is_file() or not os.access(candidate, os.X_OK):
                continue
            marker = candidate.resolve().parent.parent / MARKER
            if marker.is_file():
                return unwrapped(Path(json.loads(marker.read_text())["lean"]))
            # The `lean` PATH alias may be a wheel-materialized copy of this
            # helper rather than a symlink. Skip both forms without recursion.
            if candidate.stat().st_size == len(source) and candidate.read_bytes() == source:
                continue
            binary = str(candidate)
            break
    if not binary or Path(binary).resolve() == Path(__file__).resolve():
        raise ValueError("cannot find the real Lean compiler (install elan or put Lean on PATH)")
    binary = Path(binary).resolve()
    return unwrapped(binary)


def install_watchdog(binary):
    """Wait before the watchdog's timeout, bounded by MAX_WAIT_SECONDS; never replace the official compiler."""
    binary = Path(binary).absolute()
    if binary.name != "lean-real":
        raise ValueError("expected the watchdog's bin/lean-real symlink")
    root = binary.parent.parent
    source = Path(__file__).read_bytes()
    with (root / ".tauceti-lean.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        command = binary.parent / "lean"
        if is_wrapper(command):
            (root / ".tauceti-lean-ready").touch()
            return
        if not binary.is_symlink():
            raise ValueError("expected an unmodified watchdog compiler symlink")
        real = command.with_name("lean-watchdog")
        shutil.copyfile(command, real)
        real.chmod(0o755)
        fd, temporary = tempfile.mkstemp(dir=root)
        with os.fdopen(fd, "w") as stream:
            json.dump(dict(lean=str(real)), stream)
        os.replace(temporary, root / MARKER)
        fd, temporary = tempfile.mkstemp(dir=command.parent)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(source)
            os.chmod(temporary, 0o755)
            os.replace(temporary, command)
            (root / ".tauceti-lean-ready").touch()
        finally:
            Path(temporary).unlink(missing_ok=True)


def overlay(lean):
    """Lake invokes <prefix>/bin/lean, so LEAN alone cannot wrap compilation."""
    source = Path(__file__).resolve()
    lean = unwrapped(lean)
    # Include the helper identity so upgrades never redirect another running build.
    info = lean.stat()
    identity = f"{lean}:{info.st_ino}:{info.st_mtime_ns}"
    key = hashlib.sha256(identity.encode() + source.read_bytes()).hexdigest()[:24]
    base = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "tauceti/lean-pressure"
    target = base / key
    if target.is_dir():
        return target
    base.mkdir(parents=True, exist_ok=True)
    with (base / "setup.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not target.exists():
            with tempfile.TemporaryDirectory(dir=base) as temporary:
                work = Path(temporary) / "toolchain"
                work.mkdir()
                original = lean.parent.parent
                for path in original.iterdir():
                    if path.name not in {"bin", MARKER, ".tauceti-lean.lock"}:
                        (work / path.name).symlink_to(path, target_is_directory=path.is_dir())
                (work / "bin").mkdir()
                for path in lean.parent.iterdir():
                    if path.name != "lean":
                        (work / "bin" / path.name).symlink_to(path)
                # Copy the standalone helper so already-running environments survive
                # a wheel/checkout upgrade or deletion of its original source path.
                shutil.copyfile(source, work / "bin/lean")
                (work / "bin/lean").chmod(0o755)
                (work / MARKER).write_text(json.dumps(dict(lean=str(lean))))
                work.rename(target)
    return target


def exec_lean(lean, args):
    # Python ignores these at startup; Lean should inherit a normal CLI disposition.
    for name in ("SIGPIPE", "SIGXFSZ"):
        if number := getattr(signal, name, None):
            signal.signal(number, signal.SIG_DFL)
    os.execv(str(lean), [str(lean), *args])


def main(args=None):
    global _TRACE
    args = sys.argv[1:] if args is None else args
    try:
        if sys.platform != "linux":
            # scripts/ is also on macOS agents' PATH for the other helpers.
            # Keep the lean alias transparent where /proc observations do not exist.
            lean = real_lean()
            exec_lean(lean, args)
        if len(args) == 2 and args[0] == "--install-watchdog":
            install_watchdog(args[1])
            return 0
        lean = real_lean()
        if args == ["--print-prefix"]:
            marker = Path(sys.argv[0]).resolve().parent.parent / MARKER
            print(marker.parent if marker.is_file() else overlay(lean))
            return 0
        # Lake probes these during discovery. Keep them fast and stdout pristine.
        if args not in (["--githash"], ["--version"], ["-v"], ["--help"], ["-h"], ["--print-libdir"]):
            _TRACE = None if "--server" in args else Trace()
            wait_for_capacity(next((a for a in args if a.endswith(".lean")), "Lean"))
            if _TRACE:
                _TRACE.event("run")
        exec_lean(lean, args)
    except (OSError, ValueError, KeyError, IndexError, subprocess.SubprocessError) as error:
        print(f"tauceti-lean: {error}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
