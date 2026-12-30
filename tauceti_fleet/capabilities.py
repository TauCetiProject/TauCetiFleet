"""Measured, role-specific readiness without making administrator changes."""

import errno
import fcntl
import json
import os
import platform
import pwd
import shutil
import stat
import sys
from pathlib import Path

from . import claude_credentials, hostos
from .process import executable, run
from .store import FleetError, data_dir, host_config, read, state_dir

GIB = 1024**3


def clean_file_bytes(stats):
    """Host file cache available for reclaim, excluding shmem and writeback."""
    return max(0, stats["file"] - stats.get("shmem", 0) - stats["file_dirty"] - stats["file_writeback"])


def memory_accounting(current, high, maximum, stats, pressure, events, swap=0):
    """Conservative working-set estimate; cold dirty cache is not immediately free."""
    cold_clean = max(
        0,
        min(stats["inactive_file"], stats["file"] - stats.get("shmem", 0))
        - stats["file_dirty"]
        - stats["file_writeback"],
    )
    clean_file = clean_file_bytes(stats)
    return dict(
        charged=current,
        high=high,
        maximum=maximum,
        anon=stats["anon"],
        file=stats["file"],
        kernel=stats["kernel"],
        cold_clean=cold_clean,
        pinned=max(0, current - clean_file),
        working_set=max(0, current - cold_clean) + swap,
        swap=swap,
        dirty=stats["file_dirty"],
        writeback=stats["file_writeback"],
        stall_some=pressure["some"],
        stall_full=pressure["full"],
        oom_kill=events["oom_kill"],
    )


def task_accounting(cgroup):
    """Kernel task usage and local rejection counts; missing optional counters stay unknown."""
    result = {}
    for source, key in (("pids.current", "current"), ("pids.max", "maximum"), ("pids.peak", "peak")):
        try:
            raw = (cgroup / source).read_text().strip()
            result[key] = None if raw == "max" else int(raw)
        except (OSError, ValueError):
            result[key] = None
    try:
        events = dict(line.split() for line in (cgroup / "pids.events.local").read_text().splitlines())
        result["rejected"] = int(events.get("max", 0))
    except (OSError, ValueError):
        try:
            result["rejected"] = int(
                dict(line.split() for line in (cgroup / "pids.events").read_text().splitlines())["max"]
            )
        except (OSError, ValueError, KeyError):
            result["rejected"] = None
    return result

def task_observation(tasks, previous, now):
    """A reset/restart is unknown, not a burst of new failures."""
    old = previous or {}
    count, before = tasks.get("rejected"), old.get("rejected")
    delta = count - before if isinstance(count, int) and isinstance(before, int) and count >= before else None
    return {**tasks, "new_rejections": delta, "sample_seconds": max(0, now - old["at"]) if "at" in old else None,
            "last_rejection_at": now if delta else old.get("last_rejection_at"), "at": now}


@hostos.linux
def worker_memory():
    result = run(
        [
            "systemctl",
            "--user",
            "show",
            "tauceti-fleet-workers.slice",
            "-p",
            "MemoryCurrent",
            "-p",
            "MemoryHigh",
            "-p",
            "MemoryMax",
            "-p",
            "MemorySwapMax",
            "-p",
            "ControlGroup",
        ]
    )
    fields = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    if not fields.get("ControlGroup"):
        raise FleetError("Worker memory cgroup is unavailable")
    cg = Path("/sys/fs/cgroup") / fields["ControlGroup"].lstrip("/")

    def counters(name):
        return {k: int(v) for k, v in (line.split() for line in (cg / name).read_text().splitlines())}

    pressure = {}
    for line in (cg / "memory.pressure").read_text().splitlines():
        name, *values = line.split()
        pressure[name] = float(dict(x.split("=", 1) for x in values)["avg60"])
    memory = memory_accounting(
        int(fields["MemoryCurrent"]),
        int((cg / "memory.high").read_text()),
        int((cg / "memory.max").read_text()),
        counters("memory.stat"),
        pressure,
        counters("memory.events"),
        int((cg / "memory.swap.current").read_text()),
    )
    memory["tasks"] = task_accounting(cg)
    memory["cgroup"] = str(cg)
    return memory


