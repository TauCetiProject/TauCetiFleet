"""Local user-service controller. All admission and resource decisions are local."""

import collections
import hashlib
import json
import math
import os
import pwd
import re
import shutil
import signal
import socket
import sys
import threading
import time
from pathlib import Path

from . import (
    activity,
    attention,
    capacity,
    ci,
    ci_overview,
    ci_pool,
    ci_priority,
    ci_tree,
    claude_credentials,
    drive_io,
    focus,
    github,
    hostos,
    goal,
    lean_pressure,
    native_runner,
    shared_host,
    slot_groups,
    targets,
    vm,
    worker_view,
)
from .capabilities import (GIB, clean_file_bytes, doctor, fleet_memory_psi, host_memory_psi, memory_pressure, resources,
                           task_observation, worker_data_root, worker_memory)
from .process import executable, run
from .report import budget_environment, budget_path, snapshot
from .store import (
    FleetError,
    atomic,
    config_dir,
    data_dir,
    database,
    event,
    host_config,
    locked,
    read,
    recorded_data_dir,
    state_dir,
    update_host,
    change_host,
    worker_data_home,
)

# Resolve once: switching the current symlink must not make an old controller
# report that it is already running the newly installed release.
RUNNING_RELEASE = str(Path(__file__).resolve().parent.parent)
# Lifetime of an admission decision. Workers reject a policy expiring more than 30 s ahead
# (tauceti_worker/fleet_capacity.py), so this stays below that.
ADMISSION_TTL = 25
# A pass can outlast ADMISSION_TTL: on 28 Nov 2026 reading 60 MB worker status files made each pass
# about 86 s, so workers waited on an expired heartbeat 70% of the time. A thread renews the standing
# decision this often while a pass runs, for at most ADMISSION_HOLD seconds after the pass that made
# it, so a stalled pass still withdraws admission.
ADMISSION_RENEW_INTERVAL = 5
ADMISSION_HOLD = 180


def command():
    return [sys.executable, "-m", "tauceti_fleet"]


def unit_argument(value):
    return json.dumps(str(value).replace("%", "%%"))


def units():
    path = Path.home() / ".config/systemd/user"
    path.mkdir(parents=True, exist_ok=True)
    return path


def controller_environment():
    """The whole environment the controller unit is given."""
    environment = dict(PATH=os.environ.get("PATH", "/usr/bin:/bin"))
    for name in ("TAUCETI_FLEET_CONFIG", "TAUCETI_FLEET_STATE", "TAUCETI_FLEET_DATA"):
        if name in os.environ:
            environment[name] = os.environ[name]
    return environment


@hostos.linux
def install_service(*, restart=True):
    args = " ".join(unit_argument(a) for a in [Path.home() / ".local/bin/tauceti-fleet", "host-daemon"])
    environment = controller_environment()
    text = "[Unit]\nDescription=TauCeti fleet host controller\n\n[Service]\nType=simple\n"
    text += "ExecStart=" + args + "\n"
    text += "".join("Environment=" + unit_argument(k + "=" + v) + "\n" for k, v in environment.items())
    text += "Restart=on-failure\nRestartSec=5\nTimeoutStopSec=15\n\n[Install]\nWantedBy=default.target\n"
    target = units() / "tauceti-fleet.service"
    target.write_text(text)
    observation_command = " ".join(unit_argument(a) for a in [Path.home() / ".local/bin/tauceti-fleet", "collect-status"])
    for name, content in ci_overview.unit_files(observation_command, environment).items():
        (units() / name).write_text(content)
    run(["systemctl", "--user", "daemon-reload"])
    run(["systemctl", "--user", "enable", "--now", target.name])
    run(["systemctl", "--user", "enable", "--now", "tauceti-fleet-observe.timer"])
    install_pressure_service()
    if restart:
        run(["systemctl", "--user", "restart", target.name])


