"""A bounded rootless runner backend sharing Fleet's existing slot lifecycle."""

import ctypes
import json
import math
import os
import re
import secrets
import select
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from . import capabilities, capacity, ci_tree, ci_tree_guest, lean_guest, lean_pressure, lean_runtime, lean_statistics, native_inside
from .process import executable, run
from .store import FleetError, atomic, data_dir, host_config, locked, read, state_dir

IMAGE_REVISION = 2
DISK_START_GIB = 48
# Free space a priority-only guest needs before it gets native_inside.PRIORITY_DISK_BUDGET_GIB:
# that budget plus the guest's 8 GiB host-headroom threshold. The budget reserves nothing, and
# low host space retires every guest that sees it, not only the writer; this check keeps a host
# from starting a large guest it has no room for. Without the room, the slot starts an ordinary
# guest instead (vm._start).
PRIORITY_START_GIB = native_inside.PRIORITY_DISK_BUDGET_GIB + 8
# Whole-job RAM limit (systemd MemoryMax), not a reservation: admission and the
# Lean gate never set this much aside. A cold Mathlib-bump build at full Lake
# parallelism peaked at 91.6 GiB, so 96 GiB lets it finish. Every job unit sits
# in tauceti-fleet-ci.slice, whose own MemoryMax is the host's CI ceiling, so on
# a smaller host that ceiling is the effective limit.
MEMORY_GIB = 96
# A native guest's threads count against the host's CI slice. One PR build's
# cache restore has peaked at 6,666 tasks; the per-guest limit keeps one runaway
# guest from starving the others' thread creation.
TASKS_MAX = 16384
RUNTIME = "native-disk"
CGROUP_ROOT = Path("/sys/fs/cgroup")


# Infra slots run other repositories' ordinary GitHub workflows, which expect more of
# GitHub's runner image than TauCeti builds do. They get their own image; PR and
# staging slots keep the minimal one. Bump INFRA_IMAGE_REVISION to rebuild it.
INFRA_IMAGE_REVISION = 2
# Lake's `buildO` and `compileO` default to the system `cc`, not the toolchain's
# bundled clang, so Lean packages with C sources (doc-gen4's leansqlite,
# UnicodeBasic and MD4Lean, for instance) need one, as on GitHub's runner image.
# Every native image gets it; an image without a working `cc` never exports.
C_COMPILER_PACKAGES = "gcc libc6-dev"
INFRA_RUNNER_ENV = "/opt/tauceti-runner.env"
INFRA_PACKAGES = [
    "apt-get install -y software-properties-common",
    # Ubuntu 24.04's Git 2.43 lacks behaviour these workflows' tests rely on.
    "add-apt-repository -y ppa:git-core/ppa",
    "apt-get update",
    "apt-get install -y git nodejs",
    # GitHub-built toolcache Pythons find libpython only under /opt/hostedtoolcache.
    "install -d -o runner -g runner /opt/hostedtoolcache",
    "printf 'AGENT_TOOLSDIRECTORY=/opt/hostedtoolcache\\n' > " + INFRA_RUNNER_ENV,
]


def manifest_name(infra=False):
    # Keyed by revision, so exporting a new revision during a live update never
    # replaces the manifest the still-serving older controller reads. Revision 1
    # predates the key and used the plain name.
    revision = INFRA_IMAGE_REVISION if infra else IMAGE_REVISION
    return ("native-infra" if infra else "native") + (f"-r{revision}" if revision > 1 else "") + ".json"


def image(infra=False):
    return read(data_dir() / "images" / manifest_name(infra), {})


def ready(infra=False):
    value = image(infra)
    if not re.fullmatch(r"[a-f0-9]{64}", value.get("sha256", "")):
        return False
    root = data_dir() / "images/native" / value.get("sha256", "missing") / "rootfs"
    revision = INFRA_IMAGE_REVISION if infra else IMAGE_REVISION
    return value.get("revision") == revision and (root / "opt/actions-runner/bin/Runner.Listener").is_file()


def mapping_ok():
    try:
        return int(Path("/proc/sys/vm/max_map_count").read_text()) >= 1048576
    except (OSError, ValueError):
        return False


def selected(config):
    # Recovery may narrow ci_kinds to PR even on a mixed-class host. The
    # reservation count still describes the host's slots in that case.
    reserved = config.get("ci_staging_slots", 0)
    index = config.get("ci_slot", 0)
    kinds = config.get("ci_kinds", ["staging"])
    # Without a staging reservation, mixed runners must still accept staging.
    # Native setup has a weaker boundary and only registers for PR work.
    return (type(index) is int and type(reserved) is int
            and 0 <= reserved <= index < capacity.jobs(config)
            and (kinds == ["infra"] or "pr" in kinds and (kinds == ["pr"] or reserved > 0)))


def prepare_for_ci(config):
    """Provision the default PR backend before enabling or handing over CI."""
    infra = any(value["kind"] == "infra" for value in capacity.protected_slots(config).values())
    infra_image = prepare(config, infra=True) if infra else None
    if selected(dict(config, ci_slot=config.get("ci_staging_slots", 0))):
        return prepare(config)
    return infra_image


def is_native(value):
    return value.get("runtime") == RUNTIME


def idle_expired(value, own):
    idle = (is_native(value) and not value.get("busy") and not value.get("run_id")
            and own.get("status") == "online" and not own.get("busy"))
    if value.get("ci_kinds") == ["infra"]:
        # Protected infra slots are always wanted, so retiring an idle one only
        # restarts it: do that only to move it onto a newer infra image.
        current = image(True).get("sha256")
        return idle and bool(current) and value.get("native_image_sha256") != current
    return idle and time.time() - value.get("online_observed_at", time.time()) >= 300


def instances():
    from . import vm
    return [read(vm.slot_file({"ci_slot": slot}, "vm.json"), {}) for slot in vm.slots_in_use()]


def usage(value):
    result = run(["systemctl", "--user", "show", value["unit"], "-p", "MemoryCurrent", "-p", "ActiveState",
                  "-p", "SubState", "-p", "LoadState", "-p", "ControlGroup"], check=False)
    fields = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    inactive = (fields.get("ActiveState") in ("inactive", "failed") or fields.get("SubState") == "exited"
                or fields.get("LoadState") == "not-found")
    memory = dict(memory_bytes=None, memory_working_bytes=None, memory_clean_file_bytes=None)
    try:
        group = Path(fields["ControlGroup"])
        if not group.is_absolute() or group == Path("/") or ".." in group.parts:
            raise ValueError("Invalid native cgroup")
        group = CGROUP_ROOT / group.relative_to("/")
        current = int((group / "memory.current").read_text())
        stats = dict(line.split() for line in (group / "memory.stat").read_text().splitlines())
        clean = capabilities.clean_file_bytes({key: int(value) for key, value in stats.items()})
        memory.update(memory_bytes=current, memory_working_bytes=max(0, current - clean), memory_clean_file_bytes=clean)
    except (KeyError, OSError, ValueError):
        pass
    return memory, inactive