def memory_pressure(memory, caps, *, recovering=False, reserve=None, headroom_margin=True):
    """Why new worker rounds should wait for memory, as reasons.

    `headroom_margin=False` leaves the resume margin off the host headroom test, for a caller
    that paces its own recovery (the controller's proportional allowance, host.Scaler); the
    working-set test keeps its 85% resume level either way.
    """
    reasons = []
    floor = reserve if reserve is not None else max(4 * GIB, int(caps["memory_total"] * 0.1))
    if recovering and headroom_margin:
        # Resuming admits every worker at once, and their surveys alone use
        # gigabytes. Without a margin, availability hovering at the floor
        # flaps admission: rounds start, survey, then stop before inference
        # (tauchonki, 27 Nov 2026: about 100 such rounds per half hour).
        floor += max(2 * GIB, int(caps["memory_total"] * 0.05))
    if caps["memory_available"] < floor:
        reasons.append("host memory headroom low")
    if (memory.get("pinned", memory["working_set"]) + memory.get("swap", 0)) >= memory["maximum"] * (0.85 if recovering else 0.90):
        reasons.append("worker working set near hard memory limit")
    # Reclaim PSI includes throttling against MemoryHigh and is not evidence of
    # host exhaustion. Let the kernel reclaim cache without pausing API work.
    # The controller's allowance reads "full" PSI instead: Fleet's own slice first, the host's
    # second (fleet_memory_psi, host_memory_psi; host.admission_psi).
    return reasons


def read_memory_psi(path):
    """The "full" line of a memory.pressure file (/proc/pressure/memory or a cgroup's): its avg10,
    avg60 and avg300 (percent of wall time every non-idle task in scope stalled on memory), or None
    when it cannot be read or parsed."""
    try:
        for line in Path(path).read_text().splitlines():
            name, *fields = line.split()
            if name == "full":
                pairs = [field.split("=", 1) for field in fields]
                values = dict(pairs)
                if len(values) != len(pairs):
                    return None
                psi = {key: float(values[key]) for key in ("avg10", "avg60", "avg300")}
                if all(0 <= value <= 100 for value in psi.values()):
                    return psi
                return None
    except (OSError, ValueError, KeyError):
        return None
    return None


def host_memory_psi(path=None):
    """The host's memory pressure (read_memory_psi of /proc/pressure/memory), or None.

    It counts every process on the host, other users' included.
    TAUCETI_FLEET_MEMORY_PSI names another file to read (the test suite points it at none).
    """
    return read_memory_psi(path or os.environ.get("TAUCETI_FLEET_MEMORY_PSI") or "/proc/pressure/memory")


# The user slice holding everything Fleet runs: its CI (tauceti-fleet-ci.slice, with the CI
# guests and native runners) and its workers (tauceti-fleet-workers.slice).
FLEET_SLICE = "tauceti-fleet.slice"
CGROUP_ROOT = Path("/sys/fs/cgroup")


def fleet_slice_cgroup(proc_cgroup="/proc/self/cgroup"):
    """The cgroup directory of FLEET_SLICE under this user's manager whose memory.pressure exists,
    or None.

    First the path that follows from the user manager this process runs under,
    user@UID.service/tauceti.slice/tauceti-fleet.slice, which costs no subprocess; then the one
    systemd's ControlGroup names while the slice is active.
    """
    candidates = []
    try:
        for line in Path(proc_cgroup).read_text().splitlines():
            hierarchy, _, path = line.partition("::")
            if hierarchy != "0" or not path.startswith("/"):
                continue
            parts = path.strip("/").split("/")
            # Only this user's own manager: a process can sit in another user's inherited cgroup.
            managers = [n for n, part in enumerate(parts) if part == f"user@{os.getuid()}.service"]
            if managers:
                candidates.append(CGROUP_ROOT.joinpath(*parts[:managers[0] + 1], "tauceti.slice", FLEET_SLICE))
    except OSError:
        pass
    def readable(candidate):
        # An inaccessible cgroup path is no slice, not an error that stops admission.
        try:
            return (candidate / "memory.pressure").is_file()
        except OSError:
            return False

    for candidate in candidates:
        if readable(candidate):
            return candidate
    try:
        result = run(["systemctl", "--user", "show", FLEET_SLICE, "-p", "ControlGroup", "--value"], check=False,
                     timeout=5)
        group = result.stdout.strip() if result.returncode == 0 else ""
    except FleetError:
        group = ""
    if group.startswith("/") and group.rstrip("/").endswith("/" + FLEET_SLICE):
        candidate = CGROUP_ROOT / group.strip("/")
        if readable(candidate):
            return candidate
    return None


def fleet_memory_psi(path=None):
    """The memory pressure of Fleet's own slice (read_memory_psi of FLEET_SLICE's memory.pressure),
    or None when the slice cannot be found or its file read. Unlike host_memory_psi it leaves out
    other users' processes and other slices of this user.

    TAUCETI_FLEET_SLICE_MEMORY_PSI names another file to read (the test suite points it at none).
    """
    path = path or os.environ.get("TAUCETI_FLEET_SLICE_MEMORY_PSI")
    if not path:
        cgroup = fleet_slice_cgroup()
        if cgroup is None:
            return None
        path = cgroup / "memory.pressure"
    return read_memory_psi(path)