@hostos.linux
def install_pressure_service():
    """Provision the publisher on both first install and live controller handover."""
    environment = dict(PATH=os.environ.get("PATH", "/usr/bin:/bin"))
    for name in ("TAUCETI_FLEET_CONFIG", "TAUCETI_FLEET_STATE", "TAUCETI_FLEET_DATA"):
        if name in os.environ:
            environment[name] = os.environ[name]
    pressure_command = " ".join(unit_argument(a) for a in [sys.executable, "-m", "tauceti_fleet.lean_host"])
    environment["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent)
    pressure = ("[Unit]\nDescription=Host pressure for CI Lean admission\nStartLimitIntervalSec=0\n\n[Service]\n"
                "ExecStart=" + pressure_command
                + "\nSlice=tauceti-fleet-ci.slice\nRestart=always\nRestartSec=5\n"
                + "".join("Environment=" + unit_argument(k + "=" + v) + "\n" for k, v in environment.items())
                + "\n[Install]\nWantedBy=default.target\n")
    (units() / "tauceti-fleet-pressure.service").write_text(pressure)
    run(["systemctl", "--user", "daemon-reload"])
    run(["systemctl", "--user", "enable", "--now", "tauceti-fleet-pressure.service"])
    run(["systemctl", "--user", "try-restart", "tauceti-fleet-pressure.service"])


def require_ci(remedy=""):
    if "ci" not in hostos.roles():
        raise FleetError("This host's operating system takes no CI runners" + remedy)


# Host settings that only CI guests read. While CI is disabled and no guest or
# registration is outstanding, changing them cannot affect running work.
CI_SETTINGS = frozenset({"ci_allowed", "ci_broker_url", "runner_group_id", "ci_vcpus", "ci_memory_gib",
                         "ci_disk_gib", "ci_max_jobs", "ci_kinds"})


def ci_role_idle(config):
    """CI is disabled and no CI guest or runner registration is outstanding.

    Workers may be running. Enrolling, preparing the CI image and enabling CI on
    such a host retire nothing, so they need no drain of the worker role.
    """
    return not config["ci_enabled"] and not vm.outstanding()


def data_dir_in_use(config):
    """Where this installation's processes keep their data now, whatever this call's environment says.

    host.json records it; before it did, the controller unit carried the only explicit setting, and
    that outranks the default, which such a unit never used.
    """
    if config.get("data_dir"):
        return Path(config["data_dir"]).expanduser()
    try:
        # Not units(), which creates the directory: a Mac host has no systemd units to read.
        unit = (Path.home() / ".config/systemd/user/tauceti-fleet.service").read_text()
    except OSError:
        unit = ""
    for line in unit.splitlines():
        try:
            name, _, value = json.loads(line.removeprefix("Environment=")).partition("=")
        except (ValueError, AttributeError):
            continue
        if line.startswith("Environment=") and name == "TAUCETI_FLEET_DATA":
            return Path(value.replace("%%", "%")).expanduser()
    return recorded_data_dir()


def require_data_dir_kept(config):
    """Refuse moving an active host to the data directory this process's TAUCETI_FLEET_DATA names."""
    in_use = data_dir_in_use(config)
    # Resolved, so another spelling of the directory or a symlink left at its old path is no move.
    if (config.get("ci_enabled") or config.get("workers_enabled") or vm.outstanding()) and data_dir().resolve() != in_use.resolve():
        raise FleetError(f"Drain active roles before moving the data directory from {in_use} to {data_dir()}")


def preflight_deploy():
    """Run by the bootstrap from the release it has just unpacked, before it switches `current` and the
    launcher to that directory: an active host's move is refused there, not after the switch."""
    if "TAUCETI_FLEET_DATA" not in os.environ:
        return
    config = read(config_dir() / "host.json")
    if config:
        require_data_dir_kept(config)


def configure(payload):
    allowed = {
        "profile",
        "ci_allowed",
        "max_workers",
        "max_open_prs",
        "ci_vcpus",
        "ci_memory_gib",
        "ci_disk_gib",
        "ci_max_jobs",
        "ci_kinds",
        "github_account",
        "author_model",
        "author_effort",
        "agent",
        "claude_billing",
        "sandbox",
        "pace",
        "progress_repo",
        "progress_ref",
        "incidents",
        "hold_declined",
        "slots",
        "runner_group_id",
        "github_state_url",
        "ci_broker_url",
    }
    updates = {k: v for k, v in payload.items() if k in allowed}
    if "ci_broker_url" in updates:
        from .broker import validate_url

        validate_url(updates["ci_broker_url"])
    for name in ("max_workers", "max_open_prs", "runner_group_id", "ci_vcpus", "ci_memory_gib", "ci_disk_gib"):
        if name in updates and (type(updates[name]) is not int or not 1 <= updates[name] <= 4096):
            raise FleetError(f"{name} must be a positive integer at most 4096")
    if "ci_allowed" in updates and type(updates["ci_allowed"]) is not bool:
        raise FleetError("ci_allowed must be a boolean")
    if "ci_max_jobs" in updates:
        capacity.jobs(updates)
    if "ci_kinds" in updates and updates["ci_kinds"] not in capacity.KINDS.values():
        raise FleetError("ci_kinds must explicitly select pr, staging, or both")
    credentials = payload.get("credentials", {})
    if not isinstance(credentials, dict):
        raise FleetError("credentials must be a JSON object")
    current = host_config()
    updates.update(claude_credentials.selected(dict(payload, credentials=credentials)))
    capacity.staging_slots(dict(current, **updates))
    attention.validate(updates)
    if updates.get("slots") is not None:
        updates["slots"] = slot_groups.validate(updates["slots"])
    loadable_workers(dict(current, **updates))
    fields = worker_fields(dict(current, **updates))
    if pinned := claude_source_pinned(fields):
        try:
            # Located from the definitions' env, as has_run located the slots.
            homes = f"{worker_data_root(fields.get('env', {}))}/state/<slot>/home/.claude"
        except OSError:
            homes = "state/<slot>/home/.claude under the worker's data root"
        raise FleetError(
            "Worker slots " + ", ".join(pinned) + " have run with a different Claude credential directory and keep the "
            "first one they ran with. With the workers role stopped, remove .credentials.json and .tauceti-creds-source "
            f"from each slot's isolated Claude config directory, {homes}, "
            f"and the slot's status file under {state_dir() / 'workers'}, then repeat add (README: Profiles)"
        )
    # Worker definition settings apply between rounds, like `workers`; the rest need a drain. Slot groups
    # change live too: the worker manager holds an agent or phase edit until the round ends.
    live = {"max_open_prs", "author_model", "author_effort", "github_state_url", "slots"}
    if ci_role_idle(current):
        # No CI guest exists to retire, so CI enrollment and shape settings change
        # live while workers run; worker settings still wait for a drain.
        live |= CI_SETTINGS
    if current["ci_enabled"] or current["workers_enabled"] or vm.outstanding():
        if any(current.get(k) != v for k, v in updates.items() if k not in live):
            raise FleetError("Drain active roles before changing host profile or resource configuration")
    if "TAUCETI_FLEET_DATA" in os.environ:
        # `add` is the one call an operator makes with the variable set; later callers (the launcher,
        # units written by the controller, `update`) have no such environment and read this key.
        require_data_dir_kept(current)
        updates["data_dir"] = str(data_dir())
    for key, secret in credentials.items():
        if key not in ("anthropic_api_key_file", "github_token_file", "ci_token_file", "github_state_token_file", "ci_broker_token_file", *claude_credentials.KINDS):
            raise FleetError("Unknown credential kind")
        if not isinstance(secret, str) or not secret.strip() or len(secret) > 65536:
            raise FleetError("Invalid credential value")
        claude_credentials.validate(key, secret)
    if dict(current, **updates)["ci_allowed"]:
        require_ci("; repeat add with --no-ci")
    times = payload.get("credential_times")
    # The usage login first: the stored token takes its subscription fields from it.
    for key in reversed(claude_credentials.KINDS):
        if key in credentials:
            claude_credentials.install(key, credentials[key], times.get(key) if isinstance(times, dict) else None)
    for key, secret in credentials.items():
        if key in claude_credentials.KINDS:
            continue
        path = config_dir() / "secrets" / key
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Private atomic secret installation. Never return credential values.
        # Private temp file and fsync before rename; secrets are not argv/env
        # assignments in unit files or plaintext entries in fleet configuration.
        import tempfile

        fd, temporary = tempfile.mkstemp(dir=path.parent)
        with os.fdopen(fd, "w") as stream:
            stream.write(secret.strip() + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        updates[key] = str(path)
    def validate(config):
        # The checks above read an unlocked snapshot; a concurrent `workers --env` may have changed
        # worker_env since. Recheck under the host.json lock.
        capacity.staging_slots(config)
        loadable_workers(config)
        definition_env(config)

    value = update_host(validate=validate, **updates)
    if not value["ci_allowed"]:
        value = update_host(ci_enabled=False)
    if value["workers_enabled"]:
        worker_config(value)
    # Inactive installation never adopts or starts the existing worker fleet. An
    # active host keeps its controller: a restart would pause admissions, and the
    # controller rereads host.json each loop. Releases change through `update`.
    service_error = None
    try:
        install_service(restart=not (value["workers_enabled"] or value["ci_enabled"]))
    except FleetError as exc:
        service_error = str(exc)
    return dict(
        machine_id=value["machine_id"],
        profile=value["profile"],
        ci_allowed=value["ci_allowed"],
        ci_enabled=value["ci_enabled"],
        ci_enrolled=bool(value.get("ci_broker_url")),
        workers_enabled=value["workers_enabled"],
        service_error=service_error,
    )


def prepare(config=None):
    config = config or host_config()
    # Running workers keep their runtime; the staged Worker applies at their next
    # start, as in a live update. Only a CI guest has to be gone.
    if not ci_role_idle(config):
        raise FleetError("Drain this host and wait for its CI guest to exit before preparing runtimes")
    from .update import latest_worker_revision, stage_worker, symlink
    with locked(state_dir() / "worker-runtime-upgrade.lock"):
        worker_revision = latest_worker_revision()
        venv = stage_worker(worker_revision)
        symlink(data_dir() / "bin/tauceti", venv / "bin/tauceti")
        atomic(data_dir() / "worker-runtime.json", dict(revision=worker_revision))
    manifest = vm.prepare_image(config) if config["ci_allowed"] else None
    native_image = native_runner.prepare_for_ci(config) if manifest else None
    return dict(worker=executable("tauceti"), worker_revision=worker_revision, image=manifest,
                native_image=native_image, smoke=vm.smoke(config) if manifest else None)


def worker_headroom(caps, *, ci_busy=False):
    reserve = max(4 * GIB, int(caps["memory_total"] * 0.1))
    if ci_busy:
        from . import lean_pressure

        total = capacity.shared_memory_bytes(caps)
        # CI cannot start Lean below its two-file gate. Let workers yield
        # before that gate closes, including a small admission cushion.
        reserve = max(reserve, int(total * (1 - lean_pressure.memory_limit(total) / 100)) + GIB)
    return reserve


def worker_cache_headroom(caps, *, ci_busy=False):
    """Headroom the worker slice's memory.high leaves for active CI: one worst-case Lean file.

    Admission still pauses at worker_headroom's two-file gate. CI's gate counts reclaimable
    page cache as available, so worker file cache between the two still yields to CI.
    Holding memory.high at two files squeezed worker cache until Lean re-read oleans from
    disk (chungus5, 24 Nov 2026: 3 GiB of worker cache, 77k refaults/s, both NVMe at 100%).
    """
    reserve = max(4 * GIB, int(caps["memory_total"] * 0.1))
    if ci_busy:
        from . import lean_pressure

        total = capacity.shared_memory_bytes(caps)
        one_file = int(total * (1 - lean_pressure.memory_limit(total, staging=True) / 100))
        reserve = min(max(reserve, one_file) + GIB, worker_headroom(caps, ci_busy=True))
    return reserve


def worker_memory_limits(config, caps, pinned=0, *, ci_busy=False, share=1):
    """Use this install's share of presently spare RAM; retain a fixed host/swap emergency bound.

    Workers and CI share the parent slice's hard ceiling, without a fixed RAM
    split. The soft bound tracks actual headroom. As CI or other host
    processes grow, MemAvailable falls and the existing controller lowers high.
    Only high moves during work: lowering max could kill an active paid round.
    """
    reserve = worker_cache_headroom(caps, ci_busy=ci_busy)
    maximum = capacity.shared_memory_bytes(caps)
    # MemAvailable already includes reclaimable worker cache. Add only pinned
    # memory, and don't force pointless reclaim below that plus a small cushion.
    high = min(int(maximum * 0.95), max(pinned + GIB, pinned + int((caps["memory_available"] - reserve) * share)))
    return high, maximum


def refresh_worker_memory(config, caps, memory, *, ci_busy=False, share=1):
    """Adjust the running slice without restarting work or blocking on reclaim."""
    if not caps["memory_total"]:
        memory["allocation_error"] = "Host memory measurement unavailable; retaining the last worker limit"
        return
    cg = Path(memory["cgroup"])
    high, _ = worker_memory_limits(config, caps, memory["pinned"], ci_busy=ci_busy, share=share)
    maximum = memory["maximum"]
    high = min(high, int(maximum * 0.95))
    # Ignore sub-256 MiB movement. Opening nonblocking prevents synchronous
    # reclaim from stalling this controller and expiring worker admission leases.
    current = int((cg / "memory.high").read_text())
    if high < current or high - current >= 256 * 1024**2:
        fd = os.open(cg / "memory.high", os.O_WRONLY | os.O_NONBLOCK)
        try:
            os.write(fd, str(high).encode())
        finally:
            os.close(fd)
    memory["high"] = int((cg / "memory.high").read_text())


def host_share(config, claims, slots, *, stale=False):
    """This install's part of a machine that other accounts' installs also use; None without shared_host_dir.

    `claims` is the shared_host.Heartbeat that renews this install's claim between cycles.
    """
    directory = config.get("shared_host_dir")
    if not directory:
        claims.clear()
        return None
    from . import schedule

    # A paused or draining pool still holds memory, so it keeps its part while any worker lives.
    admitting = config["workers_enabled"] and not schedule.state(config).get("reason")
    workers = max(config["max_workers"] if admitting else 0,
                  sum(bool(w.get("alive")) for w in worker_statuses()))
    return claims.step(directory, config["machine_id"], workers=workers,
                       ci_busy=observed_ci_busy(slots, config, stale=stale))


def observed_ci_busy(slots, config, *, stale=False):
    """Whether a CI job runs in this install, from this machine's records and announcements alone.

    While the runner list is stale every live guest counts as busy, as it does for this install's own reserve.
    """
    busy = []
    for index in vm.slots_in_use():
        try:
            value = slots.setdefault(index, CISlot(index)).observe(config)
            busy.append(bool(value.get("busy")) or (stale and bool(value)))
        except (FleetError, OSError, ValueError, KeyError):
            # An unreadable record may still belong to a running job.
            busy.append(True)
    return any(busy)


def announced_ci_busy():
    """Read-only twin of observed_ci_busy for the heartbeat thread: records and native start hooks.

    A VM guest announces its start on a socket the controller loop owns, so that start
    waits for the next cycle.
    """
    for index in vm.slots_in_use():
        value = read(vm.slot_file({"ci_slot": index}, "vm.json"), {})
        if value.get("busy"):
            return True
        if native_runner.is_native(value) and any(
            str(json.loads(line).get("run_id", "")).isdigit() for line in native_runner.hook_lines(value["directory"])[0]
        ):
            return True
    return False


REPAIR_SLICE = vm.REPAIR_SLICE
# Task (thread) limits. A QEMU guest costs the host a few dozen threads, but every
# thread of a native guest's Lake, Lean and leantar counts against the CI slice: one
# PR build's cache restore peaked at 6,666 tasks on chungus5, and 27 guests sharing
# 16,384 made Lean and leantar fail with "Resource temporarily unavailable" (23 Nov
# 2026). Each native guest has its own native_runner.TASKS_MAX; the slice only bounds
# their sum (on chungus5 well below RLIMIT_NPROC 513,578 and threads-max 1,027,156).
WORKER_TASKS_MAX = 16384
CI_TASKS_MAX = 262144
FLEET_TASKS_MAX = CI_TASKS_MAX + WORKER_TASKS_MAX
# Free memory kept under the shared ceiling ahead of repair: the new-guest start
# check's requirement, which also exceeds the normal two-file compiler headroom.
REPAIR_HEADROOM = max(vm.START_MEMORY_BYTES, 2 * lean_pressure.WORST_FILE_RSS_BYTES) + GIB


def ceiling_available(cg):
    """Free memory under the tightest finite memory.max of cg and its ancestors, clean file
    cache counted as free; None without one."""
    root = Path("/sys/fs/cgroup")
    available = None
    group = cg
    while group.is_relative_to(root) and group != root:
        maximum = group / "memory.max"
        if maximum.exists() and (value := maximum.read_text().strip()) != "max":
            stats = {k: int(v) for k, v in (line.split() for line in (group / "memory.stat").read_text().splitlines())}
            free = max(0, int(value) - (int((group / "memory.current").read_text()) - clean_file_bytes(stats)))
            available = free if available is None else min(available, free)
        group = group.parent
    return available


@hostos.linux
def refresh_repair_memory():
    """Give TauCetiWorker's repair slice what the VMs leave under the shared ceiling.

    memory.high follows repair's unreclaimable use plus the free memory under the
    ceiling, less REPAIR_HEADROOM: far above repair's use while the VMs are quiet,
    and below it while a staging build grows, so the kernel reclaims, swaps and
    slows repair before the VMs reach the ceiling. None where there is no repair slice.

    The free memory is measured under the ceilings alone, not host MemAvailable.
    Swap on the queue host is zram, whose compressed pool is host RAM outside every
    cgroup: counting it would lower repair's limit for every page repair swaps out,
    and on tauchonki2 that drove the limit to its 1 GiB floor and systemd-oomd killed
    the repair units (10 to 12 Dec 2026). Without a finite ceiling, host
    MemAvailable is all there is.
    """
    result = run(["systemctl", "--user", "show", REPAIR_SLICE, "-p", "ControlGroup", "--value"], check=False)
    relative = (result.stdout or "").strip() if result.returncode == 0 else ""
    cg = Path("/sys/fs/cgroup") / relative.lstrip("/")
    if not relative or not cg.is_dir():
        return None
    available = ceiling_available(cg)
    if available is None:
        _, available = lean_pressure.memory(relative)
    stats = {k: int(v) for k, v in (line.split() for line in (cg / "memory.stat").read_text().splitlines())}
    pinned = max(0, int((cg / "memory.current").read_text()) - clean_file_bytes(stats))
    high = max(GIB, pinned + available - REPAIR_HEADROOM)
    current = (cg / "memory.high").read_text().strip()
    # Same write as the workers slice: skip small rises, never block on reclaim.
    if current == "max" or high < int(current) or high - int(current) >= 256 * 1024**2:
        fd = os.open(cg / "memory.high", os.O_WRONLY | os.O_TRUNC | os.O_NONBLOCK)
        try:
            os.write(fd, str(high).encode())
        finally:
            os.close(fd)
    return dict(high=int((cg / "memory.high").read_text()), pinned=pinned, available=available)


@hostos.linux
def install_ceiling(caps):
    """Write the shared hard ceiling; True when a unit file changed.

    The existing hyphenated child slice names already belong to this parent.
    Both may use free RAM; their combined usage still leaves OS/swap headroom.
    The hard ceiling sits one level up, on tauceti.slice, so it also covers work
    that yields to the VMs from beside this slice (TauCetiWorker's repair slice).
    VM memory is never swapped, so reclaim at the ceiling takes that work's memory,
    and its compiler admission, which reads every capped ancestor, measures it too.
    """
    changed = False
    for name, text in (("tauceti.slice", f"[Slice]\nMemoryMax={int(capacity.shared_memory_bytes(caps))}\n"),
                       ("tauceti-fleet.slice", f"[Slice]\nTasksMax={FLEET_TASKS_MAX}\n")):
        path = units() / name
        if not path.exists() or path.read_text() != text:
            path.write_text(text)
            changed = True
    # Only enable writes the CI slice; a live update carries its task limit forward.
    return set_tasks_max("tauceti-fleet-ci.slice", CI_TASKS_MAX) or changed


def set_tasks_max(name, value):
    """Rewrite only the TasksMax of an existing Fleet slice unit; True when it changed."""
    path = units() / name
    if not path.exists():
        return False
    lines = path.read_text().splitlines()
    if "[Slice]" not in lines:
        return False  # Not a unit this module wrote; the next enable rewrites it.
    setting = f"TasksMax={value}"
    old = [i for i, line in enumerate(lines) if line.split("=", 1)[0].strip() == "TasksMax"]
    if old:
        updated = [setting if i == old[0] else line for i, line in enumerate(lines) if i not in old[1:]]
    else:
        updated = list(lines)
        updated.insert(updated.index("[Slice]") + 1, setting)
    if updated == lines:
        return False
    path.write_text("\n".join(updated) + "\n")
    return True


@hostos.linux
def write_slices(config, caps):
    reserve = max(4 * GIB, int(caps["memory_total"] * 0.1))
    shared = capacity.shared_memory_bytes(caps)
    ci = capacity.memory_budget_gib(config, caps) * GIB if config["ci_allowed"] else shared

    def current(name):
        result = run(
            ["systemctl", "--user", "show", f"tauceti-fleet-{name}.slice", "-p", "MemoryCurrent", "--value"],
            check=False,
        )
        try:
            amount = int(result.stdout.strip())
            return amount if 0 <= amount <= caps["memory_total"] else 0
        except ValueError:
            return 0

    current_workers = current("workers")
    if ci and current("ci") > ci:
        raise FleetError("Requested CI memory budget is below current CI usage; retain the running guest limit")
    _, worker = worker_memory_limits(config, caps)
    live_workers = any(w.get("alive") for w in worker_statuses())
    if live_workers and worker < max(GIB, current_workers):
        raise FleetError("Requested CI capacity leaves insufficient memory for the running workers")
    if worker < GIB and config["workers_enabled"]:
        raise FleetError(
            "Insufficient memory for bounded workers after CI and OS reservations; configure a smaller CI shape or --no-ci"
        )
    worker = max(16 * 1024**2, worker)
    install_ceiling(caps)
    for name, weight, maximum in (("ci", 1000, ci or caps["memory_total"] - reserve), ("workers", 10, worker)):
        (units() / f"tauceti-fleet-{name}.slice").write_text(
            f"[Slice]\nCPUWeight={weight}\nMemoryHigh={int(maximum * (1 if name == 'ci' else 0.95))}\nMemoryMax={int(maximum)}\n"
            + (f"MemorySwapMax={workers_swap_bytes(config)}\n" if name == "workers" else "")
            + f"TasksMax={CI_TASKS_MAX if name == 'ci' else WORKER_TASKS_MAX}\n"
        )
    run(["systemctl", "--user", "daemon-reload"])
    return worker


WORKER_OWNED_ENV = {"TAUCETI_RUNTIME_STATUS", "TAUCETI_MANAGED", "TAUCETI_LOG_FILE", "TAUCETI_PARENT_PIPE_FD", "TAUCETI_DATA_HOME"}
# What run_workers() sets besides TAUCETI_FLEET_*, and what locates a worker
# store Fleet reads from its own environment (activity, the GitHub gateway
# cache). The worker manager lays a definition's env over its own environment,
# so these must stay out of env.
FLEET_OWNED_ENV = {
    "TAUCETI_WORKER_SLICE", "TAUCETI_WORKERS_STATE_DIR", "TAUCETI_RUNTIME_DIR", "TAUCETI_WORKER_OOM_SCORE_ADJ",
    "TAUCETI_BUDGET_DIR", "TAUCETI_GITHUB_STATE_URL", "TAUCETI_GITHUB_STATE_TOKEN_FILE", "GH_TOKEN", "GH_CONFIG_DIR", "PATH",
    "TAUCETI_ACTIVITY_DIR", "TAUCETI_GITHUB_SHARED_DIR", "XDG_STATE_HOME",
}
# Profile key -> (the variable the worker reads it from, accepted form, its description).
PROGRESS_SOURCE = {
    "progress_repo": ("TAUCETI_PROGRESS_REPO", r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", "OWNER/NAME"),
    "progress_ref": ("TAUCETI_PROGRESS_REF", r"[0-9a-f]{40}", "a full commit id"),
}
# The worker copies an agent login into a worker id's home once and keeps that
# source for the id's lifetime; Fleet's slot ids never change, so a different
# source named here would never reach an existing slot.
CREDENTIAL_SOURCE_ENV = {"CLAUDE_CONFIG_DIR", "CODEX_HOME", "HOME"}


def pace_curve(spec):
    points = {}
    for token in spec.split(","):
        match = re.fullmatch(r"\s*(\d{1,3}(?:\.\d+)?):(\d{1,3}(?:\.\d+)?)\s*", token)
        at, share = map(float, match.groups()) if match else (101, 0)
        if at > 100 or points.setdefault(at, share) != share:
            return False
    return True


def worker_fields(config, shared_attempts=True):
    """Keys shared by every worker definition; unset profile keys give API-billed Claude workers.

    Rejects what the worker's own parser rejects: one invalid definition stops
    the manager from loading any of them.
    """
    agent = config.get("agent") or "claude"
    billing = config.get("claude_billing") or "api"
    pace = config.get("pace")
    api = billing == "api"
    if agent not in ("claude", "codex", "auto"):
        raise FleetError("agent must be claude, codex, or auto")
    if billing not in ("api", "subscription"):
        raise FleetError("claude_billing must be api or subscription")
    if api and (agent != "claude" or pace):
        raise FleetError("claude_billing api requires agent claude and no pace; select claude_billing subscription")
    if agent == "auto" and (config.get("author_model") or config.get("author_effort")):
        raise FleetError("author_model and author_effort require agent claude or codex")
    if (config.get("sandbox") or "host") not in ("host", "bubble"):
        raise FleetError("sandbox must be host or bubble")
    if pace and not (isinstance(pace, str) and pace_curve(pace)):
        raise FleetError("pace must list time%:budget% points, for example 0:10,50:70,90:90")
    fields = dict(
        agent=agent,
        max_open_prs=config.get("max_open_prs", 128 if config.get("profile") == "ai-for-science" else 8),
        claude_billing=billing,
        # The grant ledger admits API sessions only; the worker rejects both keys under a subscription.
        budget=api or None,
        github_account=config.get("github_account", "tauceti-ai-for-science"),
        anthropic_api_key_file=config.get("anthropic_api_key_file") if api else None,
    )
    if config.get("self_tested"):
        fields["self_tested"] = True
    for key in ("author_model", "author_effort", "github_state_url", "github_state_token_file", "roadmap_targets", "goal", "sandbox", "pace"):
        if config.get(key):
            fields[key] = config[key]
    if config.get("goal") and config.get("goal_only"):
        fields["goal_only"] = True
    if env := definition_env(config, shared_attempts):
        fields["env"] = dict(sorted(env.items()))
    if config.get(claude_credentials.USAGE):
        # Nothing else on the host uses the stored usage login, so the workers may renew it.
        fields["auto_refresh"] = True
    return fields


def claude_sources_path():
    return state_dir() / "claude-sources.json"


def has_run(wid, env):
    """Whether the slot has run: its status file, or, once the manager has retired the slot and removed
    that file, the source marker its isolated home keeps until a reset removes it. `env` is the
    definitions' env table, which the manager lays over its own environment, so its
    TAUCETI_LEGACY_DATA_ROOT or XDG_DATA_HOME places the worker's data root (capabilities.worker_data_root)."""
    if (state_dir() / "workers" / f"{wid}.json").exists():
        return True
    # TauCetiWorker agents.py: _worker_iso_home and isolate_home, for a Fleet-staged slot on Linux.
    try:
        return (worker_data_root(env) / "state" / wid / "home/.claude/.tauceti-creds-source").exists()
    except OSError:
        return False


def claude_sources(ids=None):
    """The Claude credential directory (None for the host's own) each slot last ran, or will first run,
    with: its definition's when it last rendered, except that an API-billed render of a slot that has
    run keeps the earlier one, since the slot keeps the source it was seeded from. A slot the record
    does not name yet (written before it existed) falls back to the current definitions, which are
    parsed only when the record lacks one of `ids` (with None, always): rewriting the definitions
    reads none back from disk once the record names every slot."""
    import tomllib

    recorded = read(claude_sources_path(), {})
    if ids is not None and set(ids) <= set(recorded):
        return recorded
    try:
        specs = tomllib.loads((config_dir() / "workers.toml").read_text(encoding="utf-8")).get("workers", [])
    except FileNotFoundError:
        specs = []
    known = {w["id"]: (w.get("env") or {}).get("CLAUDE_CONFIG_DIR") for w in specs}
    known.update(recorded)
    return known


def record_claude_sources(fields, ids):
    """Called with the definitions about to be written, before workers.toml changes."""
    sources = claude_sources(ids)
    source = fields.get("env", {}).get("CLAUDE_CONFIG_DIR")
    for wid in ids:
        if fields.get("claude_billing") == "subscription" or not has_run(wid, fields.get("env", {})):
            sources[wid] = source
    atomic(claude_sources_path(), sources)


def claude_source_pinned(fields):
    """Slots that have run with a Claude credential directory other than the one `fields` names,
    or, for a subscription without transferred credentials, with one at all.

    The worker seeds a slot's isolated config from the directory it first runs with and keeps
    that source for the slot id, so a slot that has run never reads a newly named one, nor
    returns to the host's own login when the definitions stop naming one. API-billed workers
    authenticate with their key instead, and keep the source a subscription seeded.
    """
    source = fields.get("env", {}).get("CLAUDE_CONFIG_DIR")
    if not (source or fields.get("claude_billing") == "subscription"):
        return []
    return [wid for wid, known in claude_sources().items() if known != source and has_run(wid, fields.get("env", {}))]


def workers_swap_bytes(config):
    """Swap the workers slice may use: host.json `workers_swap_gib`, 1 GiB by default."""
    value = config.get("workers_swap_gib", 1)
    if type(value) is not int or not 0 <= value <= 1024:
        raise FleetError("workers_swap_gib must be an integer from 0 to 1024")
    return value * GIB


def apply_workers_swap(config):
    """Rewrite only the workers slice's swap line; systemd applies it to the running slice."""
    path = units() / "tauceti-fleet-workers.slice"
    if not path.exists():
        return  # The next enable writes the slice with this setting.
    setting = f"MemorySwapMax={workers_swap_bytes(config)}"
    lines = path.read_text().splitlines()
    swaps = [i for i, line in enumerate(lines) if line.startswith("MemorySwapMax=")]
    if swaps:
        lines[swaps[0]] = setting
        lines = [line for i, line in enumerate(lines) if i not in swaps[1:]]
    else:
        lines.insert(lines.index("[Slice]") + 1 if "[Slice]" in lines else len(lines), setting)
    path.write_text("\n".join(lines) + "\n")
    run(["systemctl", "--user", "daemon-reload"])


def toml_value(value):
    # JSON escapes characters outside the basic plane as surrogate pairs, which TOML rejects; TOML
    # takes them literally but requires DEL escaped.
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


SHARED_ATTEMPTS_ENV = "TAUCETI_SHARED_ATTEMPTS_DIR"


def shared_attempts_ready():
    """Whether adding the shared attempt default to the definitions interrupts no round."""
    try:
        written_workers()
    except (OSError, ValueError):
        return False
    if _manifest["shared_attempts"]:
        return True
    # A manager without graceful restarts stops a worker's round as soon as its definition changes.
    running = running_manager_supports("graceful_restart")
    if running is not None:
        return running
    # Workers that outlived their manager meet the installed runtime's manager next.
    if not any(w.get("alive") for w in worker_statuses()):
        return True
    try:
        return installed_worker_supports("graceful_restart")
    except (FleetError, OSError, ValueError, AttributeError):
        return False


def definition_env(config, shared_attempts=True):
    """The env table of each worker definition: worker_env with the variables Fleet adds to it."""
    env = dict(config.get("worker_env") or {})
    if shared_attempts and SHARED_ATTEMPTS_ENV not in env:
        env[SHARED_ATTEMPTS_ENV] = str(state_dir() / "worker-attempts")
    env.update(claude_credentials.worker_env(config))
    for key, (name, form, description) in PROGRESS_SOURCE.items():
        if config.get(key) is not None:
            if not (isinstance(config[key], str) and re.fullmatch(form, config[key])):
                raise FleetError(f"{key} must be {description}")
            if name in env:
                raise FleetError(f"{key} sets {name}; remove it from the worker environment")
            env[name] = config[key]
    env.update(attention.worker_env(config))
    # The worker refuses to load a definition whose env table is larger than this.
    if sum(len(k) + len(v) + 2 for k, v in env.items()) > 16 * 1024:
        raise FleetError(
            "worker_env and the Claude, progress and incident variables Fleet adds to it exceed 16 KB; shorten worker_env"
        )
    return env


# TauCetiWorker's unrestricted stages, without roadmap authoring: `progress` stays, since its globally
# paced TauCetiRoadmap reports are not new mathematics. The overlap stages are left out:
# overlap-fix opens repair PRs, and either one keeps a round off the worker's both-forge discovery.
MAINTENANCE_STAGES = ("rebase", "bump", "lint-repair", "progress", "fix-ci", "fix", "review")


def resting_workers(ids, statuses):
    """Those of `ids` that are neither admitted nor in a round, which the manager can stop."""
    if not ids:
        return set()
    admitted = set((read(state_dir() / "admission.json", {}) or {}).get("workers", []))
    working = {w["id"] for w in statuses if w.get("alive") and w.get("state") not in IDLE_STATES}
    return set(ids) - admitted - working


def worker_plan(config, shared_attempts=True, statuses=None):
    """(id, definition keys, slot group or None) per worker, and the ids in admission order."""
    # Keep existing definitions when reducing admissions: removing a definition
    # makes the manager terminate its worker, including an admitted paid session.
    statuses = worker_statuses() if statuses is None else statuses
    preserve = config["workers_enabled"] or any(w.get("alive") for w in statuses)
    old = written_workers() if preserve else []

    def fields(config):
        return worker_fields(config, shared_attempts)

    if config.get("slots"):
        plan = slot_groups.layout(config, old, fields)
        admission = slot_groups.order([group for _, group in plan])
    else:
        plan = [(fields(config), None)] * max(1, config["max_workers"], len(old))
        admission = range(len(plan))
    ids = ["fleet-" + config["machine_id"][:8] + f"-{n + 1}" for n in range(len(plan))]
    order = [ids[n] for n in admission]
    # The manager stops a disabled worker at once, so a position outside every group is
    # disabled only between rounds. It then stays disabled, whatever its status says while
    # it stops, until a group takes the position back.
    grouped = bool(config.get("slots"))
    outside = {wid for wid, (_, group) in zip(ids, plan, strict=True) if grouped and group is None}
    disabled = {w["id"] for w in old if w.get("enabled") is False} & outside | resting_workers(outside, statuses)
    # The last forgejo_workers admissions under the ceiling are routed to Forgejo. Slot groups may
    # total fewer workers than the ceiling, and a pause may lower it below the count, so the tail
    # is taken from the workers the ceiling admits.
    eligible = order[: config["max_workers"]]
    routed = set(eligible[max(0, len(eligible) - config.get("forgejo_workers", 0)) :])
    definitions = []
    # The both-forge and preference counts skip the positions outside every group. One of
    # those keeps the routing it was written with, so a round in flight sees no change:
    # an earlier shrink may have counted it at a lower number than its position.
    placed = 0
    for position, (wid, (fields, group)) in enumerate(zip(ids, plan, strict=True)):
        n = placed
        slot = dict(fields)
        if wid in outside:
            slot.update((key, old[position][key]) for key in ROUTING_KEYS if key in old[position])
            if wid in disabled:
                slot["enabled"] = False
            definitions.append((wid, slot, group))
            continue
        # Not capped by this snapshot's maximum: a stale controller snapshot must not drop the
        # policy from slots it preserves, and set_worker_policy keeps the count within the maximum.
        maintenance = config.get("maintenance_workers", 0)
        if n < maintenance + config.get("both_forge_workers", 0):
            slot.update(github=True, forgejo=True, new_pr_forge="forgejo")
            if n < maintenance:
                # Maintenance slots tend existing PRs on both forges and never run roadmap rounds; the
                # lowest numbers keep admission priority, so a lowered ceiling never strands either forge.
                slot["only"] = list(MAINTENANCE_STAGES)
            # The both-forge slots after them run every stage: PR work on either forge first, then
            # roadmap authoring on Forgejo when neither forge has claimable PR work. The preferences
            # below cover the lowest slots of both kinds together.
            if n < config.get("github_first_workers", 0):
                # The lowest slots walk GitHub's landing tiers before Forgejo's, so GitHub
                # fixes drain while the other slots take Forgejo's re-reviews first.
                slot["prefer_forge"] = "github"
            elif n < config.get("github_first_workers", 0) + config.get("review_first_workers", 0):
                # The next both-forge slots offer re-reviews and first reviews before rebases and
                # fixes, so approvals keep reaching the queue while long rebases hold the others.
                slot["review_first"] = True
            elif n < (config.get("github_first_workers", 0) + config.get("review_first_workers", 0)
                      + config.get("forgejo_first_workers", 0)):
                # The slots after those walk Forgejo's landing tiers before GitHub's, so Forgejo
                # work keeps moving while GitHub's per-account posting limit holds GitHub reviews.
                slot["prefer_forge"] = "forgejo"
        elif wid in routed:
            slot.update(github=False, forgejo=True, new_pr_forge="forgejo")
        if wid in disabled:
            slot["enabled"] = False
        placed += 1
        definitions.append((wid, slot, group))
    return definitions, order


def manifest_signature():
    """Identifies the workers.toml on disk; every write replaces the file."""
    path = config_dir() / "workers.toml"
    try:
        stat = path.stat()
    except FileNotFoundError:
        return (str(path),)
    return str(path), stat.st_ino, stat.st_mtime_ns, stat.st_size


# The SUMMARY_KEYS of each written definition, and the last plan written,
# each kept with the manifest signature (and saved configuration) it was built
# from.
_manifest = dict(signature=None, workers=[], roles={}, shared_attempts=False)
_written = dict(key=None, ids=[], shared=False, kinds={}, finishing=[])
# What a later layout reads back from a written definition: its place, agent, whether
# it is disabled, and each slot-group key.
ROUTING_KEYS = ("github", "forgejo", "new_pr_forge", "prefer_forge", "review_first")
SUMMARY_KEYS = ("id", "agent", "enabled", *ROUTING_KEYS, *(name for name, *_ in slot_groups.KEYS.values()))


def written_workers():
    """The SUMMARY_KEYS of each definition in workers.toml.

    Other processes share them through a summary keyed by the manifest's
    signature, which any change to the file (a hand edit included) invalidates;
    without a matching summary the file is parsed and the summary rewritten.
    """
    import tomllib

    signature = manifest_signature()
    if _manifest["signature"] == signature:
        return _manifest["workers"]
    try:
        summary = read(state_dir() / "worker-summary.json", {})
    except FleetError:
        summary = {}
    workers = summary.get("workers")
    shared = summary.get("shared_attempts")
    current = summary.get("signature") == list(signature) and summary.get("keys") == list(SUMMARY_KEYS)
    if current and isinstance(workers, list) and isinstance(shared, bool) and all(
        isinstance(w, dict) and isinstance(w.get("id"), str) and set(w) <= set(SUMMARY_KEYS) for w in workers
    ):
        remember_manifest(signature, workers, share=False, shared_attempts=shared)
    else:
        path = config_dir() / "workers.toml"
        parsed = tomllib.loads(path.read_text(encoding="utf-8")).get("workers", []) if signature[1:] else []
        remember_manifest(signature, parsed, share=manifest_signature() == signature)
    return _manifest["workers"]


def remember_manifest(signature, workers, share=True, shared_attempts=None):
    if shared_attempts is None:
        # Whether the definitions already carry the shared attempt default (shared_attempts_ready).
        shared_attempts = any(SHARED_ATTEMPTS_ENV in (w.get("env") or {}) for w in workers)
    workers = [{key: w[key] for key in SUMMARY_KEYS if key in w} for w in workers]
    roles = {w["id"]: (w.get("agent", "auto"), w.get("only", [])) for w in workers}
    _manifest.update(signature=signature, workers=workers, roles=roles, shared_attempts=shared_attempts)
    if share:
        atomic(state_dir() / "worker-summary.json",
               dict(signature=list(signature), keys=list(SUMMARY_KEYS), workers=workers, shared_attempts=shared_attempts))


def written_roles():
    """(agent, phases) of each worker definition the manager reads now."""
    written_workers()
    return _manifest["roles"]


def worker_config(config):
    # Serialize controller and operator rewrites, and never restore an old label policy.
    # enable() writes definitions beside the controller. Under the definitions lock
    # (always taken second) the saved configuration replaces the caller's snapshot,
    # and holds, admission revocation and the controller's publication serialize.
    with locked(config_dir() / "worker-policy.lock"), locked(state_dir() / "worker-definitions.lock"):
        return write_worker_config(dict(config, **host_config()))


def write_worker_config(config):
    # Existing worker definitions and the operator's manager are never rewritten.
    statuses = worker_statuses()
    preserve = config["workers_enabled"] or any(w.get("alive") for w in statuses)
    settings = json.dumps(config, sort_keys=True, default=str), preserve
    # A worker outside every group that was left to finish its round is disabled once it rests.
    current = (_written["key"] == (*settings, manifest_signature())
               and not resting_workers(_written["finishing"], statuses))
    if current and _written["shared"]:
        return list(_written["ids"])
    # An install's workers act as one account, so they share one repair attempt budget per PR. It
    # lives in each definition, not the manager's environment, so the changed spec replaces workers
    # that outlive a manager restart. worker_env overrides it; an empty value turns sharing off.
    # Definitions written without it are asked again on every call, until the manager can take it.
    env = config.get("worker_env") or {}
    shared = SHARED_ATTEMPTS_ENV in env or shared_attempts_ready()
    if current and not shared:
        return list(_written["ids"])
    if shared and SHARED_ATTEMPTS_ENV not in env:
        # definition_env names it in each definition.
        (state_dir() / "worker-attempts").mkdir(parents=True, exist_ok=True, mode=0o700)
    if config.get("roadmap_targets"):
        targets.require_support()
    if config.get("goal"):
        goal.support()
    definitions, ids = worker_plan(config, shared, statuses)
    before = written_roles()
    changed = {wid for wid, fields, _ in definitions
               if wid in before and before[wid] != (fields["agent"], fields.get("only", []))}
    if changed:
        pending = set(read(state_dir() / "unapplied-workers.json", {}).get("workers", []))
        atomic(state_dir() / "unapplied-workers.json", dict(workers=sorted(pending | changed)))
        # Under the admission lock, like every write of admission.json: the heartbeat renews only
        # the decision it finds there, so it never puts a revoked worker back.
        with admission_lock():
            admission = read(state_dir() / "admission.json")
            if admission and changed & set(admission.get("workers", [])):
                focused = admission.get("roadmap_focus") or {}
                if focused.get("fractional_worker") in changed:
                    focused["fractional_worker"] = None
                if "workers" in focused:
                    focused["workers"] = [w for w in focused["workers"] if w not in changed]
                atomic(state_dir() / "admission.json",
                       dict(admission, workers=[w for w in admission["workers"] if w not in changed]))
    lines = ["version = 1"]
    for wid, fields, _ in definitions:
        lines += ["", "[[workers]]", "id = " + json.dumps(wid)]
        for key, value in fields.items():
            if isinstance(value, dict):
                pairs = ", ".join(f"{toml_value(k)} = {toml_value(v)}" for k, v in value.items())
                lines.append(key + " = { " + pairs + " }")
            elif isinstance(value, list):
                lines.append(key + " = [" + ", ".join(toml_value(v) for v in value) + "]")
            elif value is not None:
                lines.append(key + " = " + (str(value).lower() if isinstance(value, bool) else toml_value(value)))
    # Every definition shares the profile's claude_billing and env table; slot groups vary agent and phases.
    record_claude_sources(definitions[0][1], ids)
    path = config_dir() / "workers.toml"
    if not (path.exists() and path.read_text(encoding="utf-8") == "\n".join(lines) + "\n"):
        temporary = path.with_suffix(".tmp")
        temporary.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    signature = manifest_signature()
    # The definitions just rendered are what parsing the file would return.
    remember_manifest(signature, [dict(id=wid, **{k: v for k, v in fields.items() if v is not None})
                                  for wid, fields, _ in definitions])
    finishing = [wid for wid, fields, group in definitions
                 if config.get("slots") and group is None and "enabled" not in fields]
    # Workers with identical definitions and slot group are interchangeable for admission (allot).
    kinds = {wid: json.dumps([fields, group], sort_keys=True, default=str) for wid, fields, group in definitions}
    _written.update(key=(*settings, signature), ids=list(ids), shared=shared, kinds=kinds, finishing=finishing)
    return ids


def worker_kinds():
    """Each written worker's definition kind, for `allot`; empty before this process wrote any."""
    return dict(_written["kinds"])


def maintenance_workers():
    """Written ids whose phases leave out roadmap rounds, where roadmap focus has nothing to steer."""
    return {wid for wid, (_, only) in written_roles().items() if only and "roadmap" not in only}


def unapplied_workers():
    """Ids not yet confirmed to run the agent and phases written for them.

    The manager reads definitions once per pass and may launch, or keep
    polling admission with, the previous ones; an id whose agent or phases
    were rewritten stays out until its live status shows the new ones.
    """
    with locked(state_dir() / "worker-definitions.lock"):
        return acknowledge_workers()


def acknowledge_workers():
    path = state_dir() / "unapplied-workers.json"
    pending = set(read(path, {}).get("workers", []))
    held = set()
    for wid, wanted in written_roles().items():
        status = read(state_dir() / "workers" / f"{wid}.json", {})
        # applied_spec omits agent "auto" and an empty phase list; workers older
        # than it publish both fields beside it, and the oldest neither.
        applied = status.get("applied_spec")
        known = isinstance(applied, dict) or "agent" in status or "only" in status
        applied = applied if isinstance(applied, dict) else status
        running = (applied.get("agent", "auto"), applied.get("only", []))
        if status.get("alive") and (running == wanted or not known):
            pending.discard(wid)
        elif wid in pending or status.get("alive"):
            held.add(wid)
    pending &= held
    if pending != set(read(path, {}).get("workers", [])):
        atomic(path, dict(workers=sorted(pending)))
    return held


def loadable_workers(config):
    """Raise unless every definition this configuration writes passes the worker's checks.

    Writers check it again on the merged configuration inside update_host's lock,
    so a concurrent profile or group change cannot save an incompatible pair.
    """
    worker_fields(config)
    if config.get("slots"):
        if config.get("maintenance_workers"):
            raise FleetError("Maintenance workers and slot groups both set work phases; clear --maintenance-workers "
                             "and give those slots a group with the maintenance roles instead")
        slot_groups.layout(config, [], worker_fields)


def configure_slots(payload):
    """Show or replace the slot groups. Definitions follow on the controller's next pass."""
    config = host_config()
    if payload.get("clear"):
        config = update_host(slots=None)
    elif payload.get("groups") is not None:
        groups = slot_groups.validate(payload["groups"])
        loadable_workers(dict(config, slots=groups))
        config = update_host(slots=groups, validate=loadable_workers)
    groups = config.get("slots")
    result = dict(slots=groups, max_workers=config["max_workers"])
    if groups:
        definitions, _ = worker_plan(config)
        admitted = read(state_dir() / "admission.json", {}).get("workers", [])
        result["slots"] = []
        for index, group in enumerate(groups):
            workers = [wid for wid, _, placed in definitions if placed == index]
            result["slots"].append(dict(group, workers=workers, admitted=len(set(workers) & set(admitted))))
        outside = [(wid, fields) for wid, fields, placed in definitions if placed is None]
        if outside:
            result["outside"] = dict(
                stopped=[wid for wid, fields in outside if fields.get("enabled") is False],
                finishing=[wid for wid, fields in outside if fields.get("enabled") is not False])
        total = sum(group["count"] for group in groups)
        if config["max_workers"] < total:
            result["detail"] = (f"The worker ceiling admits {config['max_workers']} of these {total} slots, "
                                "each group in proportion; raise it with workers --max")
    return result


WORKER_OOM_SCORE_ADJ = 500
PROC = Path("/proc")


def worker_path():
    """The worker manager's PATH: the controller's, with ~/.local/bin first when it is missing.

    User-installed agent CLIs (the native Claude Code installer, uv tools) live in ~/.local/bin, and
    must win over an older system package of the same name. A PATH that already lists it keeps its order."""
    path = os.environ.get("PATH", "/usr/bin:/bin")
    local = str(Path.home() / ".local/bin")
    return path if local in path.split(os.pathsep) else local + os.pathsep + path


@hostos.linux
def start_workers():
    root = RUNNING_RELEASE
    argv = " ".join(unit_argument(a) for a in [*command(), "run-workers"])
    target = units() / "tauceti-fleet-workers.service"
    target.write_text(
        "[Unit]\nDescription=TauCeti fleet worker manager\n[Service]\nType=simple\n"
        "Slice=tauceti-fleet-workers.slice\nExecStart="
        + argv
        + "\nEnvironment="
        + unit_argument("PYTHONPATH=" + root)
        # systemd's default PATH lacks ~/.local/bin, where doctor finds uvx and bubble from the installing shell.
        + "\nEnvironment="
        + unit_argument("PATH=" + worker_path())
        + "\nLimitNOFILE=65536\nRestart=on-failure\nRestartSec=10\nTimeoutStopSec=30\nOOMPolicy=continue\nOOMScoreAdjust=100\n"
    )
    run(["systemctl", "--user", "daemon-reload"])
    run(["systemctl", "--user", "start", target.name])
    from . import subscription_usage

    # A manager kept running across a live update never reruns run_workers(), so read
    # each setting that did not record what it launched with from the manager's own
    # environment, which also carries unit-level settings and needs no unquoting.
    names = [name for name in subscription_usage.LAUNCH_RECORDS if not subscription_usage.launch_record(name).exists()]
    if not names:
        return
    manager = run(["systemctl", "--user", "show", "--property=MainPID", "--value", target.name], check=False)
    pid = manager.stdout.strip() if manager.returncode == 0 and isinstance(manager.stdout, str) else ""
    if not pid.isdigit() or pid == "0":
        return
    try:
        entries = (PROC / pid / "environ").read_bytes().split(b"\0")
    except OSError:
        return
    found = {}
    for entry in entries:
        name, _, value = map(os.fsdecode, entry.partition(b"="))
        if name in names:
            found.setdefault(name, value)
    subscription_usage.record_launch_environment(found, names)


@hostos.linux
def stop_workers():
    # A manager-service stop no longer contains all workers. Slice stop
    # includes scopes, manager survivors, and direct-launch fallback work.
    run(["systemctl", "--user", "stop", "tauceti-fleet-workers.slice"], timeout=45)


def manager_ping():
    """Read capabilities from the live manager, rather than its installed replacement."""
    path = state_dir() / "worker-runtime/manager.sock"
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(2)
            client.connect(str(path))
            client.sendall(b'{"action":"ping"}\n')
            reply = json.loads(client.makefile("rb").readline(65537))
            return reply if isinstance(reply, dict) and reply.get("ok") else {}
    except (OSError, ValueError):
        return {}


def manager_environment():
    return dict(
        TAUCETI_WORKERS_STATE_DIR=str(state_dir() / "workers"),
        TAUCETI_RUNTIME_DIR=str(state_dir() / "worker-runtime"),
        TAUCETI_DATA_HOME=str(worker_data_home()),
    )


def run_workers():
    config = host_config()
    os.environ["PATH"] = str(data_dir() / "bin") + os.pathsep + os.environ.get("PATH", "/usr/bin:/bin")
    os.environ.update(
        TAUCETI_FLEET_ADMISSION_FILE=str(state_dir() / "admission.json"),
        TAUCETI_FLEET_MACHINE_ID=config["machine_id"],
        TAUCETI_FLEET_EVENTS=str(state_dir() / "worker-events.jsonl"),
        **manager_environment(),
        TAUCETI_WORKER_SLICE="tauceti-fleet-workers.slice",
        # The manager runs at the user manager's floor (100). Each worker
        # wrapper raises itself before starting rounds, so workers stay the
        # preferred victims ahead of CI guests (200) without the supervisor.
        TAUCETI_WORKER_OOM_SCORE_ADJ=str(WORKER_OOM_SCORE_ADJ),
    )
    # Historical PRs can belong to workers no longer in workers.toml. Give the
    # manager the host's client context as well as each current worker's spec.
    for field in ("github_state_url", "github_state_token_file"):
        if config.get(field):
            os.environ["TAUCETI_" + field.upper()] = config[field]
    token = Path(config["github_token_file"]).read_text().strip()
    os.environ["GH_TOKEN"] = token
    gh_config = state_dir() / "gh"
    gh_config.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.environ["GH_CONFIG_DIR"] = str(gh_config)
    # Keep the pre-existing per-user budget location even though fleet workers
    # have separate checkout/state/runtime directories.
    os.environ.setdefault("TAUCETI_BUDGET_DIR", str(budget_path()))
    from . import subscription_usage

    subscription_usage.record_launch_environment()
    binary = executable("tauceti")
    if not binary:
        raise FleetError("Pinned worker runtime is unavailable; run prepare")
    binary = str(Path(binary).resolve())
    atomic(state_dir() / "worker-manager.json", dict(binary=binary, github_token_sha256=token_digest(token)))
    os.execv(binary, [binary, "workers", "--config", str(config_dir() / "workers.toml"), "manager"])


def token_digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


@hostos.linux
def manager_active():
    return not run(["systemctl", "--user", "is-active", "--quiet", "tauceti-fleet-workers.service"], check=False, timeout=2).returncode


@hostos.linux
def manager_process():
    """The running manager's argv and environment (None when unreadable), or None when its service
    process cannot be identified."""
    result = run(["systemctl", "--user", "show", "-p", "MainPID", "--value", "tauceti-fleet-workers.service"], check=False, timeout=2)
    pid = result.stdout.strip() if result.returncode == 0 else ""
    if not pid.isdigit() or pid == "0":
        return None
    try:
        argv = [os.fsdecode(a) for a in Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0") if a]
    except OSError:
        return None
    try:
        environ = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
    except OSError:
        return argv, None
    return argv, dict(os.fsdecode(e).split("=", 1) for e in environ if b"=" in e)


def worker_definition_env(wid):
    """The `env` table of this worker's definition in workers.toml, which the manager lays over its own."""
    import tomllib

    try:
        specs = tomllib.loads((config_dir() / "workers.toml").read_text(encoding="utf-8")).get("workers", [])
    except (OSError, ValueError) as exc:
        raise FleetError(f"Cannot read the worker definitions: {type(exc).__name__}") from None
    spec = next((s for s in specs if s.get("id") == wid), None)
    if spec is None:
        raise FleetError(f"Worker {wid} has no definition in workers.toml")
    return {str(k): str(v) for k, v in (spec.get("env") or {}).items()}


def running_manager():
    """The runtime, environment and token digest of the running manager, read from its process before
    its start record. The record holds no environment, so `environ` is None unless the process shows it."""
    recorded = read(state_dir() / "worker-manager.json", {})
    argv, environ = manager_process() or ([], None)
    binary = next((argv[i - 1] for i in range(1, len(argv)) if argv[i] == "workers" and Path(argv[i - 1]).name == "tauceti"), None)
    token = (environ or {}).get("GH_TOKEN")
    return dict(binary=binary or recorded.get("binary"), environ=environ,
                github_token_sha256=token_digest(token) if token else recorded.get("github_token_sha256"))


RESTART_MANAGER = (
    "on the host run `systemctl --user restart tauceti-fleet-workers.service`, then clear the halt again. "
    "Workers in their own scopes keep running and the new manager adopts them; a worker whose status shows "
    "degraded isolation runs inside the manager's service and its round ends with it"
)


# What to put right before clearing a halt, by the worker's reason and the forge it names.
HALT_REMEDY = {
    "identity-mismatch": dict(
        github="Give the host a GitHub credential of the account github_account names, or correct github_account",
        forgejo="Write a token of the Forgejo user TAUCETI_FORGEJO_USER_ID names to the file "
                "TAUCETI_FORGEJO_TOKEN_FILE names on the host, or correct the user ID"),
    "invalid-credentials": dict(
        github="Replace the host's GitHub token (github_token_file, or the stored gh credential)",
        forgejo="Issue a new Forgejo token for the worker's user and write it to the file "
                "TAUCETI_FORGEJO_TOKEN_FILE names on the host"),
    "account-halt": dict(
        github="Have GitHub lift the suspension or lock on the worker's account",
        forgejo="Have the Forgejo instance's administrator reinstate the worker's user, "
                "or give its token the read:user scope"),
}
FORGE_NAMES = dict(github="GitHub", forgejo="Forgejo")


def halt_forge(reason):
    """The forge and verdict of a halt reason such as `forgejo:invalid-credentials`."""
    # A worker release before Forgejo identity checks names GitHub's reasons without the forge.
    forge, _, verdict = str(reason or "").rpartition(":")
    return forge or "github", verdict


def reported_halt_file(wid, workers_config):
    """Whether the worker's runner, launched from this configuration, reported the halt record it
    stopped on. `tauceti workers clear-halt` removes that file whatever its caller's environment,
    and otherwise falls back to `work --clear-halt` in that environment."""
    status = read(state_dir() / "workers" / f"{wid}.json", {})
    path = status.get("halt_file")
    return (isinstance(path, str) and status.get("workers_config") == str(Path(workers_config).expanduser().resolve())
            and Path(path).is_absolute() and Path(path).name == "halt.json" and Path(path).parent.name == wid)


def clear_halt(worker=None):
    reasons = {w["id"]: w.get("halt_reason") for w in worker_statuses() if w.get("state") == "halted"}
    halted = list(reasons)
    if worker is not None and worker not in halted:
        raise FleetError(f"Worker {worker} is not halted")
    cleared = [worker] if worker else halted
    if not cleared:
        return dict(cleared=[], detail="No worker on this host is halted")
    # `workers restart` starts a manager of its own, outside the worker slice, when it finds none.
    if run(["systemctl", "--user", "is-active", "--quiet", "tauceti-fleet-workers.service"], check=False).returncode:
        raise FleetError("The worker manager is not running; enable workers before clearing a halt")
    # A worker keeps its halt record beside the runtime it runs from, and a live update leaves the
    # running manager on the runtime it started with, so clear with that one.
    manager = running_manager()
    binary = manager.get("binary")
    if not binary:
        raise FleetError("Cannot tell which worker runtime the running manager uses; " + RESTART_MANAGER)
    # Restarted workers inherit GH_TOKEN from the manager, which read the token file once. A Forgejo
    # source reads TAUCETI_FORGEJO_TOKEN_FILE at every identity check, so the worker's restart suffices.
    github = [wid for wid in cleared if halt_forge(reasons[wid])[0] == "github"]
    token_file = host_config().get("github_token_file") if github else None
    try:
        current = token_file and token_digest(Path(token_file).read_text().strip())
    except OSError as exc:
        raise FleetError(f"Cannot read {token_file}: {type(exc).__name__}; repair it before clearing a halt") from None
    if current and manager.get("github_token_sha256") != current:
        raise FleetError(f"{token_file} differs from the token the worker manager started with, which "
                         f"{', '.join(github)} would restart with; " + RESTART_MANAGER)
    # A worker resolves its halt record's data root (TAUCETI_LEGACY_DATA_ROOT, XDG_DATA_HOME, ...) from
    # the manager's environment under its definition's `env`. The commands run in the manager's
    # environment in place of this process's, so a root set only for Fleet cannot redirect a clear.
    environ = manager["environ"]
    env = {**manager_environment(), **environ} if environ is not None else {**os.environ, **manager_environment()}
    workers_config = config_dir() / "workers.toml"
    managed = run([binary, "workers", "clear-halt", "--help"], env=env, check=False).returncode == 0
    # The worker's own clear removes the record its runner reported; `work --clear-halt`, and the
    # worker's own clear for a runner that reported none, find the record from the environment
    # alone, so without the manager's they could clear another root's.
    unreported = [wid for wid in cleared if not (managed and reported_halt_file(wid, workers_config))]
    if unreported and environ is None:
        raise FleetError("Cannot read the running manager's environment, which decides where a worker keeps "
                         "its halt record unless its runner reported the record; on the host run `tauceti work "
                         "--worker-id ID --clear-halt` in the manager's environment, then `tauceti workers restart ID`, "
                         "for " + ", ".join(sorted(unreported)))
    definitions = {} if managed else {wid: worker_definition_env(wid) for wid in cleared}
    for wid in cleared:
        if managed:
            run([binary, "workers", "--config", workers_config, "clear-halt", wid], env=env)
        else:
            run([binary, "work", "--worker-id", wid, "--clear-halt"], env={**env, **definitions[wid]})
        run([binary, "workers", "--config", workers_config, "restart", wid], env=env, timeout=60)
    return dict(cleared=cleared, detail="Halt records removed and workers restarted; a worker whose account is still wrong halts again")


class CapOnlyChanged(Exception):
    """The saved configuration no longer qualifies a PR guest cap change for enable's cap-only path."""


# The CI settings enable persists before launch.
ENABLE_PERSISTED = ("ci_kinds", "ci_max_jobs", "ci_vcpus", "ci_memory_gib", "ci_disk_gib", "ci_memory_budget_gib")


def enable(**options):
    """Activate roles; see _enable. One enable runs at a time on a host.

    Only enable changes the CI budget, so with enables serialized no budget change can
    land between a PR guest cap's check and the slice write it is checked for. This lock
    is enable's own, not host.json's: the admission heartbeat reads host.json every few
    seconds and must never wait on enable's systemd calls.
    """
    with locked(state_dir() / "enable.lock"):
        return _enable(**options)


def _enable(*, ci=None, workers=False, maximum=None, vcpus=None, memory_gib=None, disk_gib=None, memory_budget_gib=None,
            pr_memory_gib=None, _full=False):
    config = host_config()
    if ci and not config["ci_allowed"]:
        raise FleetError("This host was deployed with --no-ci; reconfigure its role first")
    narrowing = False
    check_cap = (lambda value: None)
    explicit_cap = False
    if ci:
        proposed = capacity.settings(config, ci=ci, maximum=maximum, vcpus=vcpus, memory_gib=memory_gib, disk_gib=disk_gib,
                                     memory_budget_gib=memory_budget_gib, pr_memory_gib=pr_memory_gib)
        # Like a new disk size, a PR guest cap needs no drain: each guest is sized when it
        # boots, so it reaches every PR slot as its current one-job guest retires. A cap
        # given here is checked, now and again under the host lock against what is then
        # saved; a saved one never blocks (an invalid one is ignored, and doctor warns).
        if pr_memory_gib is not None and proposed.get("ci_pr_memory_gib") is not None:
            caps = resources()
            explicit_cap = True
            capacity.check_pr_memory_cap(proposed, caps)
            check_cap = lambda value: capacity.check_pr_memory_cap(value, caps)  # noqa: E731

        def others(value):
            # Effective classes and job count: settings fills in defaults a host may not store.
            return ({k: v for k, v in value.items() if k not in ("ci_pr_memory_gib", "ci_kinds", "ci_max_jobs")},
                    capacity.kinds(value), capacity.jobs(value))

        def cap_only(value):
            return (pr_memory_gib is not None and not workers and value["ci_enabled"] and not value.get("draining")
                    and others(proposed) == others(value))

        if not _full and cap_only(config):
            # Only the cap changes on an enabled host: persist it alone, reinstalling and
            # restarting nothing (the pressure publisher keeps its wait history). Under the
            # lock the saved configuration must still qualify; if another enable changed it
            # meanwhile, this one takes the full path below instead.
            def still_cap_only(value):
                if not cap_only(value):
                    raise CapOnlyChanged
                check_cap(value)

            try:
                value = update_host(validate=still_cap_only, ci_pr_memory_gib=proposed["ci_pr_memory_gib"])
            except CapOnlyChanged:
                return _enable(ci=ci, workers=workers, maximum=maximum, vcpus=vcpus, memory_gib=memory_gib,
                              disk_gib=disk_gib, memory_budget_gib=memory_budget_gib, pr_memory_gib=pr_memory_gib,
                              _full=True)
            event("ci_pr_memory_cap_setting", value=value["ci_pr_memory_gib"])
            return enable_result(value)
        changed = any(proposed.get(k) != config.get(k) for k in ("ci_kinds", "ci_max_jobs", "ci_vcpus", "ci_memory_gib", "ci_disk_gib"))
        # The controller reads the slot count every iteration and admits added
        # slots independently. Existing guests need neither retirement nor a
        # controller restart when their shape and labels remain unchanged.
        # Each guest creates its own disk when it starts, so a new disk size
        # reaches every slot as its current one-job guest retires.
        growing = (
            capacity.jobs(proposed) >= capacity.jobs(config)
            and capacity.kinds(proposed) == capacity.kinds(config)
            and all(proposed.get(k) == config.get(k) for k in ("ci_vcpus", "ci_memory_gib"))
        )
        # Dropping PR from a host with a staging reservation is live too: the
        # reserved and protected guests keep their shape and labels, and the
        # other slots retire their runners as their jobs finish.
        narrowing = (
            capacity.kinds(config) == ["pr", "staging"] and capacity.kinds(proposed) == ["staging"]
            and capacity.staging_slots(config) > 0 and capacity.jobs(proposed) == capacity.jobs(config)
            and all(proposed.get(k) == config.get(k) for k in ("ci_vcpus", "ci_memory_gib", "ci_disk_gib"))
        )
        # Adding PR to a staging-only host is the mirror image when no running
        # guest changes class: the host has a staging reservation (its other
        # ordinary slots are empty) or every current slot is protected. Reserved
        # and protected slots keep their shape, labels and CPU weight, and the
        # other slots start PR-and-staging guests. A leftover staging guest in
        # such a slot finishes its one job first.
        widening = (
            capacity.kinds(config) == ["staging"] and capacity.kinds(proposed) == ["pr", "staging"]
            and (capacity.staging_slots(config) > 0
                 or set(range(capacity.jobs(config))) <= set(capacity.protected_slots(config)))
            and capacity.staging_slots(proposed) == capacity.staging_slots(config)
            and capacity.jobs(proposed) >= capacity.jobs(config)
            and all(proposed.get(k) == config.get(k) for k in ("ci_vcpus", "ci_memory_gib", "ci_disk_gib"))
        )
        # Infra slots must stay the contiguous tail (capacity.with_infra_slots):
        # a different count here would leave them below an ordinary slot.
        if (capacity.jobs(proposed) != capacity.jobs(config) and capacity.infra_slots(config)
                and capacity.infra_slots(proposed) != list(range(capacity.pr_jobs(proposed), capacity.jobs(proposed)))):
            raise FleetError("This host has infra slots; change its slot count with infra-slots --pr-slots")
        # Running workers need no drain: write_slices refuses a CI budget that
        # leaves them too little memory, and no CI guest exists to retire.
        if changed and not (growing or narrowing or widening) and not ci_role_idle(config):
            raise FleetError("Drain this host and wait for every CI slot to retire before changing its CI classes or capacity")
        # Only a live back-out on an enabled, admitting host skips a check, and
        # only the memory one: a disabled or draining host is being activated
        # and keeps every readiness check.
        # A raised CI memory budget is not a reduction, so it keeps the check.
        narrowing = (changed and narrowing and config["ci_enabled"] and not config.get("draining")
                     and proposed.get("ci_memory_budget_gib") == config.get("ci_memory_budget_gib"))
        config = proposed
    result = doctor(config)
    for role, requested in (("ci", ci), ("workers", workers)):
        if requested and result["readiness"][role] == "blocked":
            reasons = [c["name"] for c in result["checks"] if role in c["roles"] and c["status"] == "blocked"]
            # Dropping PR only lowers CI load, so a busy host (low available
            # memory) must not block the live back-out.
            if not (role == "ci" and narrowing and reasons == ["available-memory-headroom"]):
                raise FleetError(f"Cannot enable {role}: {', '.join(reasons)}. Run doctor for remedies")
    if ci:
        capacity.authorize(config, github.capacity_policy(config))
        if not (data_dir() / "images/prepared.json").exists():
            raise FleetError("CI image missing; run prepare before enable --ci")
        native_runner.prepare_for_ci(config)
    if ci and explicit_cap:
        # The cap against what enable will save, merged with what another command may have
        # saved meanwhile, before any slice is written, so a refusal leaves the slices as
        # they were; the locked write below checks it again.
        check_cap(dict(host_config(), **{k: config[k] for k in ENABLE_PERSISTED if k in config},
                       ci_pr_memory_gib=config.get("ci_pr_memory_gib")))
    write_slices(dict(config, workers_enabled=config["workers_enabled"] or workers), resources())
    worker_config(config)
    if ci:
        # Persist the policy before launch, so crash recovery never loses the
        # admission ceiling or tries to replace these guests with the old shape.
        update_host(validate=lambda value: (capacity.staging_slots(value), check_cap(value)),
                    **{k: config[k] for k in ENABLE_PERSISTED if k in config},
                    # Written only when given, so an overlapping enable cannot restore a cap
                    # another call has just changed.
                    **({"ci_pr_memory_gib": config["ci_pr_memory_gib"]} if pr_memory_gib is not None else {}))
        if not config["ci_enabled"] and not vm.outstanding():
            # Verify registration once. The controller admits remaining slots
            # independently, so a later startup error cannot leave a half-enabled role.
            vm.start(dict(config, ci_slot=0))
    value = update_host(
        ci_enabled=config["ci_enabled"] or bool(ci), workers_enabled=config["workers_enabled"] or workers, draining=False
    )
    install_service(restart=False)
    # The usual enable command also provisions read-only telemetry. The broker
    # supplies its approved alias; volunteers need no additional setup command.
    if value.get("ci_broker_url"):
        try:
            from .monitoring import install_local
            install_local()
        except (FleetError, OSError, ValueError):
            print("tauceti-fleet: monitoring setup unavailable; host work remains enabled", file=sys.stderr)
    return enable_result(value)


def enable_result(value):
    """enable's response, with the persisted PR guest cap (None for none)."""
    return dict(ci_enabled=value["ci_enabled"], workers_enabled=value["workers_enabled"],
                ci_kinds=capacity.kinds(value), ci_max_jobs=capacity.jobs(value),
                ci_memory_budget_gib=capacity.memory_budget_gib(value),
                ci_pr_memory_gib=value.get("ci_pr_memory_gib"))


def set_nightly_yield(setting):
    """Show, or switch live, whether PR slots yield to this host's nightly slot.

    Only future guests are affected: a running build finishes, and no admission,
    guest or slot count changes. `setting` is "on", "off" or None (show).
    """
    if setting is not None:
        if setting not in ("on", "off"):
            raise FleetError("Choose --on or --off")
        update_host(validate=capacity.validate_nightly_yield, **{capacity.NIGHTLY_YIELD: setting == "on"})
        event("ci_nightly_yield_setting", value=setting)
    config = host_config()
    return dict(ci_pr_yields_to_nightly=capacity.nightly_yield(config),
                nightly_slots=capacity.nightly_slots(config),
                nightly_busy=nightly_busy(config))


def reserve_staging(maximum, memory_gib=None):
    """Change future guest classes without stopping guests or either admission role.

    ``memory_gib`` sets the reserved guests' virtual RAM (0 restores the shared CI
    ceiling); None keeps the current setting. Running guests keep their size.
    """
    config = host_config()
    changes = dict(ci_staging_slots=maximum)
    if memory_gib is not None:
        if type(memory_gib) is not int or not 0 <= memory_gib <= 4096:
            raise FleetError("The staging guest memory must be an integer from 0 to 4096 GiB")
        changes["ci_staging_memory_gib"] = memory_gib or None
    proposed = dict(config, **changes)

    def validate(value):
        capacity.staging_slots(value)
        capacity.staging_memory_gib(value)

    validate(proposed)
    if config["ci_enabled"]:
        native_runner.prepare_for_ci(proposed)
    value = update_host(validate=validate, **changes)
    staging_memory = capacity.staging_memory_gib(value)
    pending = []
    for index in range(maximum):
        guest = read(vm.slot_file({"ci_slot": index}, "vm.json"), {})
        if guest and (guest.get("ci_kinds", capacity.kinds(config)) != ["staging"]
                      or (guest.get("memory_gib") is not None and not native_runner.is_native(guest)
                          and guest["memory_gib"] != capacity.guest_shape(capacity.for_slot(value, index))["memory_gib"])):
            pending.append(index)
        elif not guest:
            intent = read(vm.slot_file({"ci_slot": index}, "ci-registration.json"), {})
            if intent and intent.get("ci_kinds") != ["staging"]:
                pending.append(index)
    event("ci_staging_reservation", staging_slots=maximum, staging_memory_gib=staging_memory, pending_slots=pending)
    return dict(ci_staging_slots=maximum, ci_staging_memory_gib=staging_memory, ci_max_jobs=capacity.jobs(value),
                ci_enabled=value["ci_enabled"], workers_enabled=value["workers_enabled"],
                pending_slots=pending)


def set_infra_slots(count, pr=None):
    """Run `count` infra slots above the PR slots, optionally resizing the PR slots to `pr`.

    Both change in one step, so the autoscaler never sees the host without its
    infra slots. Added slots start on the controller's next loop; removed ones
    finish their job. A slot that moves between PR and infra takes its new class
    once its current guest finishes its job or, if idle, at once.
    """
    config = host_config()
    if not config.get("ci_broker_url"):
        raise FleetError("Infra slots register through the CI broker; enroll this host first")
    policy = github.capacity_policy(config)
    group = (policy.get("groups") or {}).get("infra")
    proposed = capacity.with_infra_slots(config, count, group, pr)
    capacity.authorize(proposed, policy)
    if config["ci_enabled"]:
        native_runner.prepare_for_ci(proposed)
    # Recompute from the locked current file: the autoscaler may write meanwhile.
    value = change_host(lambda current: capacity.with_infra_slots(current, count, group, pr))
    event("ci_infra_slots", count=count, ci_max_jobs=value["ci_max_jobs"])
    return dict(infra_slots=capacity.infra_slots(value), pr_slots=capacity.pr_jobs(value),
                ci_max_jobs=capacity.jobs(value), ci_enabled=value["ci_enabled"])


def drain():
    update_host(ci_enabled=False, workers_enabled=False, draining=True)
    with admission_lock():
        atomic(
            state_dir() / "admission.json",
            dict(version=1, expires_at=time.time() + 15, workers=[], reason="host draining"),
        )
    return dict(state="draining", detail="Active work finishes; no new worker rounds or CI guests are admitted")


@hostos.linux
def cpu_sample():
    numbers = [int(v) for v in Path("/proc/stat").read_text().splitlines()[0].split()[1:9]]
    return sum(numbers), numbers[3] + numbers[4]


def worker_pool_pressure():
    return bool(memory_pressure(worker_memory(), resources()))


def set_worker_maximum(maximum, *, lease_seconds=None, validate=None):
    """Set admissions; optional short leases allow external automation to fail closed."""
    if type(maximum) is not int or not 0 <= maximum <= 4096:
        raise FleetError("Worker maximum must be an integer from 0 to 4096")
    lease = state_dir() / "worker-admission-lease.json"
    if lease_seconds is not None:
        if type(lease_seconds) is not int or not 30 <= lease_seconds <= 3600:
            raise FleetError("Admission lease must be 30 to 3600 seconds")
        # Written before the maximum, so a leased ceiling always fails closed.
        atomic(lease, dict(expires_at=time.time() + lease_seconds))
    update_host(max_workers=maximum, validate=validate)
    if lease_seconds is None:
        # Removed only once the new maximum is committed: a refused change keeps the old lease.
        lease.unlink(missing_ok=True)
    if maximum == 0:
        with admission_lock():
            atomic(
                state_dir() / "admission.json",
                dict(version=1, expires_at=time.time() + 15, workers=[], reason="new worker work paused"),
            )
    return dict(max_workers=maximum, detail="Admission ceiling; already admitted sessions finish")


def running_manager_supports(feature):
    """True or False from the running worker manager's ping; None when no manager is running.
    A manager that cannot be asked counts as unsupporting."""
    path = state_dir() / "worker-runtime/manager.sock"
    if not path.exists():
        return None
    return manager_ping().get(feature) == 1


def installed_worker_supports(feature):
    binary = executable("tauceti")
    return bool(binary) and json.loads(run([binary, "_fleet-protocol"]).stdout).get(feature) == 1


def require_worker_support(feature, description):
    if not installed_worker_supports(feature):
        raise FleetError(f"Install a Worker release supporting {description} before enabling it")
    # With no manager running, a future manager will use the installed, supporting runtime.
    if running_manager_supports(feature) is not False:
        return
    raise FleetError(f"The running worker manager does not support {description}; hand over the manager to the installed runtime without stopping worker scopes")


def require_self_tested_support():
    require_worker_support("self_tested", "--self-tested")


def require_source_selection_support():
    require_worker_support("source_selection", "Forgejo source selection")


CANONICAL_REPOSITORY = "taucetiproject/tauceti"
CANONICAL_FORGEJO_ORIGIN = "https://git.taucetiproject.org"
FORGEJO_REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


def forgejo_origin(value):
    """`value` normalised as TauCetiTools' `Forge` normalises it; refuses what `Forge` refuses."""
    from urllib.parse import urlsplit

    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        parsed = None
    loopback = parsed is not None and parsed.hostname in {"localhost", "127.0.0.1", "::1"}
    if not (parsed and parsed.hostname and (parsed.scheme == "https" or (parsed.scheme == "http" and loopback))
            and parsed.username is None and parsed.password is None and parsed.path in ("", "/")
            and not parsed.query and not parsed.fragment and not any(c.isspace() for c in value)):
        raise FleetError(f"TAUCETI_FORGEJO_ORIGIN must be an HTTPS origin with no path, not {value!r}")
    host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
    default = 443 if parsed.scheme == "https" else 80
    return f"{parsed.scheme}://{host}" + (f":{port}" if port and port != default else "")


def forgejo_credential_path(config):
    """The credential file the host's Forgejo-routed slots read, or None when no slot is routed there.

    Refuses a worker environment that TauCetiWorker's `worker_sources` refuses when such a slot starts.
    """
    tending = config.get("maintenance_workers", 0) + config.get("both_forge_workers", 0)
    if not (tending or config.get("forgejo_workers", 0)):
        return None
    env = config.get("worker_env") or {}
    if tending and env.get("TAUCETI_PR", "").strip():
        raise FleetError("TAUCETI_PR in the worker environment targets one forge, and maintenance and both-forge "
                         "slots select two; remove it or set --maintenance-workers and --both-forge-workers to 0")
    repository = env.get("TAUCETI_REPO", "TauCetiProject/TauCeti")
    canonical = repository.lower() == CANONICAL_REPOSITORY
    origin = env.get("TAUCETI_FORGEJO_ORIGIN")
    if not origin and not canonical:
        raise FleetError(f"Forgejo slots for {repository} need TAUCETI_FORGEJO_ORIGIN in the worker environment")
    origin = forgejo_origin(origin) if origin else CANONICAL_FORGEJO_ORIGIN
    name = env.get("TAUCETI_FORGEJO_REPO", repository)
    if not FORGEJO_REPOSITORY.fullmatch(name) or {".", ".."} & set(name.split("/")) or name.endswith(".git"):
        raise FleetError(f"TAUCETI_FORGEJO_REPO must name a repository as OWNER/NAME, not {name!r}")
    own = origin == CANONICAL_FORGEJO_ORIGIN and name.lower() == CANONICAL_REPOSITORY
    native_id = env.get("TAUCETI_FORGEJO_REPOSITORY_ID", "1" if own else None)
    if native_id is None or not (native_id.isascii() and native_id.isdigit() and int(native_id) >= 1):
        raise FleetError("TAUCETI_FORGEJO_REPOSITORY_ID must be the Forgejo repository's positive native ID; the "
                         "worker environment needs it for any repository but TauCeti's own")
    path = env.get("TAUCETI_FORGEJO_TOKEN_FILE")
    # The worker pins the default file before it moves each slot's $HOME only for this exact origin
    # spelling; any other resolves it under the slot's own home, where no credential is provisioned.
    pinned = canonical and env.get("TAUCETI_FORGEJO_ORIGIN", CANONICAL_FORGEJO_ORIGIN) == CANONICAL_FORGEJO_ORIGIN
    if path is None and not pinned:
        raise FleetError("Forgejo slots need TAUCETI_FORGEJO_TOKEN_FILE in the worker environment unless the "
                         f"repository is TauCeti and TAUCETI_FORGEJO_ORIGIN is unset or exactly {CANONICAL_FORGEJO_ORIGIN}")
    if path is not None and not os.path.isabs(path):
        raise FleetError("TAUCETI_FORGEJO_TOKEN_FILE must be an absolute path")
    return Path(path) if path is not None else Path.home() / ".config/tauceti-forgejo/worker-token"


def require_forgejo_credential(path=None):
    import stat

    path = path or Path.home() / ".config/tauceti-forgejo/worker-token"
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077 or info.st_size > 4097:
                raise ValueError
            token = stream.read(4097).strip()
            if not token or len(token) > 4096 or any(byte < 33 or byte > 126 for byte in token):
                raise ValueError
    except (OSError, ValueError):
        raise FleetError(f"Provision an owned, private Forgejo worker credential at {path} before enabling native slots") from None


WORKER_ENV_NAME = re.compile(r"[A-Z_][A-Z0-9_]{0,127}")


def merged_worker_env(current, changes):
    """Apply `changes` (a value sets a variable, None removes it) to the host's worker environment."""
    if not isinstance(changes, dict) or not changes:
        raise FleetError("worker_env must be a non-empty JSON object")
    env = dict(current or {})
    for name, value in changes.items():
        if not isinstance(name, str) or not WORKER_ENV_NAME.fullmatch(name):
            raise FleetError(f"Worker environment variable names are upper-case shell names, not {name!r}")
        if value is None:
            env.pop(name, None)
        elif name in WORKER_OWNED_ENV | FLEET_OWNED_ENV | CREDENTIAL_SOURCE_ENV or name.startswith("TAUCETI_FLEET_"):
            raise FleetError(f"{name} is set by the worker or Fleet, or names a login source, and cannot be a worker environment variable")
        elif not isinstance(value, str) or len(value) > 4096 or any(ord(c) < 32 for c in value):
            raise FleetError(f"Worker environment value for {name} must be a single-line string")
        else:
            env[name] = value
    return env


def set_worker_policy(payload):
    maximum = payload.get("maximum")
    local = payload.get("self_tested")
    native = payload.get("forgejo_workers")
    maintenance = payload.get("maintenance_workers")
    both = payload.get("both_forge_workers")
    github_first = payload.get("github_first_workers")
    review_first = payload.get("review_first_workers")
    forgejo_first = payload.get("forgejo_first_workers")
    environment = payload.get("worker_env")
    swap = payload.get("swap_gib")
    if (maximum is None and local is None and native is None and maintenance is None and both is None
            and github_first is None and review_first is None and forgejo_first is None and environment is None
            and swap is None):
        raise FleetError("Select a worker maximum, self-tested prompting, Forgejo, maintenance, both-forge, "
                         "GitHub-first, review-first or Forgejo-first worker count, worker environment or swap")
    if swap is not None:
        workers_swap_bytes(dict(workers_swap_gib=swap))
    if environment is not None:
        environment = merged_worker_env(host_config().get("worker_env"), environment)
    if local is not None and type(local) is not bool:
        raise FleetError("self_tested must be a boolean")
    if maximum is not None and (type(maximum) is not int or not 0 <= maximum <= 4096):
        raise FleetError("Worker maximum must be an integer from 0 to 4096")
    if native is not None:
        if type(native) is not int or not 0 <= native <= 4096:
            raise FleetError("Forgejo worker count must be an integer from 0 to 4096")
    if maintenance is not None:
        if type(maintenance) is not int or not 0 <= maintenance <= 4096:
            raise FleetError("Maintenance worker count must be an integer from 0 to 4096")
    if both is not None:
        if type(both) is not int or not 0 <= both <= 4096:
            raise FleetError("Both-forge worker count must be an integer from 0 to 4096")
    if github_first is not None:
        if type(github_first) is not int or not 0 <= github_first <= 4096:
            raise FleetError("GitHub-first worker count must be an integer from 0 to 4096")
    if review_first is not None:
        if type(review_first) is not int or not 0 <= review_first <= 4096:
            raise FleetError("Review-first worker count must be an integer from 0 to 4096")
    if forgejo_first is not None:
        if type(forgejo_first) is not int or not 0 <= forgejo_first <= 4096:
            raise FleetError("Forgejo-first worker count must be an integer from 0 to 4096")
    preferences = (github_first, review_first, forgejo_first)
    if maintenance is not None or both is not None or any(value is not None for value in preferences):
        current = dict(host_config())
        for field, value in (("maintenance_workers", maintenance), ("both_forge_workers", both),
                             ("github_first_workers", github_first), ("review_first_workers", review_first),
                             ("forgejo_first_workers", forgejo_first)):
            if value is not None:
                current[field] = value
        _preferences_within_maintenance(current)
    # Each count is held to the ceiling only when it or the maximum changes: lowering the maximum
    # elsewhere (a pause) must not block unrelated policy changes.
    forgejo_checked = maximum is not None or native is not None
    tending_checked = maximum is not None or maintenance is not None or both is not None
    current = host_config()
    ceiling = maximum if maximum is not None else current["max_workers"]
    if forgejo_checked:
        selected = native if native is not None else current.get("forgejo_workers", 0)
        if selected > ceiling:
            raise FleetError("Forgejo worker count exceeds the worker maximum; lower --forgejo-workers with --max")
    if tending_checked:
        tending = maintenance if maintenance is not None else current.get("maintenance_workers", 0)
        if tending > ceiling:
            raise FleetError("Maintenance worker count exceeds the worker maximum; lower --maintenance-workers with --max")
        _both_forge_within_maximum(dict(current, max_workers=ceiling, maintenance_workers=tending,
                                        both_forge_workers=both if both is not None
                                        else current.get("both_forge_workers", 0)))
    # Setting a count to 0 is not checked, so a host whose environment is already wrong can still
    # leave Forgejo.
    sources_checked = bool(native or maintenance or both) or environment is not None
    credential = None
    if sources_checked:
        proposed = dict(host_config())
        for field, value in (("forgejo_workers", native), ("maintenance_workers", maintenance),
                             ("both_forge_workers", both), ("worker_env", environment)):
            if value is not None:
                proposed[field] = value
        credential = forgejo_credential_path(proposed)
    if native or maintenance or both:
        require_source_selection_support()
    if credential is not None:
        require_forgejo_credential(credential)
    if github_first:
        require_worker_support("prefer_forge", "--github-first-workers")
    if review_first:
        require_worker_support("review_first", "--review-first-workers")
    if forgejo_first:
        require_worker_support("prefer_forge", "--forgejo-first-workers")
    if local is True:
        require_self_tested_support()
    current = host_config()
    spec_changes = (local is not None or native is not None or maintenance is not None or both is not None
                    or any(value is not None for value in preferences) or environment is not None)
    growing = maximum is not None and maximum > current["max_workers"]
    if current.get("roadmap_targets") and (spec_changes or growing):
        targets.require_support()  # Admission-only decreases need no definition change.
    if current.get("goal") and (spec_changes or growing):
        goal.support()
    changes = {}
    if local is not None:
        changes["self_tested"] = local
    if native is not None:
        changes["forgejo_workers"] = native
    if maintenance is not None:
        changes["maintenance_workers"] = maintenance
    if both is not None:
        changes["both_forge_workers"] = both
    if github_first is not None:
        changes["github_first_workers"] = github_first
    if review_first is not None:
        changes["review_first_workers"] = review_first
    if forgejo_first is not None:
        changes["forgejo_first_workers"] = forgejo_first
    if environment is not None:
        changes["worker_env"] = environment

    def validate(config):
        # The early checks above read an unlocked snapshot; a concurrent command may have changed
        # the counts since. Recheck under the host.json lock, against this command's own changes.
        config = {**config, **changes}
        loadable_workers(config)
        _preferences_within_maintenance(config)
        definition_env(config)
        if forgejo_checked and config.get("forgejo_workers", 0) > config["max_workers"]:
            raise FleetError("Forgejo worker count exceeds the worker maximum; lower --forgejo-workers with --max")
        if tending_checked:
            _both_forge_within_maximum(config)
        if sources_checked:
            locked = forgejo_credential_path(config)
            if locked is not None and locked != credential:
                require_forgejo_credential(locked)

    # The maximum is written first, already checked against the policy changes that follow it.
    result = set_worker_maximum(maximum, validate=validate) if maximum is not None else {}
    if changes:
        worker_fields(dict(host_config(), **changes))
        config = update_host(validate=validate, **changes)
        worker_config(config)
        result.update(changes, detail="Worker policy changes between rounds; active work continues")
    if swap is not None:
        apply_workers_swap(update_host(workers_swap_gib=swap))
        result["workers_swap_gib"] = swap
    return result


def _preferences_within_maintenance(config):
    # Also rechecked under the host.json lock: a concurrent command may have lowered the
    # maintenance or both-forge count after the early check in set_worker_policy read its snapshot.
    # The preferences apply to the lowest both-forge slots: the maintenance slots, then the
    # both-forge authoring slots after them.
    tending = config.get("maintenance_workers", 0) + config.get("both_forge_workers", 0)
    if config.get("github_first_workers", 0) > tending:
        raise FleetError("GitHub-first worker count exceeds the maintenance and both-forge worker count; "
                         "lower --github-first-workers or raise --maintenance-workers or --both-forge-workers")
    if config.get("github_first_workers", 0) + config.get("review_first_workers", 0) > tending:
        raise FleetError("GitHub-first and review-first worker counts together exceed the maintenance and both-forge "
                         "worker count; lower --review-first-workers or raise --maintenance-workers or "
                         "--both-forge-workers")
    if (config.get("github_first_workers", 0) + config.get("review_first_workers", 0)
            + config.get("forgejo_first_workers", 0) > tending):
        raise FleetError("GitHub-first, review-first and Forgejo-first worker counts together exceed the maintenance "
                         "and both-forge worker count; lower --forgejo-first-workers or raise --maintenance-workers "
                         "or --both-forge-workers")


def _both_forge_within_maximum(config):
    if config.get("maintenance_workers", 0) + config.get("both_forge_workers", 0) > config["max_workers"]:
        raise FleetError("Maintenance and both-forge worker counts together exceed the worker maximum; "
                         "lower --maintenance-workers or --both-forge-workers, or raise --max")


# Worker states that hold no work in progress.
IDLE_STATES = {"idle", "waiting-capacity", "waiting-budget", "waiting-quota", "backoff", "stopped", "exited"}

def ci_memory_relief(config):
    """Whether ordinary CI compilers may use staging's one-file RAM margin on this host.

    The pressure publisher applies it only to a guest whose compilers have waited for a
    start continuously for a while, and suspends it while a worker compiler has waited
    too long (lean_host.Publisher.step). It needs no worker pause: under nightly load
    worker admission flaps between 0 and the ceiling every few minutes and about 20 rounds
    stay in flight, so the earlier rule (paused for RAM and no round running) never held
    (tauchonki, 2 Dec 2026: 35 nightly compilers waited against 12 running). Running
    rounds lose nothing: their compilers wait at the two-file margin, a launched API
    session continues whatever worker admission says, and if already running compilers
    grow together past the shared ceiling the OOM killer takes CI first (native guests run
    with OOMScoreAdjust=1000, workers with 100), the risk staging already takes. The
    worker slice's memory.high already leaves CI one worst-case file
    (worker_cache_headroom). Hosts without workers keep the normal margin.
    """
    return bool(config["workers_enabled"])


def worker_statuses():
    values = []
    for path in (state_dir() / "workers").glob("*.json"):
        value = read(path, {})
        if value.get("id"):
            status = {k: value.get(k) for k in (
                "id", "state", "alive", "heartbeat_at", "phase", "target", "detail",
                "wrapper_pid", "scope_unit", "isolation_error", "restart_count", "agent", "log_file",
                "launch_held_since",
            )}
            # Workers without focus reporting omit the key; status must not count them as unfocused.
            if "roadmap_focus" in value:
                status["roadmap_focus"] = value["roadmap_focus"]
            if value.get("state") == "halted":
                status.update(halt_reason=value.get("halt_reason"), failure_reason=value.get("failure_reason"),
                              halt_forge=halt_forge(value["halt_reason"])[0] if value.get("halt_reason") else None)
            if value.get("roadmap_target"):
                status.update(roadmap_target=value["roadmap_target"], next_action_at=value.get("next_action_at"))
            values.append(status)
    return values


def worker_isolation():
    try:
        return read(state_dir() / "workers/diagnostics/isolation.json", {})
    except FleetError:
        return dict(error="Worker isolation diagnostics unavailable")


def ci_infrastructure_failure(job):
    return ci.classify(job)["cooldown"]


def ci_service_state(unit):
    result = run(
        [
            "systemctl",
            "--user",
            "show",
            unit,
            "-p",
            "LoadState",
            "-p",
            "ActiveState",
            "-p",
            "SubState",
            "-p",
            "Result",
            "-p",
            "ExecMainStatus",
        ],
        check=False,
    )
    fields = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    if fields.get("LoadState") == "not-found":
        return False, "unknown"
    if result.returncode or not all(fields.get(k) for k in ("ActiveState", "SubState", "Result", "ExecMainStatus")):
        return None, "unknown"
    running = fields["SubState"] in ("running", "start", "start-pre", "start-post")
    if fields["Result"] == "oom-kill":
        return running, "oom"
    if fields["Result"] != "success" or fields["ExecMainStatus"] != "0":
        return running, "fault"
    healthy_exit = (
        fields.get("LoadState") == "loaded" and fields["ActiveState"] == "active" and fields["SubState"] == "exited"
    )
    return running, "healthy" if healthy_exit else "unknown"


def queue_ci_result(value, service_health):
    """Persist one result receipt even while runner retirement keeps failing."""
    if not value.get("run_id") or value.get("result_queued"):
        return False
    value["host_health"] = service_health
    pending = read(state_dir() / "pending-ci.json", [])
    identity = (value.get("instance"), value["run_id"], value["runner_id"])
    if not any((p.get("instance"), p.get("run_id"), p.get("runner_id")) == identity for p in pending):
        pending.append(dict(value))
        atomic(state_dir() / "pending-ci.json", pending)
    # Write after the receipt. If interrupted between writes, the identity check
    # deduplicates the next attempt. Keep this marker after collection as well.
    value["result_queued"] = True
    atomic(vm.slot_file({"ci_slot": value.get("slot", 0)}, "vm.json"), value)
    return True


def collect_ci_results(config):
    path = state_dir() / "pending-ci.json"
    remaining = []
    for value in read(path, []):
        if time.time() - value.get("started_at", time.time()) > 7 * 86400:
            event("ci_result_unavailable", run_id=value["run_id"], runner_id=value["runner_id"])
            continue
        if value.get("ci_kinds") == ["infra"]:
            # The broker reads TauCeti only; an infra job's result stays with GitHub.
            continue
        try:
            repository = value.get("repository", "TauCetiProject/TauCeti")
            if repository not in ("TauCetiProject/TauCeti", "TauCetiProject/TauCetiRoadmap"):
                raise FleetError("Unknown CI repository")
            data = github.ci_read(
                config,
                f"repos/{repository}/actions/runs/{value['run_id']}/jobs?filter=all&per_page=100",
            )
            jobs = [j for j in data["jobs"] if j.get("runner_id") == value["runner_id"]]
            job = jobs[0] if len(jobs) == 1 else None
            if not job or job["status"] != "completed":
                remaining.append(value)
                continue
            from .report import timestamp

            identity = "ci-job:" + str(job["id"])
            with database() as db:
                if db.execute("SELECT 1 FROM events WHERE id=?", (identity,)).fetchone():
                    continue
            started, completed = timestamp(job["started_at"]), timestamp(job["completed_at"])
            created = timestamp(job.get("created_at"))
            kind = "pr" if value.get("ci_kinds") in (["roadmap"], ["control"], ["queue-control"], ["pr-status"], ["docs"], ["nightly"]) else "staging"
            if "pr" in value.get("ci_kinds", ["staging"]) and value.get("host_health") != "fault":
                run = github.ci_read(config, f"repos/TauCetiProject/TauCeti/actions/runs/{value['run_id']}")
                # The immutable receipt supplies the run ID, GitHub supplies its
                # event/title. Guest events never claim PR versus staging trust.
                if run.get("event") != "repository_dispatch" or not str(run.get("display_title", "")).startswith("bors branch="):
                    kind = "pr"
            # The receipt's guest classes and the configured reservation must both say staging.
            staging_slot = (value.get("ci_kinds", ["staging"]) == ["staging"]
                            and value.get("slot", 0) < capacity.reservation(config)[0])
            decision = ci.classify(job, host_health=value.get("host_health"), kind=kind,
                                   memory_overcommit=config.get("ci_memory_budget_gib") is not None,
                                   staging_slot=staging_slot)
            if value.get("operator_recovery"):
                decision = dict(cooldown=False, reason="operator_memory_recovery", evidence={})
            if job.get("conclusion") == "cancelled" and decision["reason"] == "cancellation_evidence_inconclusive":
                try:
                    run_data, statuses = ci.cancellation_metadata(job, config, lambda path, **_: github.ci_read(config, path))
                    decision = ci.classify(job, run=run_data, statuses=statuses, host_health=value.get("host_health"))
                except (FleetError, ValueError, KeyError, TypeError, OSError):
                    decision = dict(cooldown=True, reason="cancellation_evidence_unavailable", evidence={})
            # One disposable guest's failed job is not evidence that the other
            # slots are unhealthy. Keep automatic recovery local to that slot.
            circuit_path = vm.slot_file({"ci_slot": value.get("slot", 0)}, "ci-slot-backoff.json")
            if decision["cooldown"]:
                # Anchor to the actual failure, so replay/crash recovery never
                # renews the same cooldown or shortens a newer fault's cooldown.
                circuit = read(circuit_path, {})
                # A disposable staging guest's failed GitHub/bootstrap step
                # must not withhold the reserved slot for fifteen minutes when
                # its host service exited cleanly. Actual host faults stay long.
                quick_retry = decision["reason"] == "pr_runner_step_failed" or (
                    kind == "staging" and value.get("host_health") == "healthy"
                    and decision["reason"] == "infrastructure_step_failed"
                )
                delay = 60 if quick_retry else 900
                if completed + delay > circuit.get("until", 0):
                    atomic(circuit_path, dict(until=completed + delay, job_id=job["id"], reason=decision["reason"]))
            event(
                "ci_result",
                identity=identity,
                at=completed,
                run_id=value["run_id"],
                repository=repository,
                job_id=job["id"],
                conclusion=job["conclusion"],
                runner_id=value["runner_id"],
                runtime=value.get("runtime", "vm"),
                instance=value.get("instance"),
                slot=value.get("slot", 0),
                classification=decision,
                run_seconds=max(0, completed - started),
                wait_seconds=max(0, started - created) if created else None,
            )
        except (FleetError, ValueError, KeyError, TypeError):
            remaining.append(value)
    atomic(path, remaining)


# A memory-limited allowance changes at most once per RAMP_INTERVAL seconds, and grows by at most
# ceil(maximum / RAMP_STEPS) at a time. Restoring every worker at once started dozens of rounds
# whose surveys alone took the headroom back below the reserve; they then stopped before inference
# and admission paused again (tauchonki, 27 Nov 2026: 60 workers cycling every two to three minutes).
RAMP_STEPS = 6
RAMP_INTERVAL = 30
# Memory the allowance counts for each worker: the workers slice's pinned memory per round under
# way, never below WORKER_FOOTPRINT (also the figure without a measurement) nor above
# WORKER_FOOTPRINT_MAX. Live on 20 Dec 2026 the slice held 0.7 to 1.6 GiB per round on tauchonki,
# chungus4 and chungus5; a fix or roadmap round peaks at 2 to 6 GiB, a review at 0.3 (ref-445).
WORKER_FOOTPRINT = 2 * GIB
WORKER_FOOTPRINT_MAX = 6 * GIB
# Fewer rounds than this under way make the per-round average too noisy to use.
FOOTPRINT_MIN_ROUNDS = 4
# Host memory pressure (/proc/pressure/memory "full": the share of wall time every non-idle task
# stalled on memory) acts on the allowance next to MemAvailable, which stays the floor. Workers
# hold most of their memory in rounds already under way, so a cut relieves pressure only as those
# sessions finish; avg60 is the trigger, avg10 tells whether the pressure is still there now.
# - avg60 at or above PSI_CUT, with avg10 too: cut the allowance at once by avg60 / PSI_CUT_DIVISOR
#   of itself (a quarter at 10%, at most half from 20%), again each RAMP_INTERVAL while both stay
#   there. chungus4, 20 Dec 2026: at 22 to 27% the shortfall-only cut went from 28 to 19 of 50 in
#   2 min; this goes from 28 to 14 at once and to 3 within a minute.
# - Below PSI_CUT down to PSI_GROW: hold, whatever MemAvailable allows, except that an allowance
#   below one growth step (ceil(maximum / RAMP_STEPS)) may grow back to it, so a host whose CI
#   alone keeps PSI in the band is not left at 0 workers.
# - avg60 and avg10 both under PSI_GROW: MemAvailable decides, as without PSI.
# Live baselines on 20 Dec 2026 (ref-445, ref-481): avg60 3 to 9% on tauchonki and chungus4 in
# normal running, 15 to 34% on chungus5 with every worker admitted. The 3 to 10% hold band covers
# the normal level, so PSI alone moves the allowance only for the pressure that has been costing
# rounds; a host whose PSI never falls below PSI_GROW keeps what it has instead of growing.
# An unreadable or unparsable PSI file leaves the MemAvailable rule alone.
# Which reading acts (admission_psi): the "full" PSI of Fleet's own slice (tauceti-fleet.slice,
# its CI and workers) first, so another user's stall does not cut our workers. On chungus5,
# 23 Dec 2026 14:51 to 14:56 AEDT, host full avg60 was 10 to 12% and another user's parallel
# Lake build (uid 1010) was 15% while all of user@1003 was 0.07% and the workers slice 0.02%,
# with 54 GiB available against a 20 GiB reserve; the host reading cut 35 workers to 4 and rounds
# fell from 16 to 2 a half hour. The host's reading still acts when it is high and either
# MemAvailable is within PSI_NEAR_RESERVE of the reserve or Fleet's own reading is above its low
# band: on 20 and 21 Dec our CI and workers were the main stall source (since boot CI 145.5k s,
# workers 61.2k s), and a host near its reserve is short for everyone. Without a reading of the
# slice, the host's reading acts as before.
PSI_CUT = 10.0
PSI_GROW = 3.0
# "Near the reserve": MemAvailable under the reserve plus this share of it (30 GiB for 20 GiB);
# once the host's reading acts, it keeps acting until MemAvailable clears a further
# PSI_NEAR_RESERVE_EXIT of the reserve (35 GiB), so availability at the edge does not alternate
# a host cut with growth on the slice's reading.
PSI_NEAR_RESERVE = 0.5
PSI_NEAR_RESERVE_EXIT = 0.25
PSI_CUT_DIVISOR = 40.0
PSI_CUT_SHARE_MAX = 0.5
# However a memory-limited allowance grows (headroom recovering, the one-step catch-up under
# pressure, the hold-band creep), it grows by at most WORKER_RAMP_WORKERS in any
# WORKER_RAMP_SECONDS; cuts are not paced by it. Each worker admitted starts a round whose memory
# shows only as it prepares its cache and compiles, 10 to 25 minutes later, so a sixth of the
# maximum every 30 s let whole cohorts start before pressure could answer: on 21 Dec 2026 chungus5
# went from 6 to 35 allowed in 3.5 minutes (00:26 to 00:30 AEDT), its workers' pinned memory rose
# from 12 to 36 GiB by 00:52 and pressure then cut it to 0; tauchonki started 62 rounds between
# 06:00 and 06:11 and was at 12 GiB available and PSI 17% by 06:20. Those cohorts swapped and
# prepared their caches together, and their roadmap rounds took 80 to 100 minutes against about
# 50 (ref-493, ref-496). 4 every 3 minutes spreads chungus5's 6 to 34 over about 18 minutes and
# tauchonki's 10 to 60 over about 36, so the first rounds' memory shows before most of the rest
# start. host.json `worker_ramp_workers` and `worker_ramp_seconds` override it; workers 0 turns it
# off.
WORKER_RAMP_WORKERS = 4
WORKER_RAMP_SECONDS = 180


def psi_level(psi):
    """The band of a host_memory_psi reading, "high", "hold" or "low"; None without one."""
    if not psi:
        return None
    if psi["avg60"] >= PSI_CUT:
        return "high"
    if psi["avg60"] < PSI_GROW and psi["avg10"] < PSI_GROW:
        return "low"
    return "hold"


def psi_severity(psi):
    """How strongly a reading acts: 2 for a confirmed cut (avg60 and avg10 at or above PSI_CUT),
    1 for a hold (high but easing, or the hold band), 0 for the low band or no reading."""
    level = psi_level(psi)
    if level == "high" and psi["avg10"] >= PSI_CUT:
        return 2
    return 1 if level in ("high", "hold") else 0


def admission_psi(fleet, host, *, available, reserve, host_acted=False):
    """The PSI reading that acts on the worker allowance and where it is from: ("fleet", Fleet's own
    slice), ("host", the host's when high, acting more strongly than the slice's, and either
    MemAvailable is near the reserve or Fleet's own pressure is above its low band) or ("host", the
    host's when the slice has no reading); (None, None) without either. See PSI_CUT.

    `host_acted` (the host's reading acted on the last step) widens "near the reserve" by
    PSI_NEAR_RESERVE_EXIT, so MemAvailable hovering at the edge does not alternate cuts and growth."""
    if not fleet:
        return (host, "host") if host else (None, None)
    near = reserve * (1 + PSI_NEAR_RESERVE + (PSI_NEAR_RESERVE_EXIT if host_acted else 0))
    if (psi_level(host) == "high" and (available < near or psi_level(fleet) != "low")
            and (psi_severity(host), host["avg60"]) > (psi_severity(fleet), fleet["avg60"])):
        return host, "host"
    return fleet, "fleet"


# Decision states that mean the allowance is limited by memory. "ramping" is the name a controller
# before proportional admission gave its recovery, read from its status on a live handover.
MEMORY_LIMITED_STATES = ("reduced", "ramping")


def worker_footprint(memory, statuses, *, now):
    """Memory one worker's round is counted at: see WORKER_FOOTPRINT."""
    rounds = 0
    for status in statuses or ():
        if not isinstance(status, dict) or status.get("alive") is not True or status.get("state") in IDLE_STATES:
            continue
        # A dead wrapper can leave alive=True behind; only a fresh heartbeat counts.
        beat = status.get("heartbeat_at")
        if type(beat) in (int, float) and abs(now - beat) <= ADMISSION_HEARTBEAT_SECONDS:
            rounds += 1
    pinned = (memory or {}).get("pinned")
    if type(pinned) is not int or rounds < FOOTPRINT_MIN_ROUNDS:
        return WORKER_FOOTPRINT
    return min(WORKER_FOOTPRINT_MAX, max(WORKER_FOOTPRINT, pinned // rounds))


@hostos.linux
class Scaler:
    """The worker allowance: the configured maximum, reduced in proportion to a memory shortfall.

    Below the reserve (`worker_headroom`, which keeps CI's two-file compiler start), the allowance
    drops by one worker per footprint of shortfall: at once when a shortfall begins or deepens,
    and again each RAMP_INTERVAL it lasts without a break, so a lasting shortfall still reaches 0
    while a dip costs only the workers it needs. The cut is credited until the headroom has stayed
    at or above the reserve for a RAMP_INTERVAL: dips in between cut only for what is deeper.
    At or above the reserve the allowance grows, every RAMP_INTERVAL after its last change, by one
    worker per footprint of headroom above the reserve, at most ceil(maximum / RAMP_STEPS) at a
    time and never past the maximum. Within one footprint of the reserve it holds. Rounding cuts up
    and growth down, the one-footprint band and the interval keep it from oscillating. Before this,
    any dip paused every worker and recovery needed 6.3 GiB above the reserve, so hosts got their
    full allowance 5 to 21% of the time while above the reserve 38 to 82% of it (ref-445, 20 Dec
    2026).

    A pause for the workers' own hard limit (`memory_pause`) or a missing memory measurement
    still takes the allowance to 0; it then grows back the same way. Other pauses (disabled,
    draining, lease, schedule, disk) restore the allowance at once unless memory was already
    limiting it, and keep that memory limit while they last. Every decision records the memory
    limit (`memory_limited`, `memory_target`, `changed_at`, `shortfall_workers`, `short_since`) so a restarted
    controller resumes it whatever else paused admission.
    """

    def __init__(self, previous=None):
        previous = previous or {}
        self.target = 0
        self.decision = {}
        # When the memory-limited allowance last changed, and the shortfall (in workers) it was cut for.
        self.changed_at = None
        self.cut_for = None
        # Since when the headroom has been continuously under, or at and above, the reserve.
        self.short_since = None
        self.clear_since = None
        # Whether the last step found the headroom under the reserve.
        self.short = False
        # When memory pressure (PSI) last cut the allowance, the last reading, and whether it was
        # confirmed high (psi_cut).
        self.psi_cut_at = None
        self.psi = None
        self.pressed = False
        # Where self.psi is from (admission_psi), and both readings it was chosen from.
        self.psi_source = None
        self.fleet_psi = None
        self.host_psi = None
        # Recent growth of the memory-limited allowance, [time, workers] pairs (WORKER_RAMP_WORKERS),
        # and whether a stale runner list's held count stopped growth on the last step.
        self.grown = []
        self.held_back = False
        decision = previous.get("worker_admission") or {}
        if not isinstance(decision, dict):
            decision = {}
        if decision.get("memory_limited") is True:
            target = decision.get("memory_target")
            self.limited = True
        else:
            # A controller from before proportional admission: a ramping decision, or a paused one
            # with a memory reason; it resumes from the allowance that controller published.
            target = previous.get("active_worker_limit")
            self.limited = decision.get("state") in MEMORY_LIMITED_STATES or (
                decision.get("state") == "paused" and bool(previous.get("memory_pressure"))
            )
        # Which reading acted last survives a restart too (admission_psi's host_acted).
        source = decision.get("memory_psi_source")
        self.psi_source = source if source in ("fleet", "host") else None
        # The pacing of pressure cuts outlives the memory limit: a full allowance can be cut again.
        psi_cut = decision.get("psi_cut_at")
        self.psi_cut_at = psi_cut if type(psi_cut) in (int, float) else None
        # So is the ramp: a restart does not let a fresh cohort start at once.
        grown = decision.get("ramp_grown")
        if isinstance(grown, list):
            self.grown = [[at, count] for at, count in (item for item in grown if isinstance(item, list)
                                                        and len(item) == 2)
                          if type(at) in (int, float) and type(count) is int and count > 0]
        if self.limited:
            self.target = target if type(target) is int and target > 0 else 0
            changed = decision.get("changed_at")
            due = decision.get("next_increase_at")
            if type(changed) in (int, float):
                self.changed_at = changed
            elif decision.get("state") == "ramping" and type(due) in (int, float):
                self.changed_at = due - RAMP_INTERVAL
            cut = decision.get("shortfall_workers")
            self.cut_for = cut if type(cut) is int and cut > 0 else None
            since = decision.get("short_since")
            self.short_since = since if type(since) in (int, float) else None

    def _result(self, published, state, reason, next_increase_at=None, next_worker_limit=None):
        # `target` is the memory allowance while memory limits it; `published` what other pauses
        # and the ceiling leave of it.
        self.decision = dict(
            state=state,
            reason=reason,
            policy="opportunistic",
            cpu_idle_required=0,
            next_increase_at=next_increase_at,
            next_worker_limit=next_worker_limit,
            memory_limited=self.limited,
            memory_target=self.target if self.limited else None,
            changed_at=self.changed_at if self.limited else None,
            shortfall_workers=self.cut_for if self.limited else None,
            short_since=self.short_since if self.limited else None,
            psi_cut_at=self.psi_cut_at,
            memory_psi=self.psi,
            memory_psi_source=self.psi_source,
            fleet_memory_psi=self.fleet_psi,
            host_memory_psi=self.host_psi,
            ramp_grown=[list(item) for item in self.grown],
        )
        return published, reason

    def hold(self, limit):
        """Another cap (the stale runner list's) bound the published allowance below this one.

        While memory is short or under high pressure, cuts are from what was actually published, so lifting that cap does
        not release workers the shortfall should have cut.
        """
        if self.limited and (self.short or self.pressed) and limit < self.target:
            self.target = limit
            self.decision["memory_target"] = limit

    def psi_cut(self, now, base, held=None):
        """`base` less the cut high memory pressure calls for now, if one is due (see PSI_CUT).

        `held` is what another cap (the stale runner list's) lets be published: the cut is from it.
        It paces growth (step) but not the shortfall's cuts, which keep their own interval.
        """
        if not self.pressed:
            return base
        if held is not None:
            base = min(base, held)
        if base <= 0 or (self.psi_cut_at is not None and now < self.psi_cut_at + RAMP_INTERVAL):
            return base
        # Rounded to a millionth first, so 17.6% of 25 cuts 5, not a float's 5.000000001 rounded up to 6.
        share = min(PSI_CUT_SHARE_MAX, self.psi["avg60"] / PSI_CUT_DIVISOR)
        self.psi_cut_at = now
        return max(0, base - max(1, -int(-round(base * share, 6) // 1)))

    def step(self, *, now, enabled, ci_busy, available, reserve, idle, maximum, workers=(), pause_reason=None,
             memory_pause=False, footprint=WORKER_FOOTPRINT, psi=None, fleet_psi=None, held=None, hold_growth=0,
             ramp=None):
        """`psi` is the host's PSI reading (host_memory_psi), `fleet_psi` Fleet's own slice's
        (fleet_memory_psi); admission_psi picks the one that acts.
        `ramp` is (workers, seconds): growth of at most that many workers in any that many seconds
        (WORKER_RAMP_WORKERS); None, or 0 workers, leaves growth to RAMP_STEPS and RAMP_INTERVAL alone."""
        footprint = max(1, int(footprint))
        ramp_workers, ramp_seconds = ramp if ramp and ramp[0] > 0 else (None, None)
        if ramp_workers is None:
            self.grown = []
        else:
            # Kept while now < time + seconds, the same sum the forecast below uses.
            self.grown = [item for item in self.grown if item[0] <= now < item[0] + ramp_seconds]
        # Workers the allowance may still grow by now.
        budget = (None if ramp_workers is None
                  else max(0, ramp_workers - sum(count for _, count in self.grown)))
        self.short = False
        self.held_back = False
        self.host_psi = dict(psi) if psi else None
        self.fleet_psi = dict(fleet_psi) if fleet_psi else None
        reading, self.psi_source = admission_psi(self.fleet_psi, self.host_psi, available=available, reserve=reserve,
                                                 host_acted=self.psi_source == "host")
        self.psi = dict(reading) if reading else None
        level = psi_level(self.psi)
        # High but no longer high now (avg10 under PSI_CUT): the last cut is working; treat as hold.
        self.pressed = level == "high" and self.psi["avg10"] >= PSI_CUT
        if level == "high" and not self.pressed:
            level = "hold"
        # A host's worker_psi_hold_growth lets the allowance creep up in the band (see PSI_CUT).
        creep = (hold_growth > 0 and level == "hold" and PSI_GROW <= self.psi["avg60"] < PSI_CUT
                 and self.psi["avg10"] < PSI_CUT)
        if not enabled:
            if memory_pause:
                self.limited = True
                self.changed_at = now
                self.cut_for = None
                self.target = 0
            # A memory limit in force is kept, not published, while another pause lasts.
            return self._result(0, "paused", pause_reason or "workers disabled or host draining")
        increment = max(1, -(-maximum // RAMP_STEPS))
        paced = self.changed_at is not None and now < self.changed_at + RAMP_INTERVAL
        # Growth also waits an interval after a pressure cut.
        last_change = max((t for t in (self.changed_at, self.psi_cut_at) if t is not None), default=None)
        paced = paced or (self.psi_cut_at is not None and now < self.psi_cut_at + RAMP_INTERVAL)
        detail = (f"{available / GIB:.1f} GiB available against a {reserve / GIB:.1f} GiB reserve"
                  f" at {footprint / GIB:.1f} GiB per worker")
        if level:
            # The acting reading first, then the other one, or that the slice had none.
            other = (("host", self.host_psi) if self.psi_source == "fleet" else ("fleet", self.fleet_psi))
            other = (f", {other[0]} {other[1]['avg60']:.1f}%" if other[1]
                     else ", fleet slice unreadable" if other[0] == "fleet" else "")
            detail += f", {self.psi_source} memory pressure {self.psi['avg60']:.1f}% (PSI full avg60{other})"
        if available < reserve:
            self.short = True
            self.clear_since = None
            if self.short_since is None:
                self.short_since = now
            # The cut is from the allowance in force: the maximum unless memory already limits it
            # (a zero ceiling from a lease, schedule or disk pause leaves that allowance as it was).
            if not self.limited:
                base = maximum
            else:
                base = min(self.target, maximum) if maximum else self.target
            needed = -(-(reserve - available) // footprint)
            lasting = now >= max(self.short_since, self.changed_at or self.short_since) + RAMP_INTERVAL
            if self.cut_for is None or lasting:
                cut = needed
            else:
                cut = max(0, needed - self.cut_for)
            if cut:
                self.target = max(0, base - cut)
                self.cut_for = needed if self.cut_for is None or lasting else max(self.cut_for, needed)
                self.changed_at = now
            else:
                self.target = base
            if maximum:
                self.target = self.psi_cut(now, self.target, held)
            self.limited = True
            published = min(self.target, maximum)
            if not published:
                return self._result(0, "paused", pause_reason or (
                    "configured worker ceiling is zero" if not maximum
                    else f"host memory headroom below reserve: {detail}; 0 of {maximum} workers allowed"
                ))
            return self._result(
                published, "reduced",
                f"host memory headroom below reserve: {detail}; {published} of {maximum} workers allowed",
            )
        self.short_since = None
        if self.clear_since is None:
            self.clear_since = now
        if now >= self.clear_since + RAMP_INTERVAL:
            # At or above the reserve for a whole interval: the shortfall is over.
            self.cut_for = None
        if self.limited and not maximum:
            # Another policy closed admission; keep the pending memory recovery as it stands.
            return self._result(0, "paused", pause_reason or "configured worker ceiling is zero")
        if level == "high" and maximum:
            base = min(self.target, maximum) if self.limited else maximum
            target = self.psi_cut(now, base, held)
            if self.limited or target < base:
                self.limited = True
                self.target = target
                return self._result(target, "reduced" if target else "paused",
                                    f"{self.psi_source} memory pressure high: {detail}; {target} of {maximum} workers allowed")
        if self.limited and level == "hold" and not creep and min(self.target, maximum) >= increment:
            # Moderate pressure: no growth, except back to one step (below) so it never holds at 0.
            self.target = min(self.target, maximum)
            if self.target < maximum:
                return self._result(self.target, "reduced",
                                    f"{self.psi_source} memory pressure holding admission: {detail};"
                                    f" {self.target} of {maximum} workers allowed")
        if self.limited:
            base = min(self.target, maximum)
            room = int((available - reserve) // footprint)
            # Under pressure the allowance grows only to one step (PSI_CUT), or past it by
            # hold_growth workers an interval where the host allows that.
            def limits(current):
                if level not in ("high", "hold"):
                    return maximum, increment
                if creep and current >= increment:
                    # Never past what a stale runner list lets be published: held steps would
                    # otherwise pile up and be released at once when the list returns.
                    return (maximum if held is None else min(maximum, held)), hold_growth
                return increment, increment

            def paced_limits(current):
                cap, pace = limits(current)
                if budget is not None and held is not None:
                    # Under the ramp no growth accrues past what a stale runner list lets be
                    # published either, or the list's return would release it as one cohort.
                    cap = min(cap, held)
                return cap, pace

            cap, pace = paced_limits(base)
            step = min(pace, room, cap - base, maximum - base)
            # Whether that cap, not memory, is what stops growth now (the controller's reason).
            self.held_back = (budget is not None and held is not None and step <= 0 < budget
                              and min(pace, room, limits(base)[0] - base, maximum - base) > 0)
            if budget is not None:
                step = min(step, budget)
            if step > 0 and not paced:
                self.target = base + step
                self.changed_at = last_change = now
                self.cut_for = None
                if budget is not None:
                    self.grown.append([now, step])
                    budget -= step
            else:
                self.target = base
            if self.target < maximum:
                cap, pace = paced_limits(self.target)
                room = min(pace, room, cap - self.target)
                lead = "host memory headroom recovering" if room > 0 else "host memory headroom near reserve"
                if room > 0 and pace == hold_growth and creep:
                    lead = f"{self.psi_source} memory pressure moderate, growing slowly"
                due = last_change + RAMP_INTERVAL if last_change is not None else now
                if room > 0 and budget is not None:
                    # The budget at the next increase: the first time from `due` on when growth
                    # in the window leaves room for at least one worker.
                    def free(at):
                        return max(0, ramp_workers - sum(count for when, count in self.grown
                                                         if at < when + ramp_seconds))
                    for at in sorted({due, *(when + ramp_seconds for when, _ in self.grown)}):
                        if at >= due and free(at) > 0:
                            break
                    if at > due:
                        lead = "host memory headroom recovering, pacing new rounds"
                    due = at
                    room = min(room, free(at))
                return self._result(
                    self.target, "reduced" if self.target else "paused",
                    f"{lead}: {detail}; {self.target} of {maximum} workers allowed",
                    due if room > 0 else None,
                    min(maximum, self.target + room) if room > 0 else None,
                )
        self.limited = False
        self.changed_at = None
        self.cut_for = None
        # CPU scheduling gives CI first claim on contested resources. Idle CPU
        # and reclaim waits must not cap mostly network-bound inference sessions.
        self.target = maximum
        return self._result(
            maximum, "at_ceiling" if maximum else "paused",
            "all configured workers allowed; CI has CPU priority"
            if maximum
            else (pause_reason or "configured worker ceiling is zero"),
        )


# Free space the controller keeps on every filesystem its workers write. On 6 Dec 2026 mimir's
# root reached 0 bytes: publications failed part way through a write and their workers sat out
# retry waits for hours. The host configuration key worker_disk_floor_gib overrides it; 0 turns
# the check off.
WORKER_DISK_FLOOR_GIB = 20
def worker_psi_hold_growth(config):
    """Workers an interval the allowance may grow by while memory pressure is in the hold band
    (PSI_CUT): host.json `worker_psi_hold_growth`, 0 (hold) unless set to a whole number."""
    value = config.get("worker_psi_hold_growth", 0)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return value


def worker_ramp(config):
    """(workers, seconds) of WORKER_RAMP_WORKERS: host.json `worker_ramp_workers` (a whole number,
    0 for no ramp limit) and `worker_ramp_seconds` (positive), each its default unless valid."""
    workers = config.get("worker_ramp_workers", WORKER_RAMP_WORKERS)
    if isinstance(workers, bool) or not isinstance(workers, int) or workers < 0:
        workers = WORKER_RAMP_WORKERS
    seconds = config.get("worker_ramp_seconds", WORKER_RAMP_SECONDS)
    # A day at most: a JSON integer too large for a float must not stop the controller.
    if (isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not 0 < seconds <= 86400
            or not math.isfinite(seconds)):
        seconds = WORKER_RAMP_SECONDS
    return workers, seconds


def worker_disk_floor(config):
    value = config.get("worker_disk_floor_gib", WORKER_DISK_FLOOR_GIB)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        return WORKER_DISK_FLOOR_GIB
    return value


def worker_store_paths(config):
    """Where this host's workers keep data. Each line follows the worker's own rule for that store,
    read from the environment its manager builds: the host's worker_env laid over the controller's,
    where a name set to the empty string selects the default."""
    env = {**os.environ, **(config.get("worker_env") or {})}
    # The worker anchors its defaults, and a leading ~/, at the login home, whatever HOME says.
    login = Path(pwd.getpwuid(os.getuid()).pw_dir)

    def placed(name, default):
        value = env.get(name)
        if not value:
            return default
        return login / value[2:] if value.startswith("~/") else Path(value)

    # The worker takes an explicit root first and looks no further (paths.py: legacy_data_root).
    root = placed("TAUCETI_LEGACY_DATA_ROOT", None)
    if root is None:
        xdg = Path(env.get("XDG_DATA_HOME") or "").expanduser()
        if xdg.is_absolute():
            user = xdg / "tauceti"
        elif sys.platform == "darwin":
            user = login / "Library/Application Support/tauceti/data"
        else:
            user = login / ".local/share/tauceti"
        fleet = data_dir() / "worker-data/root"
        # A worker that already has state under its user data root keeps it there until Fleet's root has some.
        root = user if (user / "state").is_dir() and not (fleet / "state").exists() else fleet
    shared = placed("TAUCETI_GITHUB_SHARED_DIR",
                    Path(env.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "tauceti/github-shared")
    # Worker's migration moves each part of a root (state, checkouts, logs, ...) on its own, leaving a
    # link at the old name, so a part can sit on another filesystem than its root.
    try:
        parts = sorted(part for part in root.iterdir() if part.is_dir())
    except OSError:
        parts = []
    return [
        root,
        *parts,
        placed("TAUCETI_BUILD_CACHE_ROOT", login / ".cache/tauceti/builds"),
        placed("TAUCETI_SHARED_MATHLIB_ROOT", login / ".cache/tauceti/mathlib-builds"),
        placed("TAUCETI_SHARED_REPOSITORIES_DIR", shared / "repositories"),
        shared,
    ]


def worker_disk_shortfall(config):
    """Why new worker rounds wait for disk space, or None: the fullest filesystem under the floor
    among the home directory, Fleet's state and data, and the workers' stores."""
    floor = worker_disk_floor(config)
    if not floor:
        return None
    try:
        stores = worker_store_paths(config)
    except (OSError, RuntimeError) as exc:
        # An XDG_DATA_HOME naming an unknown account's ~, or an unreadable candidate root: the workers
        # cannot place their data either. Only worker admission waits; the controller and CI carry on.
        return f"cannot tell where the workers keep their data: {exc}"
    free = {}
    for path in (Path.home(), state_dir(), data_dir(), *stores):
        # A store nothing has created yet will be written on its nearest existing ancestor's filesystem,
        # and a link to one is created at the link's target.
        target = Path(os.path.realpath(path))
        for present in (target, *target.parents):
            try:
                device = present.stat().st_dev
                if device not in free:
                    free[device] = (shutil.disk_usage(present).free, path)
            except (FileNotFoundError, NotADirectoryError):
                continue
            except OSError:
                pass
            break
    if not free:
        return None
    least, path = min(free.values(), key=lambda item: item[0])
    if least >= floor * GIB:
        return None
    return f"{least / GIB:.1f} GiB free at {path}, under the {floor:g} GiB worker disk floor"


# Worker states that mean a round is under way past its survey: it has prepared a checkout and
# builds, or its agent is running or being verified.
ROUND_STATES = frozenset({"running", "verifying"})


# A worker's wrapper refreshes heartbeat_at every two seconds; an older row is a dead worker's.
ADMISSION_HEARTBEAT_SECONDS = 60
# The Worker's shim holds a refused first launch for at most ten minutes, then exits 75. An older
# mark belongs to a launch that has given up, whatever a late status write still says.
LAUNCH_HOLD_SECONDS = 900


def admission_order(ids, statuses, previous=(), *, now, held=()):
    """Order workers for a reduced allowance so it goes to work already invested in first.

    The controller admits the first of these, within each kind's share (`allot`). Admission never
    signals a running agent, but a round that has prepared its checkout and builds asks again
    before its first inference; refused past its hold (ten minutes), it exits 75 and its
    preparation is lost. In the configured order a reduced allowance went to the lowest-numbered
    workers, so idle ones started new rounds while prepared rounds timed out (tauchonki, 14 Dec
    2026: 23 fix rounds lost after 26 to 30 minutes at "10 of 60 workers allowed"). The allowance
    stays the same size. In order it goes to:

    0. live workers it admitted last pass, rounds under way first, so the cohort only grows when
       the allowance does (the memory allowance keeps pacing new work) and only changes when a worker
       dies or it shrinks; one with no status row yet keeps its place, since a worker admitted
       moments ago may not have reported;
    1. rounds holding prepared work for capacity, oldest hold first;
    2. other rounds under way, for their later launches;
    3. everyone else, in configured order;
    4. workers `held` back until they apply rewritten definitions, which are not admitted anyway.

    `statuses` is the previous pass's worker status and `previous` its published allowance.
    """
    position = {worker: index for index, worker in enumerate(ids)}
    previous = {worker for worker in previous or () if worker in position}
    rank = {worker: (0, 0) for worker in previous}
    for status in statuses or ():
        if not isinstance(status, dict):
            continue
        worker, state = status.get("id"), status.get("state")
        if not isinstance(worker, str) or worker not in position:
            continue
        rank.pop(worker, None)
        beat = status.get("heartbeat_at")
        if (not isinstance(state, str) or status.get("alive") is not True or type(beat) not in (int, float)
                or not now - ADMISSION_HEARTBEAT_SECONDS <= beat <= now + ADMISSION_HEARTBEAT_SECONDS):
            continue
        launch = status.get("launch_held_since")
        holding = (state == "waiting-capacity" and type(launch) in (int, float)
                   and now - LAUNCH_HOLD_SECONDS <= launch <= now)
        if worker in previous:
            rank[worker] = (0, 0 if holding or state in ROUND_STATES else 1)
        elif holding:
            rank[worker] = (1, launch)
        elif state in ROUND_STATES:
            rank[worker] = (2, 0)
    for worker in held:
        if worker in position:
            rank[worker] = (4, 0)
    return sorted(ids, key=lambda worker: (*rank.get(worker, (3, 0)), position[worker]))


def allot(ids, target, order, kinds):
    """The first `target` workers of `order` that keep the configured mix.

    The configured order is a policy as well as a list: slot groups take proportional shares, and
    maintenance, both-forge and Forgejo-routed slots sit at fixed places in it. Each kind of
    definition (`kinds`, by worker id) gets as many places as it has among the first `target`
    configured ids, so reordering only swaps workers with identical definitions. A worker of
    unknown kind keeps its configured place.
    """
    quota = collections.Counter(kinds.get(worker, worker) for worker in ids[:target])
    chosen = []
    for worker in order:
        kind = kinds.get(worker, worker)
        if quota[kind] > 0:
            quota[kind] -= 1
            chosen.append(worker)
    return chosen


# How long the controller keeps AI workers admitted while the CI runner list is unavailable.
# On 3 Dec 2026 the CI broker returned HTTP 503 in three bursts of one to two minutes, and every
# pass that failed to fetch the list paused all AI workers on tauchonki and chungus5. The host
# configuration key ci_inventory_grace_seconds overrides it; 0 restores failing closed at once.
INVENTORY_GRACE_SECONDS = 900
# Retry an unavailable runner list after this long, not on every pass: the broker limits each
# host to about one request per ten seconds per active slot.
INVENTORY_RETRY_SECONDS = 10


class InventoryGrace:
    """Keeps the last good AI worker admission while only the CI runner list is unavailable.

    The runner list feeds CI slot planning, never AI worker capacity: worker admission reads local
    memory, cgroup and schedule state on every pass. While the list is stale the controller starts
    no CI guest and retires none on inventory evidence, counts every live CI guest as busy (the
    larger memory reserve and lower worker memory.high), and admits at most the workers the last
    pass with a fresh list admitted. Past the grace, or with no earlier good pass, the failure stops
    the pass as before: workers pause with "controller error; run doctor".
    """

    def __init__(self):
        self.failing_since = None
        self.error = None
        # Whether the runner list has been fetched since CI last needed none, and the workers the
        # last published pass with that fresh list admitted. Grace needs both.
        self.good = False
        self.held = None

    @staticmethod
    def seconds(config):
        value = config.get("ci_inventory_grace_seconds", INVENTORY_GRACE_SECONDS)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
            return INVENTORY_GRACE_SECONDS
        return value

    @property
    def stale(self):
        return self.failing_since is not None

    def deadline(self, config):
        """Wall-clock end of the grace while the list is stale, else None."""
        return self.failing_since + self.seconds(config) if self.stale else None

    def failed(self, config, exc, now):
        """Record a failed fetch; raise once workers can no longer be held."""
        if self.failing_since is None:
            self.failing_since = now
            event("ci_inventory_unavailable", reason=str(exc)[:200], held_workers=self.held,
                  grace_seconds=self.seconds(config))
        self.error = str(exc)[:200]
        self.check(config, now)

    def check(self, config, now):
        """While stale, raise the last failure once the grace has ended or if nothing is held."""
        if self.stale and (not self.good or self.held is None or now >= self.deadline(config)):
            raise FleetError(self.error)

    def recovered(self, now):
        if self.failing_since is not None:
            event("ci_inventory_recovered", unavailable_seconds=round(now - self.failing_since))
        self.failing_since = self.error = None
        self.good = True

    def unneeded(self):
        """CI needs no runner list: forget the failure, and what a list once showed."""
        self.failing_since = self.error = self.held = None
        self.good = False

    def limit(self, target):
        return min(target, self.held) if self.stale else target

    def settle(self, target):
        """Remember a published admission; only a pass with a fresh runner list sets what is held."""
        if self.good and not self.stale:
            self.held = target

    def status(self, config):
        if not self.stale:
            return None
        return dict(error=self.error, failing_since=self.failing_since,
                    grace_until=self.deadline(config), held_workers=self.held)


# A nightly job that has run longer than this no longer holds other slots back: a
# stuck or forgotten guest must not take a host's PR capacity indefinitely. The build
# step takes 4.5 to 5 hours on tauchonki (Dec 2026); each re-run is a new job.
NIGHTLY_YIELD_MAX_SECONDS = 8 * 3600


def nightly_busy(config):
    """Whether a protected nightly slot's guest is running its job, for the yield option.

    Anything uncertain counts as not busy, so the other slots behave as without the
    option: no nightly slot, an unreadable or foreign slot state, no known job start,
    a guest systemd does not confirm active, or a job older than NIGHTLY_YIELD_MAX_SECONDS.
    """
    for index in capacity.nightly_slots(config):
        try:
            value = read(vm.slot_file({"ci_slot": index}, "vm.json"), {})
            if not isinstance(value, dict) or value.get("ci_kinds") != ["nightly"] or value.get("busy") is not True:
                continue
            since = value.get("job_started_at", value.get("busy_observed_at"))
            if (value.get("phase") == "cleanup" or not isinstance(since, (int, float))
                    or time.time() - since > NIGHTLY_YIELD_MAX_SECONDS
                    or ci_service_state(value["unit"])[0] is not True):
                continue
        except (FleetError, OSError, ValueError, KeyError, TypeError):
            continue
        return True
    return False


class CISlot:
    """Independent guest lifecycle; all slots share the machine's admission limit."""

    def __init__(self, index):
        self.index = index
        self.client = None
        self.buffer = b""
        self.next_vm = 0
        self.next_cleanup = 0
        self.priority_retired_at = 0

    def close(self):
        if self.client:
            self.client.close()
        self.client = None
        self.buffer = b""

    def step(self, config, *, inventory, refresh, cooling, admitted=None, reservations=None, recovery=None, priority=False,
             priority_only=False, nightly=False):
        config = dict(capacity.for_slot(config, self.index),
                      # An unused slot still recreates a retired identity a queued job targets.
                      ci_enabled=config["ci_enabled"] and (recovery is not None or not capacity.unused(config, self.index))
                      and (self.index < capacity.jobs(config) if admitted is None else admitted))
        # `nightly`: the host's nightly slot is running its job (nightly_busy). With the
        # yield option on, a shared slot starts no new guest until it ends; nothing
        # running or registered is touched. A recovery recreates an identity a queued
        # job already targets, so it never yields.
        held = nightly and recovery is None and capacity.yields_to_nightly(config)
        cooling = cooling or read(vm.slot_file(config, "ci-slot-backoff.json"), {}).get("until", 0) > time.time()
        path = vm.slot_file(config, "vm.json")
        value = read(path, {})
        if value:
            value = native_runner.reconcile_events(config, value)
        if not config["ci_enabled"] and not value:
            if time.time() >= self.next_cleanup:
                self.next_cleanup = time.time() + 300
                vm.cancel_registration(config)
            return {}
        if value:
            active, service_health = ci_service_state(value["unit"])
            if active is not False and refresh:
                own = next((r for r in inventory if r["id"] == value.get("runner_id")), None)
                # JIT runners serve exactly one job. Once their registration
                # disappears, a surviving guest cannot accept or report work.
                # Require fresh complete inventories across a ten-minute grace;
                # an offline registered runner may still be running a build.
                if own is None and time.time() - value["started_at"] > 180:
                    if "runner_missing_since" not in value:
                        value["runner_missing_since"] = time.time()
                        atomic(path, value)
                    elif time.time() - value["runner_missing_since"] >= 600:
                        run(["systemctl", "--user", "stop", value["unit"]])
                        event("ci_orphan_retired", slot=self.index, runner_id=value["runner_id"],
                              instance=value["instance"], reason="runner_registration_disappeared")
                        active = False
                elif "runner_missing_since" in value:
                    del value["runner_missing_since"]
                    atomic(path, value)
            if active is False and not (value.get("phase") == "starting" and time.time() - value["started_at"] < 60):
                # The daemon collects queued results on its existing schedule;
                # reporting must not delay retiring this guest.
                queue_ci_result(value, service_health)
                if vm.retire(config, value) is not False:
                    value = {}
                    self.close()
                    self.next_vm = time.time() + 5
        self.receive(value, path)
        if refresh:
            own = next((r for r in inventory if r["id"] == value.get("runner_id")), {})
            if value and own.get("status") == "online" and not value.get("online_observed_at"):
                value["online_observed_at"] = time.time()
                atomic(path, value)
                retired = read(vm.slot_file(config, "ci-last-retired.json"), {})
                event("ci_runner_online", slot=self.index, runner_id=value["runner_id"],
                      previous_runner_id=retired.get("runner_id"),
                      retirement_to_online_seconds=max(0, value["online_observed_at"] - retired["at"]) if retired else None,
                      observation_interval_seconds=30)
            if value and own.get("busy") and not value.get("busy"):
                value.update(busy=True, busy_observed_at=time.time())
                atomic(path, value)
            if (value and value.get("phase") != "cleanup" and not value.get("busy")
                    and (not config["ci_enabled"] or cooling or value.get("withdrawing_at")
                         or native_runner.idle_expired(value, own)
                         or ci_pool.priority_surplus(value, own, time.time())
                         # infra-slots --pr-slots moves slots between PR and infra.
                         or (value.get("ci_kinds") == ["infra"]) != (config["ci_kinds"] == ["infra"])
                         or (not value.get("ci_bootstrap_waiting")
                             and time.time() - max(value["started_at"], value.get("ci_bootstrap_ready_at", 0)) > 180
                             and own.get("status") != "online"))
                    and (config.get("ci_idle_pool") or time.time() - value["started_at"] >= 60)):
                surplus = ci_pool.priority_surplus(value, own, time.time())
                if surplus:
                    # Native retirement may finish its cleanup later; the slot's next guest
                    # is ordinary either way.
                    self.priority_retired_at = time.time()
                    value["routing_labels"] = ci_pool.labels(value, own)
                    retired = vm.retire_idle(config, value)
                elif config.get("ci_idle_pool"):
                    value["routing_labels"] = ci_pool.labels(value, own)
                    retired = (ci_pool.idle_ready(value, own, reservations)
                               and vm.retire_idle(config, value))
                elif native_runner.is_native(value) or value.get("ci_priority_only"):
                    # GitHub rejects deregistration if a job won the idle race.
                    value["routing_labels"] = ci_pool.labels(value, own)
                    retired = vm.retire_idle(config, value)
                else:
                    vm.retire(config, value)
                    retired = True
                if retired:
                    value = {}
                    self.close()
                    self.next_vm = time.time() + 5
        if config["ci_enabled"] and not held and not cooling and not value and time.time() >= self.next_vm:
            if not recovery and priority_only and time.time() - self.priority_retired_at >= ci_pool.PRIORITY_RETRY_SECONDS:
                config = dict(config, ci_priority_only=True)
            value = vm.start(dict(config, ci_recover_instance=recovery["instance"],
                                  ci_kinds=recovery["ci_kinds"]) if recovery else config)
            self.next_vm = time.time() + (60 if value else 5)
        if value and priority:
            before = dict(value)
            try:
                ci_priority.classify(config, value, time.time())
            finally:
                value = ci_priority.persist(config, before, value)
        return value

    def observe(self, config):
        """The slot's record with job starts already announced on this machine, without asking GitHub."""
        config = dict(config, ci_slot=self.index)
        path = vm.slot_file(config, "vm.json")
        value = read(path, {})
        if value:
            value = native_runner.reconcile_events(config, value)
            self.receive(value, path)
        return value

    def receive(self, value, path):
        if value and self.client is None:
            try:
                self.client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                self.client.connect(str(Path(value["directory"]) / "events.sock"))
                self.client.setblocking(False)
            except OSError:
                self.close()
        if self.client:
            try:
                chunk = self.client.recv(16384)
                if not chunk:
                    self.close()
                else:
                    self.buffer = (self.buffer + chunk)[-65536:]
            except BlockingIOError:
                pass
            except OSError:
                self.close()
            while b"\n" in self.buffer:
                line, self.buffer = self.buffer.split(b"\n", 1)
                try:
                    notice = json.loads(line)
                    if notice.get("kind") == "ci_started" and not value.get("run_id") and str(notice.get("run_id", "")).isdigit():
                        value.update(busy=True, run_id=int(notice["run_id"]), job_started_at=time.time())
                        atomic(path, value)
                except (ValueError, AttributeError):
                    pass


def admission_lock():
    """Serializes renewal with the drain and pause denials, so a denial is never overwritten."""
    return locked(state_dir() / "admission.lock")


def renew_admission(published, *, hold_until=None, until=None):
    """Extend the previous pass's admission decision while it still stands; return the renewal.

    A newer write (drain, pause, error, the next pass) or a withdrawal the configuration, lease or
    schedule already shows keeps the decision from renewing; the pass itself recomputes everything
    else. Every write of admission.json holds admission_lock, so a renewal never lands on top of one.
    `hold_until` is a time.monotonic() deadline, checked last, after any wait for the lock. `until`
    is a wall-clock deadline the renewed decision may not outlive (InventoryGrace.deadline).
    """
    if not published or not published["workers"]:
        return None
    path = state_dir() / "admission.json"
    try:
        with admission_lock():
            config = host_config()
            if (
                not config.get("workers_enabled")
                or len(published["workers"]) > (config.get("max_workers") or 0)
                or not same_decision(read(path), published)
            ):
                return
            lease = read(state_dir() / "worker-admission-lease.json")
            if lease is not None and time.time() >= lease.get("expires_at", 0):
                return None
            from . import schedule

            if schedule.state(config).get("reason"):
                return None
            if hold_until is not None and time.monotonic() > hold_until:
                return None
            if until is not None and time.time() >= until:
                return None
            renewed = dict(published, expires_at=min(time.time() + ADMISSION_TTL, until or float("inf")))
            atomic(path, renewed)
            return renewed
    except (FleetError, OSError, ValueError, KeyError, TypeError):
        return None  # The pass that follows reports the same failure and publishes its own policy.


def same_decision(current, published):
    """Whether admission.json still holds `published`, unexpired, whoever last renewed its expiry.

    A live update's handover (update.extend_admission) renews the expiry of the standing decision
    too; that must not stop this controller's own heartbeat. Any other change is a newer decision.
    """
    if not isinstance(current, dict) or current.get("expires_at", 0) <= time.time():
        return False
    return {k: v for k, v in current.items() if k != "expires_at"} == {
        k: v for k, v in published.items() if k != "expires_at"
    }


class AdmissionHeartbeat:
    """Renews the last published admission decision every ADMISSION_RENEW_INTERVAL seconds."""

    def __init__(self):
        self.guard = threading.Lock()
        self.value = None
        self.decided = 0
        self.until = None
        self.stopping = threading.Event()
        self.thread = None

    def publish(self, value, *, until=None):
        with self.guard:
            self.value, self.decided, self.until = value, time.monotonic(), until

    def withdraw(self):
        with self.guard:
            self.value = None

    def beat(self):
        with self.guard:
            value, decided, until = self.value, self.decided, self.until
        if value is None:
            return
        renewed = renew_admission(value, hold_until=decided + ADMISSION_HOLD, until=until)
        if renewed is not None:
            with self.guard:
                if self.value is value:
                    self.value = renewed

    def start(self):
        def run():
            while not self.stopping.wait(ADMISSION_RENEW_INTERVAL):
                self.beat()

        self.thread = threading.Thread(target=run, name="admission-heartbeat", daemon=True)
        self.thread.start()

    def stop(self):
        self.withdraw()
        self.stopping.set()
        if self.thread is not None:
            self.thread.join()


def daemon():
    state_dir().mkdir(parents=True, exist_ok=True, mode=0o700)
    with locked(state_dir() / "daemon.lock"):
        if host_config()["ci_allowed"]:
            install_pressure_service()
        stopping = False
        handover = False

        def stop(*_):
            nonlocal stopping, handover
            stopping = True
            handover = False

        def reload_release(*_):
            nonlocal stopping, handover
            stopping = handover = True

        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        signal.signal(signal.SIGHUP, reload_release)
        last_status = read(state_dir() / "status.json", {})
        scaler = Scaler(last_status)
        previous = cpu_sample()
        slots = {}
        last_github = 0
        inventory = []
        grace = InventoryGrace()
        reservations = None
        priority_reservations = None
        pool_error = None
        error = None
        ids = []
        manifest = None
        last_results = 0
        last_attention = 0
        # The working-set pause resumes at 85%, across a restart too.
        memory_paused = isinstance(last_status, dict) and "worker working set near hard memory limit" in (
            last_status.get("memory_pressure") or [])
        claims = shared_host.Heartbeat(announced_ci_busy)
        export = StatusExport()
        drives = drive_io.DriveIO()
        last_tree = 0
        tree_state = None
        previous_tasks = None
        # The last pass's worker status: reading it before publication would delay admission.
        statuses = None
        # A live handover keeps the cohort the previous controller admitted while it is current.
        admitted_before = ()
        try:
            handed = read(state_dir() / "admission.json", {})
        except FleetError:
            handed = {}
        if (isinstance(handed, dict) and isinstance(handed.get("workers"), list)
                and type(handed.get("expires_at")) in (int, float) and handed["expires_at"] > time.time()):
            admitted_before = [worker for worker in handed["workers"] if isinstance(worker, str)]
            # So the first pass can order that cohort by work under way if it must shrink it.
            try:
                statuses = worker_statuses()
            except (FleetError, OSError, ValueError):
                statuses = None
        heartbeat = AdmissionHeartbeat()
        heartbeat.start()
        while not stopping:
            heartbeat.beat()
            config = host_config()
            try:
                capacity.controller_config(config)
                shared = host_share(config, claims, slots, stale=grace.stale)
                caps = resources()
                if time.time() - last_results >= 60:
                    collect_ci_results(config)
                    last_results = time.time()
                if time.time() - last_attention >= 60:
                    attention.prepare(config)
                    last_attention = time.time()
                if time.time() - last_tree >= 60:
                    last_tree = time.time()
                    try:
                        # The shared tree is an optimisation: its faults never stop the loop.
                        reason = ci_tree.tick(config)
                        tree_state = dict(ci_tree.status(), enabled=ci_tree.enabled(config), slots=ci_tree.slots(config),
                                          waiting=reason)
                    except Exception as exc:
                        tree_state = dict(enabled=ci_tree.enabled(config), error=f"{type(exc).__name__}: {exc}"[:200])
                current = cpu_sample()
                idle = (current[1] - previous[1]) / max(1, current[0] - previous[0])
                previous = current
                indexes = sorted(set(range(capacity.jobs(config))) | set(vm.slots_in_use()))
                needed = config["ci_enabled"] or vm.outstanding()
                refresh = needed and time.time() - last_github >= 30
                if not needed:
                    grace.unneeded()
                if refresh:
                    try:
                        inventory = github.runners(config)
                    except (FleetError, OSError, ValueError, KeyError) as exc:
                        # Raises past the grace; otherwise the pass goes on with the old list, as stale.
                        grace.failed(config, exc, time.time())
                        last_github = time.time() - 30 + INVENTORY_RETRY_SECONDS
                    else:
                        grace.recovered(time.time())
                        last_github = time.time()
                else:
                    grace.check(config, time.time())
                if refresh and not grace.stale:
                    if config.get("ci_idle_pool"):
                        try:
                            reservations = ci_pool.reservations(config)
                            pool_error = None
                        except Exception as exc:
                            reservations = None
                            pool_error = str(exc)[:200]
                            event("ci_pool_observation_unavailable", reason=str(exc)[:200])
                        priority_reservations = reservations
                    else:
                        # Waiting priority PR builds, so a freed general PR slot can register a
                        # runner only they can take. Unknown means ordinary registrations.
                        try:
                            priority_reservations = ci_pool.priority_observation(config)
                        except Exception as exc:
                            priority_reservations = None
                            event("ci_priority_observation_unavailable", reason=str(exc)[:200])
                existing = [read(vm.slot_file({"ci_slot": index}, "vm.json"), {}) for index in indexes]
                recovery_records = ci_pool.recoveries(existing, reservations) if config.get("ci_idle_pool") else []
                recovery_slots = ci_pool.recovery_slots(config, existing, inventory, reservations, recovery_records)
                admitted = ci_pool.plan(config, existing, inventory, reservations, recovery_slots, bool(recovery_records))
                priority_wanted = ci_pool.priority_wanted(existing, priority_reservations)
                live_instances = {value.get("instance") for value in existing if value}
                circuit = read(state_dir() / "ci-backoff.json", {})
                cooling = circuit.get("until", 0) > time.time()
                stale = grace.stale
                nightly = capacity.nightly_yield(config) and nightly_busy(config)
                values = []
                slot_errors = {"pool": pool_error} if pool_error else {}
                if stale:
                    slot_errors["inventory"] = "CI runner list unavailable; no CI guest starts: " + grace.error
                for index in indexes:
                    slot = slots.setdefault(index, CISlot(index))
                    try:
                        # A stale list neither starts guests (cooling) nor retires them on its evidence.
                        value = slot.step(config, inventory=inventory, refresh=refresh and not stale,
                                          cooling=cooling or stale,
                                          admitted=index in admitted, reservations=reservations, recovery=recovery_slots.get(index), priority=True,
                                          priority_only=priority_wanted > 0 and ci_pool.priority_slot(config, index),
                                          nightly=nightly)
                        if value.get("ci_priority_only") and value.get("instance") not in live_instances:
                            priority_wanted -= 1
                    except (FleetError, OSError, ValueError, KeyError) as exc:
                        slot_errors[str(index)] = str(exc)
                        slot.next_vm = max(slot.next_vm, time.time() + 60)
                        value = read(vm.slot_file({"ci_slot": index}, "vm.json"), {})
                    if value:
                        values.append(value)
                        if value.get("ci_priority_error"):
                            slot_errors[str(index)] = value["ci_priority_error"]
                # Without a fresh list an idle guest may have taken a job unobserved: count it busy.
                busy = any(v.get("busy") for v in values) or (stale and bool(values))
                if config["workers_enabled"]:
                    # Every pass brings workers.toml back to the saved configuration,
                    # whichever writer changed either since the last one.
                    ids = worker_config(config)
                    written = manifest_signature()
                    if manifest != written:
                        manifest = written
                        start_workers()
                host_busy = busy or bool(shared and shared["ci_busy"])
                reserve = worker_headroom(caps, ci_busy=host_busy)
                maximum = config["max_workers"]
                lease = read(state_dir() / "worker-admission-lease.json")
                lease_expired = lease is not None and time.time() >= lease.get("expires_at", 0)
                if lease_expired:
                    maximum = 0
                from . import schedule

                window = schedule.state(config)
                outside = window.get("reason") if config["workers_enabled"] else None
                if outside:
                    maximum = 0
                disk = worker_disk_shortfall(config) if config["workers_enabled"] else None
                if disk:
                    maximum = 0
                memory = worker_memory() if config["workers_enabled"] or any(w.get("alive") for w in worker_statuses()) else None
                if memory:
                    memory["tasks"] = task_observation(memory.get("tasks") or {}, previous_tasks, time.time())
                    previous_tasks = memory["tasks"]
                    try:
                        refresh_worker_memory(config, caps, memory, ci_busy=host_busy,
                                              share=shared["share"] if shared else 1)
                    except (OSError, ValueError) as exc:
                        # Retain the last applied limit and admissions on a transient
                        # tuning error; status keeps the operation and failure visible.
                        memory["allocation_error"] = f"worker memory.high refresh failed: {exc}"
                try:
                    repair_memory = refresh_repair_memory()
                except (OSError, ValueError, KeyError) as exc:
                    repair_memory = dict(error=f"repair memory.high refresh failed: {exc}")
                # Host headroom under the reserve reduces the allowance in proportion (Scaler), with
                # its own pacing in place of the resume margin; the workers' hard limit pauses them all.
                pressure = memory_pressure(memory, caps, recovering=memory_paused, reserve=reserve,
                                           headroom_margin=False) if memory else []
                hard = [item for item in pressure if item != "host memory headroom low"]
                if not caps.get("memory_total"):
                    # resources() could not read the host: no shortfall to reduce in proportion to.
                    hard.insert(0, "host memory measurement unavailable")
                    pressure = [*hard, *(item for item in pressure if item not in hard)]
                memory_paused = bool(hard)
                psi = host_memory_psi()
                own_psi = fleet_memory_psi()
                pause_reason = (
                    "; ".join(hard) if hard else ("worker admission lease expired" if lease_expired else outside or disk)
                )
                target, reason = scaler.step(
                    now=time.time(),
                    enabled=config["workers_enabled"] and not hard,
                    ci_busy=busy,
                    available=caps["memory_available"],
                    reserve=reserve,
                    idle=idle,
                    maximum=maximum,
                    workers=ids,
                    pause_reason=pause_reason,
                    memory_pause=bool(hard),
                    footprint=worker_footprint(memory, statuses, now=time.time()),
                    psi=psi,
                    fleet_psi=own_psi,
                    # A pressure cut is from what a stale runner list lets be published.
                    held=grace.limit(maximum),
                    hold_growth=worker_psi_hold_growth(config),
                    ramp=worker_ramp(config),
                )
                # Capped after the scaler, so a memory recovery it is part way through keeps its pace;
                # a shortfall's cuts are from the held count (Scaler.hold).
                if grace.limit(target) < target or (grace.stale and scaler.held_back):
                    # The second case: the ramp keeps the memory allowance at the held count itself.
                    target = grace.limit(target)
                    scaler.hold(target)
                    reason = f"CI runner list unavailable; holding admission at {target} workers"
                deadline = grace.deadline(config)
                with locked(state_dir() / "worker-definitions.lock"):
                    held = acknowledge_workers()
                    maintenance = maintenance_workers()
                    order = ids
                    if 0 < target < len(ids):
                        ranked = admission_order(ids, statuses, admitted_before, now=time.time(), held=held)
                        order = allot(ids, target, ranked, worker_kinds())
                    admitted = [wid for wid in order[:target] if wid not in held]
                    roadmap_focus = focus.policy(config, [w for w in admitted if w not in maintenance])
                    published = dict(
                        version=1,
                        # A decision held on a stale runner list never outlives the grace.
                        expires_at=min(time.time() + ADMISSION_TTL, deadline or float("inf")),
                        workers=admitted,
                        reason=reason,
                        roadmap_focus=roadmap_focus,
                    )
                    with admission_lock():
                        atomic(state_dir() / "admission.json", published)
                admitted_before = admitted
                grace.settle(target)
                heartbeat.publish(published, until=deadline)
                statuses = worker_statuses()  # Parsed after publication: on a loaded host it is slow.
                atomic(
                    state_dir() / "status.json",
                    dict(
                        version=1,
                        machine_id=config["machine_id"],
                        controller_release=RUNNING_RELEASE,
                        controller_pid=os.getpid(),
                        live_update_protocol=1,
                        observed_at=time.time(),
                        ci_enabled=config["ci_enabled"],
                        workers_enabled=config["workers_enabled"],
                        ci_busy=busy,
                        ci_cooldown=circuit if cooling else None,
                        active_worker_limit=len(admitted),
                        roadmap_focus=roadmap_focus,
                        roadmap_focus_error=roadmap_focus.get("error"),
                        roadmap_targets=targets.status(config, statuses),
                        goal=goal.status(config, statuses),
                        scaling_reason=reason,
                        worker_admission=scaler.decision,
                        worker_schedule=window,
                        worker_memory=memory,
                        repair_memory=repair_memory,
                        memory_pressure=pressure,
                        ci_starved_memory_relief=ci_memory_relief(config),
                        resources=caps,
                        drive_io=drives.poll(),
                        ci_shared_tree=tree_state,
                        cpu_idle_fraction=idle,
                        workers=worker_view.rows(statuses),
                        worker_events=worker_view.events(state_dir() / "worker-events.jsonl"),
                        worker_isolation=worker_isolation(),
                        error=None,
                        ci_vm=next((v for v in values if v.get("slot", 0) == 0), None),
                        ci_vms=values,
                        ci_jobs_busy=sum(bool(v.get("busy")) for v in values),
                        ci_max_jobs=capacity.jobs(config),
                        ci_memory_budget_gib=capacity.memory_budget_gib(config, caps),
                        ci_kinds=capacity.kinds(config),
                        ci_staging_slots=capacity.reservation(config)[0],
                        ci_staging_memory_gib=config.get("ci_staging_memory_gib"),
                        ci_staging_reservation_error=capacity.reservation(config)[1],
                        ci_pr_yields_to_nightly=capacity.nightly_yield(config),
                        ci_pr_yielding_to_nightly=bool(nightly),
                        ci_errors=slot_errors,
                        ci_inventory_grace=grace.status(config),
                        **({"shared_host": shared} if shared else {}),
                    ),
                )
                error = None
            except (FleetError, OSError, ValueError, KeyError) as exc:
                heartbeat.withdraw()
                admitted_before = ()
                message = str(exc)
                if message != error:
                    print("tauceti-fleet: " + message, file=sys.stderr, flush=True)
                    error = message
                with admission_lock():
                    atomic(
                        state_dir() / "admission.json",
                        dict(version=1, expires_at=time.time() + 15, workers=[], reason="controller error; run doctor"),
                    )
                atomic(
                    state_dir() / "status.json",
                    dict(machine_id=config["machine_id"], observed_at=time.time(), error=message,
                         controller_release=RUNNING_RELEASE, controller_pid=os.getpid(), live_update_protocol=1),
                )
                for slot in slots.values():
                    slot.next_vm = max(slot.next_vm, time.time() + 60)
            export.step(config, time.time())
            for _ in range(10):
                if stopping:
                    break
                time.sleep(0.5)
        heartbeat.stop()
        claims.stop()
        if not handover:
            with admission_lock():
                atomic(
                    state_dir() / "admission.json",
                    dict(version=1, expires_at=time.time() + 15, workers=[], reason="controller stopped"),
                )
        for slot in slots.values():
            slot.close()
        if handover:
            binary = str(Path.home() / ".local/bin/tauceti-fleet")
            os.execv(binary, [binary, "host-daemon"])


def status_report(config):
    from . import subscription_usage

    pressure = read(state_dir() / "lean-host-pressure.json", {})
    pressure = dict(pressure, healthy=0 <= time.time() - pressure.get("at", 0) <= 10) if "ci" in hostos.roles() else None
    return dict(
        machine_id=config["machine_id"],
        profile=config["profile"],
        ci_allowed=config["ci_allowed"],
        ci_enabled=config["ci_enabled"],
        ci_kinds=capacity.kinds(config),
        ci_max_jobs=capacity.jobs(config),
        ci_memory_budget_gib=capacity.memory_budget_gib(config),
        ci_staging_slots=capacity.reservation(config)[0],
        ci_staging_memory_gib=config.get("ci_staging_memory_gib"),
        ci_staging_reservation_error=capacity.reservation(config)[1],
        ci_pr_yields_to_nightly=capacity.nightly_yield(config),
        # Present (None when unset) on every host that supports --ci-pr-memory-gib.
        ci_pr_memory_gib=config.get("ci_pr_memory_gib"),
        ci_enrolled=bool(config.get("ci_broker_url")),
        workers_enabled=config["workers_enabled"],
        max_workers=config["max_workers"],
        self_tested=config.get("self_tested", False),
        lean_host_pressure=pressure,
        lean_statistics=read(state_dir() / 'lean-statistics-report.json', {}),
        ci_autoscale=read(state_dir() / "ci-autoscale.json", {}),
        status=read(state_dir() / "status.json", {}),
        activity=activity.cached(config["machine_id"]),
        ci_overview=ci_overview.cached(config),
        **subscription_usage.status(config),
        claude_credentials=claude_credentials.report(config, wait=False),
        **({"attention": needs} if (needs := attention.prepared()) or attention.enabled(config) else {}),
    )


def configure_status_export(payload):
    if payload.get("clear"):
        directory = None
    elif "directory" in payload:
        directory = payload["directory"]
        if not isinstance(directory, str) or not Path(directory).is_absolute() or not Path(directory).is_dir():
            raise FleetError("Status export needs an existing directory given as an absolute path")
    else:
        return dict(status_export=host_config().get("status_export"))
    update_host(status_export=directory)
    return dict(status_export=directory)


class StatusExport:
    """World-readable copy of the status object, for readers without access to this account."""

    INTERVAL = 30

    def __init__(self):
        self.attempted = 0
        self.error = None

    def step(self, config, now):
        directory = config.get("status_export")
        if not directory or now - self.attempted < self.INTERVAL:
            return
        self.attempted = now
        try:
            # store.atomic would create a missing directory private to this account.
            if not Path(directory).is_dir():
                raise FleetError(f"{directory} is not a directory")
            atomic(Path(directory) / (config["machine_id"] + ".json"),
                   dict(status_report(config), exported_at=now), mode=0o644)
            self.error = None
        except Exception as exc:
            # An OSError from mkstemp names a fresh temporary file on every attempt.
            key = (directory, type(exc), exc.errno) if isinstance(exc, OSError) and exc.errno else (directory, str(exc))
            if key != self.error:
                print(f"tauceti-fleet: status export failed: {exc}", file=sys.stderr, flush=True)
                self.error = key


def budget(payload):
    binary = executable("tauceti")
    if not binary:
        raise FleetError("TauCetiWorker is missing; run prepare")
    args = [binary, "budget", "--json"]
    from decimal import Decimal, InvalidOperation

    for name in ("grant", "set_grant", "grant_rate"):
        if payload.get(name) is not None:
            try:
                amount = Decimal(str(payload[name]))
                # A balance may be set below zero; additions and rates may not.
                if not amount.is_finite() or (amount < 0 and name != "set_grant"):
                    raise ValueError("amount")
            except (InvalidOperation, ValueError):
                raise FleetError("Grants and rates must be finite and nonnegative; balances finite") from None
            args.append("--" + name.replace("_", "-") + "=" + str(amount))  # "=" keeps negatives one argument
    return json.loads(run(args, timeout=30, env=budget_environment()).stdout)


def rpc(payload):
    if not isinstance(payload, dict):
        raise FleetError("Host request must be a JSON object")
    expected = payload.get("expected_machine_id")
    if expected is not None and expected != host_config()["machine_id"]:
        raise FleetError("Host identity differs from inventory; verify the SSH target before re-enrolling")
    action = payload.get("action")
    if action in ("ci-autoscale", "native-runner", "enroll", "reserve-staging") or (action == "doctor" and payload.get("smoke")):
        require_ci()
    if action == "ci-autoscale":
        from .ci_autoscale import host_action

        return host_action(payload)
    if action == "native-runner":
        if payload.get("prepare"):
            return native_runner.prepare()
        return native_runner.status()
    if action == "ci-tree":
        changes = {}
        if payload.get("setting") is not None:
            changes[ci_tree.SETTING] = payload["setting"]
        if payload.get("slots") is not None:
            changes[ci_tree.SLOTS_SETTING] = payload["slots"]
        if changes:
            update_host(validate=ci_tree.validate, **changes)
            event("ci_shared_tree_setting", value=payload.get("setting"), slots=payload.get("slots"))
        config = host_config()
        return dict(ci_tree.status(), enabled=ci_tree.enabled(config), slots=ci_tree.slots(config))
    if action == "nightly-yield":
        return set_nightly_yield(payload.get("setting"))
    if action == "configure":
        return configure(payload)
    if action == "enroll":
        from . import broker

        return broker.enroll(payload["broker"], code=payload["invitation"])
    if action == "prepare_update":
        config = host_config()
        if config["workers_enabled"] or config["ci_enabled"]:
            raise FleetError("Drain this host before updating")
        if vm.outstanding() or any(
            w.get("alive") and w.get("state") not in IDLE_STATES for w in worker_statuses()
        ):
            raise FleetError("Active work is still draining; wait before updating")
        stop_workers()
        return dict(quiescent=True)
    if action == "doctor":
        result = doctor()
        if payload.get("smoke"):
            result["smoke"] = vm.smoke()
        return result
    if action == "prepare":
        return prepare()
    if action == "enable":
        return enable(ci=payload.get("ci"), workers=bool(payload.get("workers")),
                      maximum=payload.get("maximum"), vcpus=payload.get("vcpus"),
                      memory_gib=payload.get("memory_gib"), disk_gib=payload.get("disk_gib"),
                      memory_budget_gib=payload.get("memory_budget_gib"), pr_memory_gib=payload.get("pr_memory_gib"))
    if action == "focus":
        return focus.configure(payload)
    if action == "attention":
        return attention.host_action(payload)
    if action == "slots":
        return configure_slots(payload)
    if action == "targets":
        return targets.configure(payload, worker_statuses())
    if action == "goal":
        return goal.configure(payload, worker_statuses())
    if action == "workers":
        return set_worker_policy(payload)
    if action == "schedule":
        from . import schedule

        return schedule.configure(payload)
    if action == "reserve-staging":
        return reserve_staging(payload["maximum"], payload.get("memory_gib"))
    if action == "infra-slots":
        return set_infra_slots(payload["count"], payload.get("pr_slots"))
    if action == "drain":
        return drain()
    if action == "clear-halt":
        return clear_halt(payload.get("worker"))
    if action == "budget":
        return budget(payload)
    if action == "snapshot":
        result = snapshot(refresh=False)
        result["lean_statistics"] = read(state_dir() / 'lean-statistics-report.json', {})
        result["status"] = read(state_dir() / "status.json", {})
        result["activity"] = activity.cached(host_config()["machine_id"])
        return result
    if action == "status-export":
        return configure_status_export(payload)
    if action == "status":
        return status_report(host_config())
    raise FleetError("Unknown host operation")