def status():
    active = []
    for value in instances():
        if not is_native(value):
            continue
        memory, inactive = usage(value)
        active.append(dict(instance=value["instance"], slot=value["slot"], unit=value["unit"],
                           phase=value.get("phase"), run_id=value.get("run_id"), **memory,
                           unit_inactive=inactive, memory_max_gib=value.get("memory_max_gib"),
                           disk_budget_gib=value.get("disk_budget_gib"), workspace_storage="disk",
                           progress=shared_json(Path(value["directory"]) / "control/native-progress.json", {})))
    return dict(pr_backend=RUNTIME, image=image(), ready=ready(), infra_image=image(True), infra_ready=ready(True),
                choice=read(state_dir() / "native-choice.json", {}),
                instances=active)


def choose(config, available):
    """Select disk-native before registration; startup faults remain explicit."""
    if not selected(config):
        return False
    from . import vm
    intent = read(vm.slot_file(config, "ci-registration.json"), {}) if config.get("ci_broker_url") else {}
    infra = config.get("ci_kinds") == ["infra"]
    # A lost registration reply must retain the original job classes. Infra
    # never runs in a VM: the start cancels a mismatched intent instead.
    if intent and not infra and intent.get("ci_kinds") not in (["pr"], ["infra"]):
        atomic(state_dir() / "native-choice.json", dict(at=time.time(), slot=config.get("ci_slot", 0),
               backend="vm", reason="preserve existing runner classes"))
        return False
    reason = (("native infra image not prepared" if infra else "native image not prepared") if not ready(infra) else
              "native host mapping limit is too small" if not mapping_ok() else None)
    atomic(state_dir() / "native-choice.json", dict(at=time.time(), slot=config.get("ci_slot", 0),
           backend=RUNTIME, reason=reason, available_bytes=available,
           startup_required_bytes=vm.START_MEMORY_BYTES))
    if reason:
        raise FleetError(reason)
    return True


def prepare(config=None, *, infra=False):
    """Export the prepared Ubuntu OS through a small, unregistered user VM.

    `infra=True` exports the infra slots' image, which adds INFRA_PACKAGES.
    """
    from . import vm
    config = config or host_config()
    prerequisites()
    vm.prepare_tools()
    root = data_dir() / "images"
    with locked(root / "native-prepare.lock"):
        base = read(root / "prepared.json", {})
        if not base or vm.digest(root / "prepared.qcow2") != base.get("sha256"):
            raise FleetError("Prepare and verify the ordinary VM image first")
        current = image(infra)
        if ready(infra) and current.get("vm_sha256") == base["sha256"]:
            return current
        staging = state_dir() / ("native-image-" + secrets.token_hex(6))
        staging.mkdir(mode=0o700)
        disk = staging / "disk.qcow2"
        unit = "tauceti-native-image-" + secrets.token_hex(4)
        archive = staging / "rootfs.tar.gz"
        run([executable("qemu-img"), "create", "-f", "qcow2", "-F", "qcow2", "-b", root / "prepared.qcow2", disk, "20G"])
        commands = [
            "mkdir /export; mount -t 9p -o trans=virtio,version=9p2000.L export /export",
            "systemctl mask --now apt-daily.timer apt-daily-upgrade.timer; systemctl mask apt-daily.service apt-daily-upgrade.service",
            "while systemctl is-active --quiet apt-daily.service || systemctl is-active --quiet apt-daily-upgrade.service; do sleep 1; done",
            "export DEBIAN_FRONTEND=noninteractive; apt-get update; apt-get install -y bubblewrap " + C_COMPILER_PACKAGES
            + "".join("; " + command for command in (INFRA_PACKAGES if infra else [])),
            # An incomplete image never exports: the archive is then missing.
            "cc --version && "
            + ("command -v node && git --version | grep -qv ' 2\\.43\\.' && test -s " + INFRA_RUNNER_ENV + " && " if infra else "")
            + "tar --numeric-owner --one-file-system --exclude=./export --exclude=./dev --exclude=./proc --exclude=./sys --exclude=./run --exclude=./tmp --exclude=./var/log --exclude=./lost+found -czf /export/rootfs.tar.gz -C / .",
            "echo FLEET_NATIVE_IMAGE_READY; sync; poweroff",
        ]
        seed = vm.cloud_seed(staging, commands, name=unit)
        args = vm.qemu_args(config, staging, disk, seed, small=True) + [
            "-fsdev", f"local,id=export,path={staging},security_model=none", "-device", "virtio-9p-pci,fsdev=export,mount_tag=export"]
        extracted = None
        complete = False
        try:
            result = run(vm.scope_args(unit, args, small=True), timeout=1800, check=False)
            if result.returncode or "FLEET_NATIVE_IMAGE_READY" not in (staging / "console.log").read_text(errors="replace"):
                raise FleetError(f"Native image preparation failed; inspect {staging / 'console.log'}")
            sha = vm.digest(archive)
            destination = root / "native" / sha
            destination.mkdir(parents=True, exist_ok=True, mode=0o700)
            extracted = destination / "rootfs"
            if extracted.exists():
                remove_root(extracted)
            extracted.mkdir()
            run(["unshare", "--user", "--map-auto", "--map-root-user", "tar", "--numeric-owner", "-xpf", archive, "-C", extracted], timeout=300)
            (extracted / "tmp").mkdir(mode=0o1777, exist_ok=True)
            (extracted / "tmp").chmod(0o1777)
            if not (extracted / "opt/actions-runner/bin/Runner.Listener").is_file():
                raise FleetError("Native rootfs export is missing the Actions runner")
            value = dict(revision=INFRA_IMAGE_REVISION if infra else IMAGE_REVISION, sha256=sha, vm_sha256=base["sha256"],
                         runner_version=base["runner_version"], prepared_at=time.time())
            atomic(root / manifest_name(infra), value)
            complete = True
        finally:
            run(["systemctl", "--user", "stop", unit + ".scope"], check=False)
            if not complete:
                for name in ("disk.qcow2", "seed.iso", "rootfs.tar.gz"):
                    (staging / name).unlink(missing_ok=True)
                if extracted is not None and extracted.exists():
                    remove_root(extracted)
        shutil.rmtree(staging)
        return value