@hostos.linux
def resources():
    memory = {}
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            key, value = line.split(":", 1)
            memory[key] = int(value.strip().split()[0]) * 1024
        cg = Path("/sys/fs/cgroup") / Path("/proc/self/cgroup").read_text().strip().split(":", 2)[2].lstrip("/")
        total = memory["MemTotal"]
        available = memory["MemAvailable"]
        cpus = float(len(os.sched_getaffinity(0)))
        for parent in [cg, *cg.parents]:
            if parent == Path("/sys/fs"):
                break
            maximum = parent / "memory.max"
            if maximum.exists() and maximum.read_text().strip() != "max":
                total = min(total, int(maximum.read_text()))
                available = min(
                    available, max(0, int(maximum.read_text()) - int((parent / "memory.current").read_text()))
                )
            quota = parent / "cpu.max"
            if quota.exists():
                limit, period = quota.read_text().split()
                if limit != "max":
                    cpus = min(cpus, int(limit) / int(period))
        return dict(
            cpus=cpus,
            memory_total=total,
            memory_available=min(total, available),
            cgroup=str(cg),
            disk_available=shutil.disk_usage(Path.home()).free,
        )
    except (OSError, ValueError, KeyError, AttributeError, IndexError):
        return dict(cpus=0, memory_total=0, memory_available=0, cgroup=None)


def resource_probe():
    code = """import json,pathlib
p=pathlib.Path('/sys/fs/cgroup')/pathlib.Path('/proc/self/cgroup').read_text().strip().split(':',2)[2].lstrip('/')
print(json.dumps({n:(p/n).read_text().strip() for n in ('cpu.weight','memory.high','memory.max','memory.swap.max','pids.max')}))
"""
    result = run(
        [
            "systemd-run",
            "--user",
            "--quiet",
            "--wait",
            "--pipe",
            "--collect",
            "-p",
            "CPUWeight=1000",
            "-p",
            "MemoryHigh=64M",
            "-p",
            "MemoryMax=128M",
            "-p",
            "MemorySwapMax=16M",
            "-p",
            "TasksMax=32",
            sys.executable,
            "-c",
            code,
        ],
        check=False,
        timeout=15,
    )
    if result.returncode:
        raise FleetError("User service could not apply CPU/memory/process limits")
    values = json.loads(result.stdout)
    expected = {
        "cpu.weight": "1000",
        "memory.high": str(64 * 1024**2),
        "memory.max": str(128 * 1024**2),
        "memory.swap.max": str(16 * 1024**2),
        "pids.max": "32",
    }
    if values != expected:
        raise FleetError("User service limits were accepted but not enforced by the kernel")
    return values


def worker_protocol(worker=None):
    """The `_fleet-protocol` reply of a worker runtime, the installed one by default; {} when it is missing or speaks another version."""
    worker = worker or executable("tauceti")
    if worker:
        try:
            result = run([worker, "_fleet-protocol"], check=False)
            protocol = json.loads(result.stdout) if result.returncode == 0 else {}
            if isinstance(protocol, dict) and protocol.get("version") == 1:
                return protocol
        except (FleetError, ValueError, AttributeError):
            pass
    return {}


def inspect(path):
    """os.stat(path), or None when it does not exist. Any other error is raised.

    `Path.exists()` and `is_dir()` cannot stand in: for an unsearchable parent they raise up to
    Python 3.13 and answer False from 3.14 on."""
    try:
        return os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return None


def filesystem(path):
    """The device holding `path` or, while it does not exist, its nearest existing ancestor.

    Symbolic links among the existing components are followed, as by the worker's
    expanded_cache.same_filesystem."""
    path = Path(path)
    while (found := inspect(path)) is None and path != path.parent:
        path = path.parent
    return (found or os.stat(path)).st_dev


def login_home():
    """The account's home from the password database, which the worker uses because its isolation moves $HOME."""
    try:
        return Path(pwd.getpwuid(os.getuid()).pw_dir)
    except KeyError:
        return Path.home()


def expanded(value):
    """`value` with a leading ~ or ~user expanded, raising OSError rather than RuntimeError when the
    home it names cannot be found, so worker_build_cache reports it as a blocked check."""
    try:
        return Path(value).expanduser()
    except RuntimeError:
        raise OSError(errno.ENOENT, "the home directory it starts with cannot be found", str(value)) from None


def worker_data_root(worker_env):
    """Where a Fleet-staged worker keeps `checkouts/` and `state/`. Raises OSError when it cannot tell.

    Restates TauCetiWorker tauceti_worker/paths.py (legacy_data_root, _installed_data_root,
    user_data_root): an explicit TAUCETI_LEGACY_DATA_ROOT, else the worker's per-user root while
    only that one holds state, else the fixed root under Fleet's data directory. The manager lays
    worker_env over its own environment, so an empty XDG_DATA_HOME there selects the passwd home.
    TAUCETI_DATA_HOME, which Fleet exports, does not decide it: the worker's isolation replaces
    that with a home under this root.
    """
    if worker_env.get("TAUCETI_LEGACY_DATA_ROOT"):
        return expanded(worker_env["TAUCETI_LEGACY_DATA_ROOT"])
    fixed = data_dir() / "worker-data/root"
    shared = worker_env["XDG_DATA_HOME"] if "XDG_DATA_HOME" in worker_env else os.environ.get("XDG_DATA_HOME")
    if shared and expanded(shared).is_absolute():
        user = expanded(shared) / "tauceti"
    elif hostos.MACOS:
        user = login_home() / "Library/Application Support/tauceti/data"
    else:
        user = login_home() / ".local/share/tauceti"

    def held(root):
        """inspect() of the root's state; a symbolic link loop is None, since Worker's is_dir() and exists() answer False."""
        try:
            return inspect(root / "state")
        except OSError as error:
            if error.errno != errno.ELOOP:
                raise
            return None

    established = held(user)
    return user if established and stat.S_ISDIR(established.st_mode) and not held(fixed) else fixed


def worker_build_cache(worker_env):
    """(status, evidence, remedy) for the hard links between the shared build cache and worker data.

    The worker links build outputs between its pool, each worker's Lake cache and each checkout, and
    starts no agent when they are on different filesystems (tauceti_worker/expanded_cache.py: root,
    preparation, same_filesystem). A checkout is <root>/checkouts/<id>/TauCeti (config.py) and a
    default Lake cache <root>/state/<id>/home/.cache/lake (agents.py: _worker_iso_home,
    _shared_build_caches); either part may be a symbolic link onto another disk (docs/workers.md).
    Never raises: enable() runs doctor before it selects a role, so a path that cannot be inspected
    is a blocked result for workers, not an error for CI.
    """
    if worker_env.get("TAUCETI_SHARED_ARTIFACTS", "1") == "0":
        return "ok", "worker_env sets TAUCETI_SHARED_ARTIFACTS=0; workers link no shared build outputs", ""
    # The worker defaults LAKE_CACHE_DIR only when it is unset, and prepares no shared outputs when it is empty.
    if worker_env.get("LAKE_CACHE_DIR") == "":
        return "ok", "worker_env sets LAKE_CACHE_DIR empty; workers link no shared build outputs", ""
    try:
        root = worker_data_root(worker_env)
        linked = {"build cache": Path(worker_env.get("TAUCETI_BUILD_CACHE_ROOT") or login_home() / ".cache/tauceti/builds"),
                  "worker checkouts": root / "checkouts"}
        if worker_env.get("LAKE_CACHE_DIR"):
            linked["Lake cache"] = Path(worker_env["LAKE_CACHE_DIR"])
        else:
            linked["worker state"] = root / "state"
        devices = {name: filesystem(path) for name, path in linked.items()}
        checkouts = Path(os.path.realpath(linked["worker checkouts"]))
        apart = sorted(name for name in devices if devices[name] != devices["worker checkouts"])
        described = ", ".join(f"{name} {path}" for name, path in linked.items())
        if not apart:
            return "ok", described + " are on one filesystem", ""
        steps = []
        if "build cache" in apart:
            # Only a directory this probe places on the checkouts' filesystem is named: a symlinked
            # part or a mount point makes a neighbour land elsewhere. Not inside the worker's root.
            candidates = [data_dir() / "worker-build-cache", Path(os.path.realpath(root)).parent / "tauceti-build-cache",
                          checkouts.parent / "tauceti-build-cache"]
            usable = [c for c in candidates if not c.is_relative_to(os.path.realpath(root))
                      and filesystem(c) == devices["worker checkouts"]]
            steps.append("tauceti-fleet workers local --env TAUCETI_BUILD_CACHE_ROOT="
                         + (f"{usable[0]}, or another directory on that filesystem" if usable
                            else f"PATH, with PATH a directory on the filesystem holding {checkouts}"))
        if "Lake cache" in apart:
            steps.append("tauceti-fleet workers local --unset-env LAKE_CACHE_DIR, which returns each Lake cache to worker state")
        remedy = "; also ".join(steps) and "Run " + "; also ".join(steps)
        if "worker state" in apart:
            # Each worker's default Lake cache is in its home under state/; no setting of the pool joins the two.
            remedy = f"Keep {root / 'state'} and {root / 'checkouts'} on one filesystem" + (remedy and "; then " + remedy[0].lower() + remedy[1:])
        return ("blocked", f"{described}: {' and '.join(apart)} not on the filesystem of the worker checkouts, so no round can "
                "hard-link shared build outputs or start its agent", remedy)
    except OSError as error:
        return ("blocked", f"cannot inspect {error.filename}: {error.strerror}",
                "Make that path and its parents accessible to this account, or change the worker_env setting that names it "
                "with tauceti-fleet workers local --env NAME=PATH")


@hostos.linux
def platform_check(add):
    linux = platform.system() == "Linux" and platform.machine() in ("x86_64", "amd64")
    add(
        "platform",
        "ok" if linux else "blocked",
        f"{platform.system()} {platform.machine()}",
        "Version 1 requires Linux x86-64 with systemd and cgroup v2",
    )