def remove_root(root):
    run(["unshare", "--user", "--map-auto", "--map-root-user", "rm", "-rf", "--", root], timeout=120)
    if Path(root).exists():
        raise FleetError("Native filesystem cleanup is incomplete; retain instance ownership")


def stage(directory, jit, *, infra=False, shared_tree=None, large_disk=False):
    """Stage a small durable launch intent; allocate OS/workspace inside its unit.

    `infra=True` uses the infra image and omits the Lean pressure gate's job
    environment: those jobs are not TauCeti builds, and some of their tests read `LEAN`.
    `large_disk=True` (a priority-only PR guest the host has room for) records
    native_inside.PRIORITY_DISK_BUDGET_GIB; every other guest keeps DISK_BUDGET_GIB.
    """
    directory = Path(directory)
    value = image(infra)
    budget = native_inside.PRIORITY_DISK_BUDGET_GIB if large_disk and not infra else native_inside.DISK_BUDGET_GIB
    (directory / "control").mkdir(mode=0o700)
    (directory / "control/jit").write_text(jit)
    (directory / "control/jit").chmod(0o600)
    atomic(directory / "native.json", dict(image=value, disk_budget_gib=budget, memory_gib=MEMORY_GIB,
                                           lean_runtime=not infra, **({"shared_tree": shared_tree} if shared_tree else {})))
    return dict(runtime=RUNTIME, native_image_sha256=value["sha256"], workspace_storage="disk",
                disk_budget_gib=budget, memory_max_gib=MEMORY_GIB,
                vcpus=os.cpu_count(), memory_gib=MEMORY_GIB, memory_is_limit=True)


def materialize(directory):
    """Slow filesystem work belongs to the job unit, never the controller loop."""
    directory = Path(directory)
    value = read(directory / "native.json")["image"]
    source = data_dir() / "images/native" / value["sha256"] / "rootfs"
    root = directory / "rootfs"
    run(["unshare", "--user", "--map-auto", "--map-root-user", "cp", "-a", "--reflink=auto", source, root], timeout=120)
    for name, module in (("tauceti_lean_guest.py", lean_guest), ("tauceti_lean_statistics.py", lean_statistics),
                         ("tauceti-lean", lean_pressure), ("tauceti_native_inside.py", native_inside),
                         ("tauceti_ci_tree.py", ci_tree_guest)):
        target = root / "usr/local/bin" / name
        target.write_text(Path(module.__file__).read_text())
        target.chmod(0o755)
    if read(directory / "native.json").get("lean_runtime", True):
        # Its presence also tells the job unit to export the Lean gate's environment.
        (root / "opt/tauceti-lean-env").write_text(lean_runtime.STARTUP)


def prerequisites():
    """Check host capabilities without changing host sysctls or requiring root."""
    run(["unshare", "--user", "--map-auto", "--map-root-user", "--mount", "true"])
    if not mapping_ok():
        raise FleetError("Native CI requires host vm.max_map_count >= 1048576")


def argv(directory, *, offline=False):
    return [sys.executable, "-m", __name__, "serve-offline" if offline else "serve", str(directory)]


def properties():
    # .NET's W^X mapper uses a memfd with a large logical size. RLIMIT_FSIZE
    # applies to that RAM-backed file and kills the stock Actions listener.
    # Bound allocated RAM with the cgroup; the watchdog monitors allocated disk.
    return ["-p", f"MemoryMax={MEMORY_GIB}G", "-p", "OOMPolicy=kill", "-p", "OOMScoreAdjust=1000",
            "-p", f"TasksMax={TASKS_MAX}", "-p", "LimitFSIZE=infinity", "-p", "LimitCORE=0", "-p", "Delegate=yes", "-p", "TimeoutStopSec=8",
            "--setenv=PYTHONPATH=" + str(Path(__file__).resolve().parent.parent)]


def cleanup(value, *, asynchronous=False):
    """Release only stopped, owned instances; daemon cleanup never blocks on rm."""
    directory = Path(value["directory"])
    if directory.parent != state_dir() / "vms" or not re.fullmatch(r"[a-f0-9]{16}", directory.name):
        raise FleetError("Native cleanup instance ownership is invalid")
    if value.get("unit"):
        result = run(["systemctl", "--user", "is-active", value["unit"]], check=False)
        if result.returncode not in (3, 4):
            raise FleetError("Native unit has not stopped; retain instance ownership")
    # The unit (KillMode=control-group) and so every process that could use the entry is gone.
    ci_tree.release(directory.name)
    if not directory.exists():
        return True
    evidence = state_dir() / "native-results" / directory.name
    evidence.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not (evidence / "archived.json").exists():
        atomic(evidence / "instance.json", value)
        for name in ("native.json", "native-result.json", "native-samples.jsonl", "runner-console.log"):
            copy_diagnostic(directory / name, evidence / name)
        for name in ("native-progress.json", "native-resource-error.json", "events.jsonl"):
            copy_diagnostic(directory / "control" / name, evidence / name)
        (evidence / "telemetry").mkdir(exist_ok=True)
        telemetry = directory / "control/telemetry"
        if not telemetry.is_symlink():
            for name in ("phases.tsv", "lake-build.log", "ci-host-resources.json", "runner-diagnostic.log", "artifact-mappings.json",
                         # The Tools consumer's trusted record: shared-tree hit or miss, upper-layer size, verdict.
                         "shared-tree.json"):
                copy_diagnostic(telemetry / name, evidence / "telemetry" / name)
        atomic(evidence / "archived.json", dict(at=time.time()))
        # Bounded small evidence; live roots and their ownership are separate.
        archived = sorted((state_dir() / "native-results").glob("*/archived.json"), key=lambda p: p.stat().st_mtime)
        for old in archived[:-50]:
            shutil.rmtree(old.parent)
    if asynchronous:
        unit = "tauceti-native-cleanup-" + directory.name + ".service"
        fields = run(["systemctl", "--user", "is-active", unit], check=False)
        if fields.returncode == 0:
            return False
        if fields.returncode not in (3, 4):
            raise FleetError("Cannot establish native cleanup state; retain ownership")
        run(["systemctl", "--user", "reset-failed", unit], check=False)
        run(["systemd-run", "--user", "--quiet", "--unit=" + unit, "-p", "MemoryMax=256M", "-p", "RuntimeMaxSec=180",
             "unshare", "--user", "--map-auto", "--map-root-user", "rm", "-rf", "--", directory])
        return False
    remove_root(directory)
    return True


def copy_diagnostic(source, destination):
    """Diagnostics cannot block retirement on a FIFO, permissions or huge log."""
    try:
        fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as incoming:
            if not stat.S_ISREG(os.fstat(incoming.fileno()).st_mode):
                return
            with Path(destination).open("wb") as outgoing:
                outgoing.write(incoming.read(32 * 1024**2))
    except OSError:
        pass


def shared_json(path, default=None):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                return default
            raw = stream.read(512 * 1024 + 1)
            if len(raw) > 512 * 1024:
                return default
            value = json.loads(raw)
            return value if isinstance(value, dict) else default
    except (OSError, ValueError):
        return default


def parse_deadline(value):
    """A request's deadline_monotonic as a finite float, or None for anything else."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        value = float(value)
    except OverflowError:
        return None
    return value if math.isfinite(value) else None


def hook_lines(directory, offset=0, requests=None):
    """Only consume complete, bounded records; hooks are replayable after a restart.

    A guest's shared-tree refresh requests are collected into `requests` when given, as
    (request, the guest's deadline_monotonic or None), and are never part of the job's hook
    history.
    """
    path = Path(directory) / "control/events.jsonl"
    if not path.exists():
        return [], offset
    lines = []
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            return [], offset
        stream.seek(offset)
        while line := stream.readline(4097):
            if len(line) > 4096:
                raise FleetError("Native job hook record is too large")
            if not line.endswith(b"\n"):
                break
            offset = stream.tell()
            try:
                notice = json.loads(line)
            except ValueError:
                continue
            if (requests is not None and isinstance(notice, dict) and notice.get("kind") == SHARED_TREE_REQUEST
                    and isinstance(notice.get("request"), str) and re.fullmatch(r"[0-9a-f]{16,64}", notice["request"])
                    and len(requests) < SHARED_TREE_REFRESHES):
                requests.append((notice["request"], parse_deadline(notice.get("deadline_monotonic"))))
            if not isinstance(notice, dict) or notice.get("kind") not in ("ci_started", "ci_completed"):
                continue
            lines.append(line)
            if offset > 65536:
                raise FleetError("Native job hook history is too large")
    return lines, offset


SHARED_TREE_REQUEST = "shared_tree_refresh"
# The answer to each refresh request, in the guest's control link (`{}` is the request).
SHARED_TREE_ANSWER = "shared-tree-lease-{}.json"
# A refresh never binds later than this after the supervisor sees the request: the guest waits
# 30 seconds (native_inside.SHARED_TREE_WAIT) and then goes on with the entry it has. A request
# carrying the guest's own monotonic deadline also never binds within SHARED_TREE_MARGIN of it.
# Every refresh deadline is on CLOCK_MONOTONIC, which host and guest share (one kernel, no time
# namespace), so a wall-clock step cannot move one.
SHARED_TREE_REFRESH_SECONDS = 20
SHARED_TREE_MARGIN = 2
# A guest asks when its job starts; more than this many requests in one unit are ignored.
SHARED_TREE_REFRESHES = 4


# A held job-start refresh (hold_for_entry) looks for the new entry this often.
SHARED_TREE_HOLD_POLL = 5
# The guest acknowledges a hold with a `shared_tree_hold_ack` record in events.jsonl (the one
# control-link file its runner user may write), and the host binds after a hold only once it
# has: a guest that stopped waiting before the hold answer came, or whose hook predates holds,
# never acknowledges, and its job goes on unheld.
SHARED_TREE_HOLD_ACK = "shared_tree_hold_ack"
SHARED_TREE_ACK_SECONDS = 5
# How much of events.jsonl a refresh child reads looking for its request's records.
GUEST_EVENTS_BYTES = 1024**2


def start_refresh(directory, pid, request, hold=False, guest_deadline=None):
    """Answer one refresh request in a child, so the collection lock never holds the supervisor.

    `hold`: the unit's first request, which the job-start hook makes; only it may be held.
    `guest_deadline`: the request's own deadline_monotonic, as the supervisor parsed it.
    """
    deadline = time.monotonic() + SHARED_TREE_REFRESH_SECONDS
    return subprocess.Popen([sys.executable, "-m", "tauceti_fleet.native_runner", "refresh", str(directory), str(pid),
                             request, repr(deadline), "none" if guest_deadline is None else repr(float(guest_deadline)),
                             *(["hold"] if hold else [])],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def guest_event(directory, kind, request):
    """The guest's first events.jsonl record of `kind` for `request`, or None; never follows links."""
    try:
        fd = os.open(Path(directory) / "control/events.jsonl", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            return None
        content = stream.read(GUEST_EVENTS_BYTES)
    for line in content.splitlines():
        try:
            notice = json.loads(line)
        except ValueError:
            continue
        if isinstance(notice, dict) and notice.get("kind") == kind and notice.get("request") == request:
            return notice
    return None


def acknowledged(directory, request):
    return guest_event(directory, SHARED_TREE_HOLD_ACK, request) is not None


def hold_for_entry(directory, request, current, deadline):
    """At job start on the newest entry while the builder runs, wait a bounded time for its entry.

    The job would restore nearly all of main since its entry into its own upper layer
    (ci_tree.STALE_JOBS), so beyond the host's limit of such jobs it waits for the new entry.
    The hold answer, written only before the request's own `deadline`, gives `bind_by_monotonic`
    (one CLOCK_MONOTONIC for host and guest, which share a kernel and no time namespace); the
    guest's hook acknowledges it and waits until then and its own 30 seconds after. Returns
    (entry, monotonic bind deadline) to bind, or (None, reason) to go on with its entry as
    before: no build, a stale place free, the build ended without a new entry, holding off,
    late or unacknowledged, or the hold ran out. Each way on except "build-ended" records the
    job as running on a stale entry.
    """
    instance = directory.name
    identity = ci_tree.building()
    if identity is None:
        return None, None
    try:
        limit, seconds = ci_tree.stale_policy(host_config())
    except (FleetError, OSError, ValueError):
        limit, seconds = ci_tree.STALE_JOBS, ci_tree.HOLD_SECONDS
    bind_by = None
    while True:
        if bind_by is not None and time.monotonic() >= bind_by:
            ci_tree.take_stale(instance, identity, current.get("entry"))
            return None, "hold-expired"
        leased = ci_tree.refresh(instance, current)
        if leased is not None:
            if bind_by is None:
                return leased, deadline
            return leased, bind_by
        if bind_by is not None and ci_tree.building() is None:
            # Publication renames the entry in before the builder's unit ends: look once more.
            leased = ci_tree.refresh(instance, current)
            return (leased, bind_by) if leased is not None else (None, "build-ended")
        taken = ci_tree.take_stale(instance, identity, current.get("entry"), limit)
        if taken == "newer":
            continue
        if taken == "taken":
            return None, "stale-place"
        if taken == "ended":
            return None, "build-ended"
        if bind_by is None:
            reason = "not-held" if seconds <= 0 else "late" if time.monotonic() >= deadline else None
            if reason is None:
                bind_by = time.monotonic() + seconds
                atomic(directory / "control" / SHARED_TREE_ANSWER.format(request),
                       dict(request=request, at=time.time(), refreshed=False, hold=True, bind_by_monotonic=bind_by,
                            entry=current.get("entry"), build=identity,
                            stale_jobs=len(ci_tree.stale_jobs(exclude=instance)), limit=limit), mode=0o644)
                until = time.monotonic() + SHARED_TREE_ACK_SECONDS
                while not acknowledged(directory, request) and time.monotonic() < until:
                    time.sleep(.2)
                if not acknowledged(directory, request):
                    reason = "hold-unacknowledged"
            if reason is not None:
                ci_tree.take_stale(instance, identity, current.get("entry"))
                return None, reason
        time.sleep(max(0, min(SHARED_TREE_HOLD_POLL, bind_by - time.monotonic())))


def refresh_shared_tree(directory, pid, request, deadline=None, hold=False, guest_deadline=None):
    """Bind the newest shared-tree entry over a running guest's lease, if a newer one exists.

    A guest's lease is taken when it is staged, and its job may start long after: an entry
    published in between would go unused, and the job would restore everything since the older
    entry's commit into its own upper layer. The guest asks when its job starts, before any step
    reads the tree. The new entry is leased under the collection lock before it is bound, and
    the older lease stays until cleanup, since the older bind stays beneath the new one.
    Nothing binds without the request's own `guest_deadline` (CLOCK_MONOTONIC) or within
    SHARED_TREE_MARGIN of it: without one the host cannot know the guest is still waiting.
    """
    directory = Path(directory)
    deadline = deadline if deadline is not None else time.monotonic() + SHARED_TREE_REFRESH_SECONDS
    answer = dict(request=request, at=time.time(), refreshed=False)
    try:
        guest_deadline = parse_deadline(guest_deadline)
        if guest_deadline is not None:
            deadline = min(deadline, guest_deadline - SHARED_TREE_MARGIN)
        native = read(directory / "native.json", {})
        current = native.get("shared_tree")
        if ci_tree.guest_bind(current) is None:
            answer["reason"] = "not-leased"
        elif guest_deadline is None:
            answer.update(reason="no-deadline", entry=current.get("entry"), commit=current.get("commit"))
        else:
            leased = ci_tree.refresh(directory.name, current)
            held = None
            if leased is None and hold:
                leased, held = hold_for_entry(directory, request, current, deadline)
                if leased is not None:
                    deadline, held = held, None
            if leased is None:
                answer.update(reason=held or "newest", entry=current.get("entry"), commit=current.get("commit"))
            elif time.monotonic() >= deadline:
                # The guest may already be reading its entry; the extra lease ends at cleanup.
                answer.update(reason="late", entry=current.get("entry"), commit=current.get("commit"))
            else:
                run([sys.executable, "-m", "tauceti_fleet.native_runner", "inject", str(pid), leased["path"],
                     repr(deadline)], timeout=max(1, deadline - time.monotonic()) + 5)
                # The mount has changed: say so whatever happens to the record below.
                answer.update(refreshed=True, entry=leased["entry"], commit=leased.get("commit"),
                              previous=current.get("entry"))
                native.setdefault("shared_tree_at_start", current)
                native.update(shared_tree=leased, shared_tree_refreshed_at=time.time())
                try:
                    atomic(directory / "native.json", native)
                except OSError as error:
                    answer["record_error"] = f"{type(error).__name__}: {error}"[:200]
    except Exception as error:  # noqa: BLE001 - any failure must still answer, or a held guest waits on
        answer["reason"] = "error: " + f"{type(error).__name__}: {error}"[:200]
    # A held guest waits for this answer until its hold ends: retry a failed write briefly.
    for attempt in range(5):
        try:
            atomic(directory / "control" / SHARED_TREE_ANSWER.format(request), answer, mode=0o644)
            break
        except OSError:
            if attempt < 4:
                time.sleep(1)
    return answer


class MountAttributes(ctypes.Structure):
    _fields_ = [("attr_set", ctypes.c_uint64), ("attr_clr", ctypes.c_uint64),
                ("propagation", ctypes.c_uint64), ("userns_fd", ctypes.c_uint64)]


CLONE_NEWNS = 0x00020000
CLONE_NEWUSER = 0x10000000


def inject(pid, source, deadline=None):
    """Bind one pool entry read-only over a running guest's /opt/tauceti-shared-tree.

    Runs in its own single-threaded process, which joins the guest's user namespace (this account
    owns it), clones the entry in a private mount namespace that still sees the host's files, makes
    the clone read-only, nosuid, nodev and private, and attaches it in the guest's mount namespace.
    The guest never sees the pool, only the entry, as with the bind made when its unit starts.
    """
    source = Path(source)
    if ci_tree.guest_bind(dict(entry=source.name, path=str(source))) is None:
        raise FleetError("Not a shared-tree entry")
    if os.readlink(f"/proc/{pid}/ns/user") == os.readlink("/proc/self/ns/user"):
        raise FleetError("The guest has no user namespace of its own")
    libc = ctypes.CDLL(None, use_errno=True)

    def check(result, what):
        if result < 0:
            error = ctypes.get_errno()
            raise OSError(error, what + ": " + os.strerror(error))
        return result
    user = os.open(f"/proc/{pid}/ns/user", os.O_RDONLY | os.O_CLOEXEC)
    mount = os.open(f"/proc/{pid}/ns/mnt", os.O_RDONLY | os.O_CLOEXEC)
    # libc rather than os.setns/os.unshare, which need Python 3.12.
    check(libc.setns(user, CLONE_NEWUSER), "setns user")
    check(libc.unshare(CLONE_NEWNS), "unshare mount")
    # open_tree(AT_FDCWD, source, OPEN_TREE_CLONE | OPEN_TREE_CLOEXEC)
    tree = check(libc.syscall(428, -100, bytes(source), 1 | os.O_CLOEXEC), "open_tree")
    # MOUNT_ATTR_RDONLY | NOSUID | NODEV, MS_PRIVATE; mount_setattr(tree, "", AT_EMPTY_PATH, ...)
    attributes = MountAttributes(1 | 2 | 4, 0, 1 << 18, 0)
    check(libc.syscall(442, tree, b"", 0x1000, ctypes.byref(attributes), ctypes.c_size_t(ctypes.sizeof(attributes))),
          "mount_setattr")
    check(libc.setns(mount, CLONE_NEWNS), "setns mount")
    if deadline is not None and time.monotonic() >= deadline:
        raise FleetError("Shared-tree refresh is too late; the guest keeps its entry")
    # move_mount(tree, "", AT_FDCWD, GUEST_PATH, MOVE_MOUNT_F_EMPTY_PATH): over the guest's bind.
    check(libc.syscall(429, tree, b"", -100, ci_tree.GUEST_PATH.encode(), 4), "move_mount")


def reconcile_events(config, value):
    """Recover job ownership before ordinary dead-unit/result reconciliation."""
    if not is_native(value):
        return value
    try:
        lines, _ = hook_lines(value["directory"])
    except (OSError, ValueError, FleetError):
        # Bad diagnostics must not strand dead instance ownership.
        return value
    before = dict(value)
    for line in lines:
        notice = json.loads(line)
        if not value.get("run_id") and str(notice.get("run_id", "")).isdigit():
            value.update(busy=True, run_id=int(notice["run_id"]), job_started_at=notice.get("at", time.time()))
        if notice["kind"] == "ci_completed":
            value["native_completed_at"] = notice.get("at")
    if before != value:
        from . import vm
        atomic(vm.slot_file(config, "vm.json"), value)
    return value


class PressureRelay:
    """Expose only the existing pressure stream, never connect to a job path."""
    def __init__(self, directory):
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener.bind(str(Path(directory) / "pressure.sock"))
        self.listener.listen(2)
        self.listener.setblocking(False)
        self.parent, self.child = socket.socketpair()
        self.parent.setblocking(False)
        self.host = None
        self.to_host, self.to_guest = b"", b""
        self.ended = False

    def drop(self):
        if self.host:
            self.host.close()
        self.host = None
        self.to_host = b""

    def poll(self):
        if self.ended:
            return
        readers = [self.listener, self.parent] + ([self.host] if self.host else [])
        writers = ([self.parent] if self.to_guest else []) + ([self.host] if self.host and self.to_host else [])
        readable, writable, _ = select.select(readers, writers, [], 0)
        if self.listener in readable:
            self.drop()
            self.host, _ = self.listener.accept()
            self.host.setblocking(False)
            # Discard any interrupted JSON frame before a fresh publisher frame.
            self.to_guest += b"\n"
        if self.parent in readable:
            try:
                data = self.parent.recv(65536)
            except ConnectionResetError:
                data = b""
            if not data:
                self.ended = True
                self.drop()
                return
            if self.host:
                self.to_host = (self.to_host + data)[-65536:]
        try:
            if self.host and self.host in readable:
                data = self.host.recv(65536)
                if not data:
                    self.drop()
                elif len(self.to_guest) + len(data) > 65536:
                    self.drop()
                else:
                    self.to_guest += data
            if self.host and self.host in writable:
                self.to_host = self.to_host[self.host.send(self.to_host):]
        except (OSError, BlockingIOError):
            self.drop()
        if self.parent in writable:
            try:
                self.to_guest = self.to_guest[self.parent.send(self.to_guest):]
            except BlockingIOError:
                pass
            except (BrokenPipeError, ConnectionResetError):
                self.ended = True
                self.drop()

    def close(self):
        self.drop()
        self.listener.close()
        self.parent.close()
        self.child.close()


def publish_memory(directory):
    """Transport the existing absolute local OOM guard into offline /usr mounts."""
    relative = next(line[3:] for line in Path("/proc/self/cgroup").read_text().splitlines() if line.startswith("0::"))
    group = Path("/sys/fs/cgroup") / relative.lstrip("/")
    view = Path(directory) / "memory-view"
    view.mkdir(exist_ok=True)
    for name in ("memory.max", "memory.current", "memory.stat"):
        content = (group / name).read_text()
        fd, temporary = tempfile.mkstemp(dir=view)
        try:
            with os.fdopen(fd, "w") as stream:
                stream.write(content)
            os.chmod(temporary, 0o444)
            os.replace(temporary, view / name)
        finally:
            Path(temporary).unlink(missing_ok=True)


def payload(directory):
    # Root in the runner maps to the fleet UID. Anchor its cgroup namespace in
    # a child of the capped service, so even a new cgroupfs mount cannot expose
    # or raise the service's ancestor limit or reach another job's cgroup.
    relative = next(line[3:] for line in Path("/proc/self/cgroup").read_text().splitlines() if line.startswith("0::"))
    group = Path("/sys/fs/cgroup") / relative.lstrip("/") / "payload"
    group.mkdir(exist_ok=True)
    (group / "cgroup.procs").write_text(str(os.getpid()))
    os.execv(executable("unshare"), ["unshare", "--user", "--map-auto", "--map-root-user", "--mount", "--pid", "--ipc", "--uts", "--cgroup", "--fork", "--kill-child",
             sys.executable, "-m", "tauceti_fleet.native_runner", "inside", str(directory)])


def inside(directory):
    directory = Path(directory).resolve()
    root = directory / "rootfs"
    mount = executable("mount")
    run([mount, "--make-rprivate", "/"])
    run([mount, "--bind", root, root])
    socket.sethostname(b"tauceti-native")
    for name in ("dev", "proc", "run", "sys/fs/cgroup", "fleet-link", "var/log", "opt/actions-runner/_work"):
        (root / name).mkdir(parents=True, exist_ok=True)
    run([mount, "--bind", directory / "control", root / "fleet-link"])
    view = root / "usr/local/share/tauceti/native-memory"
    view.mkdir(parents=True, exist_ok=True)
    run([mount, "--bind", directory / "memory-view", view])
    run([mount, "-o", "remount,bind,ro", view])
    native = read(directory / "native.json", {})
    shared = ci_tree.guest_bind(native.get("shared_tree"))
    if shared is not None:
        # One leased entry, never the whole pool: an entry published later cannot be used
        # unpinned. Read-only, no set-ID or devices; the lease outlives every process here.
        target = root / ci_tree.GUEST_PATH.lstrip("/")
        target.mkdir(parents=True, exist_ok=True)
        run([mount, "--bind", shared, target])
        run([mount, "-o", "remount,bind,ro,nosuid,nodev", target])
    tree = ci_tree.builder_tree(native.get("ci_tree_builder"))
    if tree is not None:
        # The builder writes its .lake straight to the pool's staging tree, so removing the
        # guest's rootfs leaves it in place and publication is a rename.
        workspace = root / ci_tree.WORKSPACE.lstrip("/")
        for path in (workspace.parent.parent, workspace.parent, workspace, workspace / "pr", workspace / "pr/.lake"):
            path.mkdir(exist_ok=True)
            os.chown(path, 1000, 1000)
        run([mount, "--bind", tree, workspace / "pr/.lake"])
        os.chown(tree, 1000, 1000)
    run([mount, "-t", "tmpfs", "-o", "mode=755,size=16M", "tmpfs", root / "dev"])
    for name in ("null", "zero", "full", "random", "urandom", "tty"):
        (root / "dev" / name).touch()
        run([mount, "--bind", "/dev/" + name, root / "dev" / name])
    (root / "dev/shm").mkdir()
    run([mount, "-t", "tmpfs", "-o", "mode=1777,size=64M", "tmpfs", root / "dev/shm"])
    (root / "dev/fd").symlink_to("/proc/self/fd")
    for name, fd in (("stdin", 0), ("stdout", 1), ("stderr", 2)):
        (root / "dev" / name).symlink_to("/proc/self/fd/" + str(fd))
    run([mount, "-t", "proc", "proc", root / "proc"])
    run([mount, "-t", "tmpfs", "-o", "mode=755,size=32M", "tmpfs", root / "run"])
    resolver = root / "etc/resolv.conf"
    resolver.unlink(missing_ok=True)
    resolver.write_text(Path("/etc/resolv.conf").read_text())
    (root / "etc/hosts").write_text("127.0.0.1 localhost tauceti-native\n::1 localhost\n")
    (root / ".oldroot").mkdir(exist_ok=True)
    libc = ctypes.CDLL(None, use_errno=True)
    os.chdir(root)
    if libc.syscall(155, ctypes.c_char_p(b"."), ctypes.c_char_p(b".oldroot")) != 0:
        raise OSError(ctypes.get_errno(), "pivot_root failed")
    os.chdir("/")
    if libc.umount2(ctypes.c_char_p(b"/.oldroot"), 2) != 0:
        raise OSError(ctypes.get_errno(), "old root unmount failed")
    os.rmdir("/.oldroot")
    os.execve("/usr/bin/python3", ["python3", "/usr/local/bin/tauceti_native_inside.py"], bootstrap_environment(native))


def bootstrap_environment(native):
    """The trusted bootstrap's whole environment: nothing from the guest, its budget from native.json."""
    return dict(PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", HOME="/root", LANG="C.UTF-8",
                TAUCETI_NATIVE_PRESSURE_FD=os.environ["TAUCETI_NATIVE_PRESSURE_FD"],
                TAUCETI_NATIVE_DISK_BUDGET_GIB=str(disk_budget_gib(native)))


def disk_budget_gib(native):
    """The budget the host staged in native.json, which the guest cannot write; else the ordinary one."""
    value = native.get("disk_budget_gib")
    return value if type(value) is int and value in native_inside.DISK_BUDGETS_GIB else native_inside.DISK_BUDGET_GIB


IO_COUNTERS = ("rbytes", "wbytes", "rios", "wios", "dbytes", "dios")


def job_io(group, directory):
    """The job unit's cumulative block I/O on the instance filesystem's device.

    The unit's `io.stat` lists the filesystem device (an md array, say) and the member
    drives under it, so summing every row would count writes twice. Report the
    filesystem's own row and keep the rest for the record. Writeback the kernel
    attributes to the unit is included; XFS log writes and unlinks done by the
    asynchronous cleanup unit are not.
    """
    if group is None:
        return None
    try:
        devices = {}
        for line in (group / "io.stat").read_text().splitlines():
            name, *fields = line.split()
            # Only the standard counters; optional fields such as `depth=max` are not numbers.
            values = dict(field.split("=", 1) for field in fields if "=" in field)
            devices[name] = {key: int(values[key]) for key in IO_COUNTERS if values.get(key, "").isdigit()}
        device = os.stat(directory).st_dev
        name = f"{os.major(device)}:{os.minor(device)}"
        own = devices.get(name)
        if own is None:
            # A partition's writes are accounted to its whole disk.
            parent = Path(f"/sys/dev/block/{name}/..").resolve() / "dev"
            if parent.is_file():
                own = devices.get(parent.read_text().strip())
        return dict(device=name, at=time.time(), filesystem=own, devices=devices)
    except (OSError, ValueError):
        return None


def count_files(root, timeout=60):
    """Inodes in the instance root at job end: what cleanup is about to unlink."""
    started = time.monotonic()
    try:
        output = run(["unshare", "--user", "--map-auto", "--map-root-user", "du", "-sx", "--inodes", root],
                     timeout=timeout, check=False)
        # du exits 1 after unreadable or vanished entries but still prints its total.
        total = int(output.stdout.split()[0]) if output.returncode in (0, 1) and output.stdout.strip() else None
        return dict(inodes=total, partial=output.returncode == 1, seconds=round(time.monotonic() - started, 1))
    except (FleetError, ValueError, IndexError):
        return dict(inodes=None, partial=False, seconds=round(time.monotonic() - started, 1))


def serve(directory, *, offline=False):
    directory = Path(directory)
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(directory / "events.sock"))
    listener.listen(4)
    listener.setblocking(False)
    clients, history = [], []
    command = [sys.executable, "-m", "tauceti_fleet.native_runner", "payload", str(directory)]
    child = None
    relay = PressureRelay(directory)
    previous_signal = signal.getsignal(signal.SIGTERM)
    started, offset, next_sample = time.time(), 0, 0
    transport_ended = None
    refreshing, waiting, refreshes = None, [], 0
    code, failed = 75, {}
    requested_stop = False
    def stop(*_):
        nonlocal requested_stop
        requested_stop = True
        if child:
            child.terminate()
    signal.signal(signal.SIGTERM, stop)
    try:
        if not (directory / "rootfs").exists():
            materialize(directory)
        if requested_stop:
            code = 143
            return code
        if offline:
            # Explicit unregistered integration mode; the production launch path
            # always runs the stock Actions runner and cannot select this mode.
            script = '#!/bin/bash\nset -euo pipefail\ncd /opt/actions-runner/_work\nexec bash /fleet-link/offline-job.sh\n'
            run(["unshare", "--user", "--map-auto", "--map-root-user", "sh", "-c",
                 'cat > "$1"; chmod 755 "$1"', "sh", directory / "rootfs/opt/actions-runner/run.sh"], input=script)
        with (directory / "runner-console.log").open("ab", buffering=0) as log:
            if requested_stop:
                code = 143
                return code
            publish_memory(directory)
            child = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT, pass_fds=(relay.child.fileno(),),
                                     env=dict(os.environ, TAUCETI_NATIVE_PRESSURE_FD=str(relay.child.fileno())))
            relay.child.close()
            with (directory / "native-samples.jsonl").open("a", buffering=1) as samples:
                while True:
                    if requested_stop:
                        code = 143
                        break
                    relay.poll()
                    if relay.ended:
                        transport_ended = transport_ended or time.monotonic()
                        if time.monotonic() - transport_ended > 5 and child.poll() is None:
                            failed = dict(reason="native pressure transport closed")
                            break
                    publish_memory(directory)
                    try:
                        client, _ = listener.accept()
                        client.settimeout(.1)
                        clients.append(client)
                        try:
                            for line in history:
                                client.sendall(line)
                        except OSError:
                            clients.remove(client)
                            client.close()
                    except BlockingIOError:
                        pass
                    requests = []
                    try:
                        lines, offset = hook_lines(directory, offset, requests)
                    except (OSError, ValueError, FleetError):
                        # Telemetry cannot kill useful work or block other slots.
                        lines, requests = [], []
                    history.extend(lines)
                    for request, guest_deadline in requests:
                        if refreshes < SHARED_TREE_REFRESHES:
                            refreshes += 1
                            waiting.append((request, guest_deadline, refreshes == 1))
                    if refreshing is not None and refreshing.poll() is not None:
                        refreshing = None
                    if refreshing is None and waiting and child.poll() is None:
                        try:
                            request, guest_deadline, first = waiting.pop(0)
                            refreshing = start_refresh(directory, child.pid, request, hold=first,
                                                       guest_deadline=guest_deadline)
                        except OSError:
                            pass
                    for client in list(clients):
                        try:
                            for line in lines:
                                client.sendall(line)
                        except OSError:
                            clients.remove(client)
                            client.close()
                    # Drain hooks after poll reports exit too. The completion hook
                    # is often written just before the runner exits.
                    if child.poll() is not None:
                        code = child.wait()
                        break
                    if time.monotonic() >= next_sample:
                        relative = next(line[3:] for line in Path("/proc/self/cgroup").read_text().splitlines() if line.startswith("0::"))
                        group = Path("/sys/fs/cgroup") / relative.lstrip("/")
                        value = dict(at=time.time(), progress=shared_json(directory / "control/native-progress.json", {}))
                        for name in ("memory.current", "memory.peak", "memory.stat", "memory.events", "cpu.stat", "io.stat"):
                            try:
                                value[name] = (group / name).read_text()
                            except OSError:
                                value[name] = None
                        samples.write(json.dumps(value) + "\n")
                        next_sample = time.monotonic() + 5
                    time.sleep(.2)
    except (OSError, ValueError, FleetError) as error:
        failed = dict(reason="native supervisor failure", error=type(error).__name__)
    finally:
        if refreshing is not None and refreshing.poll() is None:
            refreshing.kill()
            refreshing.wait()
        if child and child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
        signal.signal(signal.SIGTERM, previous_signal)
        failed = failed or shared_json(directory / "control/native-resource-error.json", {})
        if not offline and not requested_stop and not failed and code == 0 and not any(
                str(json.loads(line).get("run_id", "")).isdigit() for line in history):
            failed = dict(reason="native runner exited without a job")
        group = None
        try:
            relative = next(line[3:] for line in Path("/proc/self/cgroup").read_text().splitlines() if line.startswith("0::"))
            group = Path("/sys/fs/cgroup") / relative.lstrip("/")
            peak = int((group / "memory.peak").read_text())
            memory_events = (group / "memory.events").read_text()
        except (OSError, ValueError, StopIteration):
            peak, memory_events = None, None
        result = dict(started_at=started, ended_at=time.time(), exit_code=code,
                      infrastructure_error=failed, requested_stop=requested_stop,
                      memory_peak_bytes=peak, memory_events=memory_events,
                      io=job_io(group, directory))
        # The terminal result is durable before any optional measurement.
        atomic(directory / "native-result.json", result)
        # A requested stop has only TimeoutStopSec to exit: measure nothing then.
        if (directory / "rootfs").exists() and not requested_stop:
            result["files"] = count_files(directory / "rootfs")
            result["io_before_removal"] = job_io(group, directory)
            atomic(directory / "native-result.json", result)
            removal = time.monotonic()
            try:
                remove_root(directory / "rootfs")
                result["removal_seconds"] = round(time.monotonic() - removal, 1)
                result["io_after_removal"] = job_io(group, directory)
                atomic(directory / "native-result.json", result)
            except FleetError:
                pass  # Ordinary recovery retains ownership and retries cleanup.
        for client in clients:
            client.close()
        listener.close()
        relay.close()
    return 75 if failed else code


def main():
    if sys.argv[1:2] == ["inject"]:
        inject(int(sys.argv[2]), sys.argv[3], float(sys.argv[4]))
        return 0
    if sys.argv[1:2] == ["refresh"]:
        refresh_shared_tree(sys.argv[2], int(sys.argv[3]), sys.argv[4], float(sys.argv[5]),
                            guest_deadline=None if sys.argv[6] == "none" else float(sys.argv[6]),
                            hold=sys.argv[7:8] == ["hold"])
        return 0
    action, directory = sys.argv[1:]
    if action == "payload":
        payload(directory)
    if action == "inside":
        inside(directory)
    if action in ("serve", "serve-offline"):
        return serve(directory, offline=action == "serve-offline")
    raise FleetError("Unknown native runtime action")


if __name__ == "__main__":
    raise SystemExit(main())