@hostos.linux
def service_checks(add, probe):
    try:
        result = run(["systemctl", "--user", "show", "-p", "ControlGroup", "--value"], check=False)
        if result.returncode or not result.stdout.strip():
            raise FleetError("user manager unavailable")
        add("user-services", "ok", "systemd user manager is reachable")
    except FleetError:
        add(
            "user-services",
            "blocked",
            "systemd user manager is unavailable",
            "Connect through a normal login session and retry",
            "Enable systemd user services for this account",
        )
    try:
        result = run(["loginctl", "show-user", str(os.getuid()), "-p", "Linger", "--value"], check=False)
        linger = result.returncode == 0 and result.stdout.strip() == "yes"
    except FleetError:
        linger = False
    add(
        "persistence",
        "ok" if linger else "warning",
        "lingering enabled" if linger else "logout/reboot persistence is not enabled",
        "Services may stop after logout and will not automatically start at boot",
        f"Run: loginctl enable-linger {__import__('getpass').getuser()}",
    )
    if probe:
        try:
            measured = resource_probe()
            add("resource-controls", "ok", f"Verified kernel values: {json.dumps(measured, sort_keys=True)}")
        except (FleetError, OSError, ValueError, KeyError):
            add(
                "resource-controls",
                "blocked",
                "CPU/memory limits could not be verified",
                "Retry doctor in a systemd user session",
                "Delegate cpu, memory and pids controllers to this user's systemd manager",
            )


def doctor(config=None, *, probe=True):
    config = config or host_config()
    checks = []

    def add(name, status, evidence, remedy="", admin="", roles=("workers", "ci")):
        roles = [r for r in roles if r in hostos.roles()]
        if not roles:
            return
        checks.append(
            dict(
                name=name,
                status=status,
                evidence=evidence,
                remedy=remedy,
                administrator_request=admin,
                roles=roles,
            )
        )

    platform_check(add)
    add(
        "python",
        "ok" if sys.version_info >= (3, 11) else "blocked",
        platform.python_version(),
        "Install Python 3.11 or newer",
    )
    service_checks(add, probe)
    caps = resources()
    add(
        "capacity",
        "ok" if caps["cpus"] and caps["memory_total"] else "blocked",
        f"Effective allocation: {caps['cpus']:g} CPUs, {caps['memory_total'] / GIB:.1f} GiB RAM",
        "Effective ancestor cgroup limits must be readable",
    )
    from . import capacity, native_runner
    from .capacity import disk_root, disk_startup_gib, guest_shape, jobs, kinds, memory_budget_gib

    count = jobs(config)
    native_default = native_runner.selected(dict(config, ci_slot=config.get("ci_staging_slots", 0)))
    native_count = count - config.get("ci_staging_slots", 0) if native_default else 0
    # The aggregate checks use the uncapped shape, as before the PR guest cap: a cap only
    # lowers what guests take, so it must never make readiness stricter.
    shape = guest_shape(dict(config, ci_pr_memory_gib=None), caps)
    ci_memory = ((count - native_count) * shape["memory_gib"] + native_count * native_runner.MEMORY_GIB) * GIB
    budget = memory_budget_gib(config, caps) * GIB
    overcommit = ci_memory > budget
    reserve = max(4 * GIB, int(caps["memory_total"] * 0.1))
    # QEMU vCPUs are runnable host threads, not reserved physical CPUs. The
    # kernel shares CPU across guests. The common parent slice bounds actual
    # resident RAM; virtual guest RAM need not sum to less than host capacity.
    fits = caps["memory_total"] >= budget + reserve
    add(
        "ci-shape",
        "ok" if fits else "blocked",
        f"CI exposes {count} shared jobs ({native_count} disk-native PR slots capped at {native_runner.MEMORY_GIB} GiB each); VM guests see {shape['vcpus']} virtual CPUs and {shape['memory_gib']} GiB virtual RAM each; aggregate physical CI ceiling {budget / GIB:g} GiB, OS headroom {reserve / GIB:.1f} GiB. Limits are not reservations; jobs share {caps['cpus']:g} host CPUs",
        "Reduce the aggregate CI memory budget or guest RAM",
        roles=("ci",),
    )
    if config.get("ci_pr_memory_gib") is not None:
        try:
            capacity.check_pr_memory_cap(config, caps)
            add("ci-pr-memory-cap", "ok",
                f"A {config['ci_pr_memory_gib']} GiB cap, vCPUs in proportion, applies to shared PR VM slots",
                roles=("ci",))
        except FleetError as exc:
            # A saved cap never blocks: guests ignore an invalid one and boot uncapped.
            add("ci-pr-memory-cap", "warning", str(exc) + "; PR guests boot uncapped",
                "Run enable with --ci-pr-memory-gib set to a whole number of GiB from 16 up to the PR guest's "
                "shape, or --ci-pr-memory-gib 0 to remove the cap",
                roles=("ci",))
    try:
        used = run(
            ["systemctl", "--user", "show", "tauceti-fleet-ci.slice", "-p", "MemoryCurrent", "--value"], check=False
        )
        committed = int(used.stdout.strip())
        if committed > caps["memory_total"]:
            committed = 0
    except (FleetError, ValueError):
        committed = 0
    additional = max(0, budget - committed)
    # The shared ceiling is available capacity, not an advance reservation.
    # Native per-job caps and the parent ceiling are limits, never advance RAM
    # reservations. Keep startup headroom even when their sum fits the ceiling.
    needed = (min(2 * GIB, additional) if native_default or overcommit or config.get("ci_memory_budget_gib") is None else additional) + reserve
    add(
        "available-memory-headroom",
        "ok" if caps["memory_available"] >= needed else "blocked",
        f"{caps['memory_available'] / GIB:.1f} GiB available; {needed / GIB:.1f} GiB needed for CI and OS headroom",
        "Wait for other workloads to release memory, configure a smaller CI shape, or use --no-ci",
        roles=("ci",),
    )
    if overcommit:
        add("ci-memory-overcommit", "warning",
            f"{ci_memory / GIB:g} GiB of combined VM RAM/native limits shares {budget / GIB:g} GiB of physical capacity; simultaneous memory peaks may OOM CI jobs",
            "Observe CI completions and memory.events; adjust slots or the aggregate budget if useful throughput falls",
            roles=("ci",))
    try:
        fd = os.open("/dev/kvm", os.O_RDWR | os.O_CLOEXEC)
        try:
            version = fcntl.ioctl(fd, 0xAE00, 0)
            vm = fcntl.ioctl(fd, 0xAE01, 0)
            os.close(vm)
        finally:
            os.close(fd)
        add("kvm", "ok", f"KVM API {version}; an empty VM was created and closed", roles=("ci",))
    except OSError:
        add(
            "kvm",
            "blocked",
            "Cannot create a KVM virtual machine",
            "Workers-only operation is available with --no-ci",
            "Enable hardware virtualization/KVM and grant this account access to /dev/kvm",
            roles=("ci",),
        )
    for name in ("qemu-system-x86_64", "qemu-img", "cloud-localds"):
        path = executable(name)
        add(
            name,
            "ok" if path else "blocked",
            path or "not installed",
            "Run tauceti-fleet prepare on this host to fetch the pinned Nix tools; otherwise ask for qemu and cloud-image-utils",
            roles=("ci",),
        )
    if native_default:
        try:
            native_runner.prerequisites()
            add("native-pr-isolation", "ok", "Unprivileged namespaces, UID/GID mappings and mapping limit verified", roles=("ci",))
        except (FleetError, OSError) as error:
            add("native-pr-isolation", "blocked", str(error),
                "Verify unprivileged user namespaces, this account's subordinate UID/GID mappings, and vm.max_map_count >= 1048576; then retry enable --ci pr",
                roles=("ci",))
    free = shutil.disk_usage(disk_root()).free
    # Resolve each slot, so a protected slot's own disk size (the nightly one's) counts.
    slots = [capacity.for_slot(config, index) for index in range(count)]
    startup = sum(disk_startup_gib(slot) for slot in slots) * GIB
    virtual = sum(capacity.guest_disk_gib(slot) for slot in slots)
    if native_default:
        startup = max(startup, native_runner.DISK_START_GIB * GIB)
    add(
        "storage",
        "ok" if free >= startup else "blocked",
        (f"{free / GIB:.1f} GiB free on the instance filesystem; {startup / GIB:g} GiB startup headroom. Disk-native starts require {native_runner.DISK_START_GIB} GiB free; allocated disk is monitored, not reserved or hard-quota limited"
         if native_default else
         f"{free / GIB:.1f} GiB free on the guest overlay filesystem; {startup / GIB:g} GiB startup headroom for {count} jobs. QCOW2 disks grow on write; their {virtual} GiB virtual limit is not a reservation"),
        "Free space on the instance filesystem; monitor actual allocated disk during builds",
        roles=("ci",),
    )
    # Only slots that run PR builds in a VM: protected, staging-reserved and native slots size their own disks.
    vm_pr = [s for s in slots if "pr" in capacity.kinds(s) and not native_runner.selected(s)]
    if vm_pr and min(capacity.guest_disk_gib(s) for s in vm_pr) < capacity.PR_DISK_GIB:
        add(
            "guest-disk",
            "warning",
            f"PR guests get {config['ci_disk_gib']} GiB disks; PR builds outgrew 100 GiB in November 2026 and fail with 'No space left on device'",
            f"Run tauceti-fleet enable local --ci {'both' if 'staging' in capacity.kinds(config) else 'pr'} --ci-disk-gib {capacity.PR_DISK_GIB}; "
            "no drain is needed: each slot's next guest gets the larger disk",
            roles=("ci",),
        )
    worker = executable("tauceti")
    agent = config.get("agent") or "claude"
    agents = {group.get("agent") or agent for group in config.get("slots") or [{}]}
    tools = ["gh", "git", "uvx", "jq", "lake"] + [name for name in ("claude", "codex") if agents & {name, "auto"}]
    if config.get("sandbox") == "bubble":
        tools += ["bubble", "incus"]
    for name in tools:
        path = executable(name)
        add(
            "worker-tool-" + name,
            "ok" if path else "blocked",
            path or "not installed",
            "Install this tool in the account's PATH before enabling workers; lake is supplied by elan and claude by Claude Code",
            roles=("workers",),
        )
    if config.get("sandbox") == "bubble":
        add(
            "worker-sandbox-bubble",
            "warning",
            "Bubble containers run under the Incus daemon, outside tauceti-fleet-workers.slice: its memory ceiling and CPU weight do not apply to them and worker memory does not count them; host headroom at admission is the only bound",
            "Set resource limits on the Incus profile or project the containers use, or size max_workers for the host's free memory",
            roles=("workers",),
        )
    protocol = worker_protocol()
    compatible = bool(protocol)
    add(
        "worker-runtime",
        "ok" if compatible else "blocked",
        worker if compatible else "tauceti missing or its fleet admission protocol is unsupported",
        "Run prepare to install the pinned TauCetiWorker package",
        roles=("workers",),
    )
    if config.get("sandbox") == "bubble":
        # A Bubble round prepares no host build cache (worker agents.py: review_in_bubble passes the
        # engine as inner_cmd, and Bubble setup drops the host Lake and Mathlib redirects).
        add("worker-build-cache", "ok", "Bubble workers link no shared build outputs on the host", roles=("workers",))
    else:
        add("worker-build-cache", *worker_build_cache(config.get("worker_env") or {}), roles=("workers",))
    from .focus import policy as focus_policy

    allocation = focus_policy(config, [])
    if allocation.get("error"):
        add(
            "roadmap-focus", "warning", allocation["error"],
            "Repair or clear the saved focus setting; ordinary admissions continue", roles=("workers",),
        )
    elif allocation["percent"]:
        supported = compatible and protocol.get("roadmap_focus") == 1
        add(
            "roadmap-focus", "ok" if supported else "warning",
            "Worker supports live roadmap focus" if supported else "Installed worker ignores the configured roadmap focus",
            "Install a Worker release with roadmap_focus protocol support using a live update", roles=("workers",),
        )
    if config.get("shared_host_dir"):
        from . import shared_host

        unusable = shared_host.problem(config["shared_host_dir"])
        add(
            "shared-host", "warning" if unusable else "ok",
            unusable or f"{len(shared_host.peers(config['shared_host_dir'], config['machine_id']))} other installs "
            f"publish in {config['shared_host_dir']}",
            "Until this is repaired the install sizes its workers as if it had the machine to itself",
            "Create the directory, writable by every fleet account, with the sticky bit set",
            roles=("workers",),
        )
    from .host import forgejo_credential_path, require_forgejo_credential

    try:
        credential, refusal = forgejo_credential_path(config), None
    except FleetError as error:
        credential, refusal = None, str(error)
    if credential is not None or refusal:
        supported = compatible and protocol.get("source_selection") == 1
        add(
            "worker-forgejo-slots", "ok" if supported and not refusal else "blocked",
            refusal or ("Worker selects Forgejo sources" if supported
                        else "Installed worker cannot run the host's Forgejo-routed slots"),
            "Correct the worker environment with workers --env or --unset-env, or set the Forgejo slot counts to 0"
            if refusal else "Drain and run prepare to install a Worker release with source_selection protocol support",
            roles=("workers",),
        )
    if credential is not None:
        try:
            require_forgejo_credential(credential)
            add("forgejo-token", "ok", f"{credential} is present and private", roles=("workers",))
        except FleetError as error:
            add("forgejo-token", "blocked", str(error), "Write the token there with chmod 600", roles=("workers",))
    if config.get("roadmap_targets"):
        from .targets import status as target_list

        listed = target_list(config, [])
        supported = protocol.get("roadmap_targets") == 1 and protocol.get("targets_inspect") == 1
        # Either fault stops every worker: the manager loads no definitions with an unknown key, and
        # a worker exits at startup when its list is missing or unmarked.
        add(
            "roadmap-targets", "ok" if supported and "error" not in listed else "blocked",
            "Installed worker has no target-list support" if not supported
            else listed.get("error") or f"{listed['items']} items in {len(listed['areas'])} areas at {listed['path']}",
            "Install a Worker release with roadmap_targets protocol support, or replace the list with targets HOST --file or remove it with targets HOST --clear",
            roles=("workers",),
        )
    if config.get("goal"):
        supported = protocol.get("goal") == 1
        # The manager loads no worker from definitions that carry a key it does not know.
        add(
            "goal", "ok" if supported else "blocked",
            f"Workers author from goal {config['goal']}" if supported else "Installed worker has no goal support",
            "Install a Worker release with goal protocol support, or remove the goal with goal HOST --clear",
            roles=("workers",),
        )
    image = data_dir() / "images/prepared.json"
    add(
        "ci-image",
        "ok" if image.is_file() else "blocked",
        "prepared image manifest present" if image.is_file() else "prepared disposable CI image missing",
        "Run prepare; image preparation boots a small guest without registering production CI",
        roles=("ci",),
    )
    manifest = read(image, {})
    from .vm import IMAGE_REVISION

    add(
        "ci-image-tools",
        "ok" if manifest.get("image_revision") == IMAGE_REVISION else "blocked",
        "Current CI tool image"
        if manifest.get("image_revision") == IMAGE_REVISION
        else "Prepared image needs updated CI dependencies",
        "Drain and run prepare to rebuild the image",
        roles=("ci",),
    )
    smoke = read(state_dir() / "smoke.json", {})
    tested = bool(
        manifest.get("sha256")
        and smoke.get("image_sha256") == manifest["sha256"]
        and all(
            smoke.get(k) is True for k in ("guest_execution", "sandbox_enforced", "clean_replacement", "build_tools")
        )
    )
    add(
        "ci-isolation-smoke",
        "ok" if tested else "blocked",
        "Prepared image passed guest isolation and replacement checks"
        if tested
        else "No successful smoke test for this image",
        "Run prepare or doctor --smoke before enabling CI",
        roles=("ci",),
    )
    if config.get("ci_allowed"):
        try:
            from .github import runner_policy

            runner_policy(config)
            add(
                "github-runner-policy",
                "ok",
                "Runner-group read access and trusted-workflow restriction verified; write access checked at activation",
                roles=("ci",),
            )
        except (FleetError, OSError, ValueError) as exc:
            add(
                "github-runner-policy",
                "blocked",
                str(exc),
                "Enroll this host with tauceti-fleet enroll local, or configure runner_group_id and a CI registration credential",
                roles=("ci",),
            )
    credential_names = ["github_token_file"]
    if config.get("claude_billing") != "subscription":
        credential_names.insert(0, "anthropic_api_key_file")
    if config.get("ci_broker_url"):
        credential_names.append("ci_broker_token_file")
    for name in credential_names:
        value = config.get(name)
        exists = bool(value and Path(value).is_file() and Path(value).stat().st_size)
        private = exists and Path(value).stat().st_mode & 0o077 == 0
        roles = ("workers",)
        if name == "ci_broker_token_file":
            roles = ("ci",)
        elif name == "github_token_file" and not config.get("ci_broker_url"):
            roles = ("workers", "ci")
        add(
            name,
            "ok" if private else "blocked",
            "private credential file present" if private else "credential missing or readable by other users",
            "Configure the selected profile and repeat add; use chmod 600 for credential files",
            roles=roles,
        )
    for check in claude_credentials.report(config, wait=False):
        add(check["name"], check["status"], check["evidence"], check["remedy"], roles=("workers",))
    if config.get("github_token_file"):
        try:
            from .github import request

            identity = request("user", token_file=config["github_token_file"])["login"]
            matches = identity.lower() == config.get("github_account", "tauceti-ai-for-science").lower()
            add(
                "worker-github-identity",
                "ok" if matches else "blocked",
                "Selected credential belongs to " + identity,
                "Choose a matching github_account and credential in the profile, then repeat add",
                roles=("workers",),
            )
        except (FleetError, OSError, KeyError, TypeError):
            add(
                "worker-github-identity",
                "blocked",
                "Selected GitHub identity could not be verified",
                "Check network access and refresh the profile's GitHub credential",
                roles=("workers",),
            )
    readiness = {}
    for role in ("workers", "ci"):
        relevant = [c for c in checks if role in c["roles"]]
        readiness[role] = (
            "blocked"
            if any(c["status"] == "blocked" for c in relevant)
            else ("ready-with-limitations" if any(c["status"] == "warning" for c in relevant) else "ready")
        )
    if not config["ci_allowed"] or "ci" not in hostos.roles():
        readiness["ci"] = "disabled-by-configuration"
    return dict(
        version=1,
        machine_id=config["machine_id"],
        readiness=readiness,
        checks=checks,
        resources=caps,
        ci_shape=dict({k: config[k] for k in ("ci_vcpus", "ci_memory_gib", "ci_disk_gib")},
                      ci_max_jobs=count, ci_kinds=kinds(config), ci_memory_budget_gib=budget / GIB),
        observed_at=__import__("time").time(),
    )
