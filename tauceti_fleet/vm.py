"""Disposable QEMU guests with no host mounts, bridges, Docker, or host sudo."""

import hashlib
import json
import os
import re
import secrets
import shlex
import shutil
import time
import urllib.request
from pathlib import Path

from . import ci_tree, github, lean_pressure, lean_runtime
from .capabilities import clean_file_bytes
from .process import executable, run
from .store import FleetError, atomic, config_dir, data_dir, event, host_config, locked, read, state_dir, try_lock

NIXPKGS = "github:NixOS/nixpkgs/b6018f87da91d19d0ab4cf979885689b469cdd41"
UBUNTU_URL = "https://cloud-images.ubuntu.com/noble/20260926/noble-server-cloudimg-amd64.img"
UBUNTU_SHA256 = "6a81c37564db9b1ee84e141922625e1d7c5b389b99bb3c572e0243607d5bb4d2"
IMAGE_REVISION = 3
GH_VERSION = "2.102.0"
GH_SHA256 = "bb766f710eef8ede859c18578c72c327597cd4c8a85b06001b1f3843c6019386"


def download(url, target, sha256):
    if len(sha256) != 64:
        raise FleetError("Download has no pinned SHA-256; refusing to fetch an executable/image")
    target = Path(target)
    if target.exists() and digest(target) == sha256:
        return
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = target.with_suffix(target.suffix + ".download")
    try:
        with urllib.request.urlopen(url, timeout=30) as source, temporary.open("wb") as dest:
            shutil.copyfileobj(source, dest)
        if digest(temporary) != sha256:
            raise FleetError(
                "Download checksum mismatch; retain the installed runtime and update the pinned release manifest"
            )
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def digest(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def prepare_tools():
    if not executable("uv"):
        raise FleetError("uv is missing: install uv in your account, then retry prepare")
    if not all(executable(n) for n in ("qemu-system-x86_64", "qemu-img", "cloud-localds")):
        if not executable("nix"):
            raise FleetError(
                "CI tools missing. Ask for qemu and cloud-image-utils, or use an existing user-accessible Nix installation"
            )
        for package, binaries in (("qemu", ("qemu-system-x86_64", "qemu-img")), ("cloud-utils", ("cloud-localds",))):
            roots = data_dir() / "runtime-roots"
            roots.mkdir(parents=True, exist_ok=True)
            result = run(
                [
                    "nix",
                    "--extra-experimental-features",
                    "nix-command flakes",
                    "build",
                    "--out-link",
                    roots / package,
                    "--print-out-paths",
                    NIXPKGS + "#" + package,
                ],
                timeout=1800,
            )
            root = Path(result.stdout.strip().splitlines()[-1])
            for name in binaries:
                (data_dir() / "bin").mkdir(parents=True, exist_ok=True)
                link = data_dir() / "bin" / name
                link.unlink(missing_ok=True)
                link.symlink_to(root / "bin" / name)


def cloud_seed(directory, commands, *, name):
    # JSON is valid YAML. Paths/commands are never interpolated into YAML syntax.
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    user = dict(
        users=[dict(name="runner", shell="/bin/bash", lock_passwd=True, sudo=["ALL=(ALL) NOPASSWD:ALL"])],
        ssh_pwauth=False,
        disable_root=True,
        # cloud-init continues between separate runcmd entries on failure.
        # One fail-fast script makes every prerequisite gate the final marker.
        runcmd=[["bash", "-euc", "\n".join(commands)]],
    )
    (directory / "user-data").write_text("#cloud-config\n" + json.dumps(user))
    os.chmod(directory / "user-data", 0o600)
    (directory / "meta-data").write_text(json.dumps({"instance-id": name, "local-hostname": "tauceti-ci"}))
    run(
        [executable("cloud-localds"), directory / "seed.iso", directory / "user-data", directory / "meta-data"],
        timeout=30,
    )
    os.chmod(directory / "seed.iso", 0o600)
    return directory / "seed.iso"


# Kernel OOM scores of guest QEMUs, for when combined RAM reaches the shared CI
# (tauceti.slice) ceiling. The kernel then kills the process with the highest
# RSS plus OOMScoreAdjust/1000 of the ceiling; at equal scores, the largest guest.
# Guest RAM is overcommitted (a PR guest sees the whole ceiling), so a nightly guest
# near its 64 GiB and a PR guest near 55 GiB together fill a 112 GiB ceiling, and the
# nightly, being larger, was the victim: 4 hours of a once-a-day build lost to save a
# PR build that recovery re-queues anyway (tauchonki, 17 Dec 2026). The nightly runs
# at 100, the lowest a user manager grants (systemd clamps lower requests to its own
# 100); guests that take PR jobs run at 500, level with worker processes. The gap is
# 0.4 of the ceiling, so a PR guest goes first unless it holds about 45 GiB less than
# the nightly. Scores are set at launch; running guests keep theirs across updates.
NIGHTLY_OOM_SCORE_ADJUST = 100
PR_OOM_SCORE_ADJUST = 500


def oom_properties(config, *, native=False):
    """systemd-run properties choosing a guest's place in the kernel's OOM order.

    The docs guest goes first: its QEMU is one large process at the highest OOM
    score, so the kernel picks it before other VM guests and most build processes,
    and its next run resumes from the last saved docs state. Every other guest keeps
    ManagedOOMPreference=avoid, so systemd-oomd prefers worker units.
    """
    kinds = config.get("ci_kinds") or []
    if native:
        # native_runner.properties() sets its own OOMScoreAdjust=1000.
        return ["-p", "ManagedOOMPreference=avoid"]
    if kinds == ["docs"]:
        return ["-p", "OOMScoreAdjust=1000"]
    if kinds == ["nightly"]:
        score = NIGHTLY_OOM_SCORE_ADJUST
    elif "pr" in kinds:
        score = PR_OOM_SCORE_ADJUST
    else:
        return ["-p", "ManagedOOMPreference=avoid"]
    return ["-p", f"OOMScoreAdjust={score}", "-p", "ManagedOOMPreference=avoid"]


def qemu_args(config, directory, disk, seed, *, small=False, shape=None, discard=False, events=True):
    from .capacity import guest_shape

    shape = shape or (dict(vcpus=2, memory_gib=2) if small else guest_shape(config))
    return [
        executable("qemu-system-x86_64"),
        "-enable-kvm",
        "-cpu",
        "host",
        "-smp",
        str(shape["vcpus"]),
        "-m",
        str(shape["memory_gib"] * 1024),
        "-display",
        "none",
        "-no-reboot",
        "-monitor",
        "none",
        "-serial",
        "file:" + str(directory / "console.log"),
        "-drive",
        f"file={disk},format=qcow2,if=virtio,werror=report,rerror=report" + (",discard=unmap" if discard else ""),
        "-drive",
        f"file={seed},format=raw,media=cdrom,readonly=on",
        "-netdev",
        "user,id=net0",
        "-device",
        "virtio-net-pci,netdev=net0",
        "-device",
        "virtio-balloon-pci,free-page-reporting=on",
        *([
            "-chardev", f"socket,id=events,path={directory / 'events.sock'},server=on,wait=off",
            "-device", "virtio-serial", "-device", "virtserialport,chardev=events,name=org.tauceti.events",
        ] if events else []),
        *([] if small else [
            "-chardev", f"socket,id=pressure,path={directory / 'pressure.sock'},server=on,wait=off",
            "-device", "virtserialport,chardev=pressure,name=org.tauceti.pressure",
        ]),
    ]


def scope_args(name, argv, *, small=False):
    return [
        "systemd-run",
        "--user",
        "--quiet",
        "--scope",
        "--unit=" + name,
        "--slice=tauceti-fleet-ci.slice",
        "-p",
        "MemoryMax=" + ("3G" if small else "infinity"),
        *argv,
    ]


def prepare_image(config=None):
    config = config or host_config()
    prepare_tools()
    root = data_dir() / "images"
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with try_lock(root / "prepare.lock") as acquired:
        if not acquired:
            raise FleetError("Image preparation already in progress; retry after it finishes")
        if (root / "prepared.json").exists():
            manifest = read(root / "prepared.json")
            if digest(root / "prepared.qcow2") != manifest["sha256"]:
                raise FleetError("Prepared VM image was modified; remove it and run prepare to rebuild")
            if manifest.get("image_revision") == IMAGE_REVISION and time.time() - manifest["prepared_at"] < 14 * 86400:
                return manifest
        download(UBUNTU_URL, root / "ubuntu.qcow2", UBUNTU_SHA256)
        release = github.request("repos/actions/runner/releases/latest")
        asset = next(
            a
            for a in release["assets"]
            if a["name"].startswith("actions-runner-linux-x64-") and a["name"].endswith(".tar.gz")
        )
        checksum = (asset.get("digest") or "").removeprefix("sha256:")
        if len(checksum) != 64:
            raise FleetError("GitHub runner release has no SHA-256 digest; cannot prepare a trusted image")
        staging = root / "prepare"
        staging.mkdir(exist_ok=True, mode=0o700)
        disk = staging / "disk.qcow2"
        disk.unlink(missing_ok=True)
        run([executable("qemu-img"), "create", "-f", "qcow2", "-F", "qcow2", "-b", root / "ubuntu.qcow2", disk, "20G"])
        # gcc and libc6-dev supply the system `cc` that Lake's C builds call (see
        # native_runner.C_COMPILER_PACKAGES). Native images install them on export
        # too, so they do not depend on the base image having been rebuilt.
        commands = [
            "export DEBIAN_FRONTEND=noninteractive; apt-get update; apt-get install -y ca-certificates curl git sudo python3 jq libicu74 libssl3t64 zlib1g libkrb5-3 liblttng-ust1t64 gcc libc6-dev",
            "curl --fail --location https://github.com/cli/cli/releases/download/v"
            + GH_VERSION
            + "/gh_"
            + GH_VERSION
            + "_linux_amd64.tar.gz -o /tmp/gh.tar.gz; echo "
            + shlex.quote(GH_SHA256 + "  /tmp/gh.tar.gz")
            + " | sha256sum -c -; tar xzf /tmp/gh.tar.gz -C /tmp; install /tmp/gh_"
            + GH_VERSION
            + "_linux_amd64/bin/gh /usr/local/bin/gh; rm -rf /tmp/gh.tar.gz /tmp/gh_"
            + GH_VERSION
            + "_linux_amd64; gh --version",
            "mkdir -p /opt/actions-runner; cd /opt/actions-runner; curl --fail --location "
            + shlex.quote(asset["browser_download_url"])
            + " -o runner.tar.gz; echo "
            + shlex.quote(checksum + "  runner.tar.gz")
            + " | sha256sum -c -; tar xzf runner.tar.gz; rm runner.tar.gz; chown -R runner:runner .",
            "cloud-init clean --logs --seed; rm -f /etc/ssh/ssh_host_*; truncate -s 0 /etc/machine-id; echo FLEET_IMAGE_READY; sync; poweroff",
        ]
        seed = cloud_seed(staging, commands, name="fleet-prepare-" + secrets.token_hex(6))
        unit = "tauceti-fleet-image-" + secrets.token_hex(4)
        require_helper_memory()
        try:
            result = run(
                scope_args(unit, qemu_args(config, staging, disk, seed, small=True), small=True),
                timeout=1200,
                check=False,
            )
        finally:
            run(["systemctl", "--user", "stop", unit + ".scope"], check=False)
        if result.returncode:
            raise FleetError(f"Image preparation failed; inspect {staging / 'console.log'}")
        console = (staging / "console.log").read_text(errors="replace")
        if "FLEET_IMAGE_READY" not in console:
            raise FleetError(f"Guest did not shut down cleanly; inspect {staging / 'console.log'}")
        # Flatten: future guests do not depend on a mutable backing chain.
        replacement = root / "prepared.next.qcow2"
        replacement.unlink(missing_ok=True)
        run([executable("qemu-img"), "convert", "-O", "qcow2", disk, replacement], timeout=120)
        os.chmod(replacement, 0o400)
        os.replace(replacement, root / "prepared.qcow2")
        manifest = dict(
            version=1,
            image_revision=IMAGE_REVISION,
            sha256=digest(root / "prepared.qcow2"),
            ubuntu_sha256=UBUNTU_SHA256,
            runner_version=release["tag_name"],
            runner_sha256=checksum,
            gh_version=GH_VERSION,
            gh_sha256=GH_SHA256,
            prepared_at=time.time(),
        )
        atomic(root / "prepared.json", manifest)
        shutil.rmtree(staging)
        return manifest


# Shared across CI slots, including replacements and recovery attempts.
CI_START_GAP_SECONDS = 10
CONTROL_START_GAP_SECONDS = 2
SMALL_CONTROL_KINDS = (["control"], ["queue-control"], ["pr-status"])


def control_boot_reservation(*, fit=False, budgeted=False):
    """Reserve untouched RAM of small guests until online or accepting a job.

    Their measured RSS can still be tiny immediately after launch. Counting
    their remaining shape prevents faster starts from overfilling the slice.
    Already charged cgroup RAM is present in the measured slice usage.

    `fit` (pr_fit_room's figure) counts only guest RAM already touched: the guest's
    anonymous memory less up to PR_QEMU_OVERHEAD_GIB of QEMU's own, as for running
    guests (untouched_by_peer); host file cache is not guest RAM. The shared start check
    keeps the cgroup's whole charge. `budgeted` (the launch-time check, after JIT
    registration) also returns None once the scan budget is spent, so the caller falls
    back to its earlier figure, and treats a lookup that timed out as unknown usage
    (the full reservation) rather than raising. Unit lookups are cached per pass.
    """
    reserved = 0
    for index in slots_in_use():
        value = read(slot_file({"ci_slot": index}, "vm.json"), {})
        if (value.get("ci_kinds") not in SMALL_CONTROL_KINDS
                or value.get("online_observed_at") or value.get("busy")):
            continue
        charged = 0
        if value.get("unit"):
            relative = unit_group(value["unit"], budgeted=budgeted, **({"timeout": 5} if budgeted else {}))
            if relative == UNQUERIED:
                return None
            if relative == TIMED_OUT and not budgeted:
                raise FleetError("systemctl timed out showing a control guest; no automatic mutation retry")
            if relative not in (None, TIMED_OUT, ""):
                group = Path("/sys/fs/cgroup") / relative.lstrip("/")
                if fit or budgeted:
                    held = guest_held_bytes(group, None)
                    if held is None and budgeted:
                        return None  # Unreadable: the caller keeps the start check's figure.
                    # Unknown usage (0) retains the full conservative reservation.
                    charged = max(0, (held or 0) - PR_QEMU_OVERHEAD_GIB * 1024**3)
                else:
                    try:
                        charged = max(0, int((group / "memory.current").read_text()))
                    except (OSError, ValueError):
                        pass  # Unknown usage retains the full conservative reservation.
        reserved += max(0, value.get("memory_gib", 8) * 1024**3 - charged)
    return reserved


def start(config):
    from .capacity import for_slot

    config = for_slot(saved_pr_memory_cap(config), config.get("ci_slot", 0))
    with locked(slot_file(config, "vm.lock")):
        prior = read(slot_file(config, "vm.json"), {})
        if prior.get("unit"):
            result = run(["systemctl", "--user", "is-active", prior["unit"]], check=False)
            if result.returncode == 0:
                return prior
        # All callers, including enable and recovered placements, share this
        # gate. A deferred start returns immediately; never sleep the daemon.
        with locked(state_dir() / "ci-start.lock"):
            path = state_dir() / "ci-start-pace.json"
            boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
            pace = read(path, {})
            now = time.monotonic()
            if pace.get("boot_id") == boot:
                if pace.get("starting"):
                    # The previous caller died mid-start. Its guest may have
                    # only just launched; apply a fresh startup interval before retrying.
                    atomic(path, dict(boot_id=boot, next_start_monotonic=now + CI_START_GAP_SECONDS))
                    return {}
                if now < pace.get("next_start_monotonic", 0):
                    return {}
            elif not pace:
                # Adopt recent starts made before this gate was installed.
                latest = max((read(slot_file({"ci_slot": i}, "vm.json"), {}).get("started_at", 0)
                              for i in slots_in_use()), default=0)
                remaining = CI_START_GAP_SECONDS - (time.time() - latest)
                if 0 < remaining <= CI_START_GAP_SECONDS:
                    atomic(path, dict(boot_id=boot, next_start_monotonic=now + remaining))
                    return {}
            from . import native_runner
            # Within a controller pass the slots share these lookups' outcomes (_shared_outcomes).
            _shared_check["active"] = True
            try:
                available = start_memory_available()
                boot_reservation = control_boot_reservation()
            finally:
                _shared_check["active"] = False
            small_control = config.get("ci_kinds") in SMALL_CONTROL_KINDS
            measured_available = available
            if available is not None:
                available = max(0, available - boot_reservation)
            native = native_runner.choose(config, available)
            # A native infra guest is a cgroup-limited process tree with no VM boot
            # to settle; its RAM grows with the job, as the startup check expects.
            fast_control = (small_control or (native and config.get("ci_kinds") == ["infra"])) and available is not None
            config = dict(config, _ci_backend=native_runner.RUNTIME if native else "vm", _ci_start_available=available,
                          _ci_start_measured_available=measured_available, _ci_start_boot_reservation=boot_reservation)
            if native and config.get("ci_kinds") != ["infra"]:
                config["ci_kinds"] = ["pr"]
            _shared_check["active"] = True
            try:
                memory_ok = start_memory_ok(config)
            finally:
                _shared_check["active"] = False
            if not memory_ok:
                # Defer without consuming the startup interval; the slot retries in 5s.
                return {}
            fitted = config if native else pr_guest_fit(config)
            if fitted is None:
                # Also deferred without consuming the startup interval; later slots in this
                # pass reuse the shared check's lookups (_shared_outcomes).
                return {}
            config = fitted

            def reserve(*, starting=False):
                # Heavy guests keep their existing ten-second settling time.
                # Small, isolated control VMs need only two seconds, backed by
                # explicit reservations for every unobserved control boot, and
                # so do native infra guests, which have no boot to reserve.
                gap = CONTROL_START_GAP_SECONDS if fast_control and not starting else CI_START_GAP_SECONDS
                atomic(path, dict(boot_id=boot, next_start_monotonic=time.monotonic() + gap, starting=starting,
                                  measured_available_bytes=measured_available, boot_reserved_bytes=boot_reservation))

            # Reserve before registration for crash safety, then measure the
            # interval from launch completion (or a failed attempt).
            reserve(starting=True)
            try:
                value = _start(config)
            finally:
                reserve()
            if value and config.get("_ci_fit"):
                pr_guest_launched(config, value)
            return value


# A new guest's boot and job setup allocate memory the Lean compiler gate never
# sees. Require the gate's two-worst-file headroom plus about 2 GiB of guest
# boot overhead, so new guests cannot fill the shared slice the gate protects.
START_MEMORY_BYTES = 20 * 1024**3
STAGING_START_MEMORY_BYTES = 14 * 1024**3
_start_memory_deferred = False


def saved_pr_memory_cap(config):
    """`config` with host.json's current PR guest cap, not the cap of the caller's earlier snapshot.

    An `enable` that set the cap has returned by the time a guest starts after it, so that
    guest gets the cap. With no readable host.json the caller's value stands.
    """
    try:
        saved = read(config_dir() / "host.json")
    except FleetError:
        saved = None
    if not isinstance(saved, dict):
        return config
    return dict(config, ci_pr_memory_gib=saved.get("ci_pr_memory_gib"))


def start_memory_available():
    """Available memory within the CI slice and its parents, or None if unmeasurable.

    The slice's control group is looked up through the per-pass cache (unit_group); a
    lookup that times out raises FleetError, as before.
    """
    relative = unit_group(CI_SLICE)
    if relative == TIMED_OUT:
        raise FleetError("systemctl timed out showing the CI slice; no automatic mutation retry")
    if not relative or not (Path("/sys/fs/cgroup") / relative.lstrip("/")).is_dir():
        return None
    try:
        return lean_pressure.memory(relative)[1]
    except (OSError, ValueError, KeyError):
        return None


# Image preparation and smoke guests run in 3 GiB scopes inside the CI slice, which
# shares its parent ceiling with running workers. Booting one with less than this
# free there could make a worker the victim of the parent's OOM kill.
HELPER_START_MEMORY_BYTES = 6 * 1024**3


def require_helper_memory():
    """Refuse a preparation or smoke guest that the shared ceiling cannot hold."""
    available = start_memory_available()
    if available is not None and available < HELPER_START_MEMORY_BYTES:
        raise FleetError(f"Only {available / 1024**3:.1f} GiB is free under the shared CI and worker ceiling; "
                         f"a preparation guest needs {HELPER_START_MEMORY_BYTES // 1024**3} GiB. Retry when running work frees memory")


# TauCetiWorker's repair workers. TauCetiFleet's controller sets this slice's memory.high
# to what the VMs leave under the shared ceiling (host.refresh_repair_memory).
REPAIR_SLICE = "tauceti-repair.slice"


def repair_forced_to_swap():
    """True while the repair slice's memory.high is below its unreclaimable use.

    The controller then makes the kernel swap repair's memory to free room under the
    shared ceiling for the VMs. Under that squeeze the repair slice's memory pressure
    climbs, and systemd-oomd kills a whole repair unit at 80% for 30 s (tauchonki2,
    10 to 12 Dec 2026). Memory taken from repair is for staging (decision 111), not
    for the next PR guest. False where there is no repair slice or no finite limit.
    """
    # Looked up through the per-pass cache (unit_group); a timeout fails the start, as before.
    relative = unit_group(REPAIR_SLICE)
    if relative == TIMED_OUT:
        raise FleetError("systemctl timed out showing the repair slice; no automatic mutation retry")
    relative = relative or ""
    cg = Path("/sys/fs/cgroup") / relative.lstrip("/")
    if not relative or not cg.is_dir():
        return False
    try:
        high = (cg / "memory.high").read_text().strip()
        if high == "max":
            return False
        stats = {k: int(v) for k, v in (line.split() for line in (cg / "memory.stat").read_text().splitlines())}
        pinned = int((cg / "memory.current").read_text()) - clean_file_bytes(stats)
    except (OSError, ValueError, KeyError):
        return False
    return int(high) < pinned


def start_memory_ok(config=None):
    """Unmeasurable memory does not block CI; a measured shortfall defers the start.

    PR-only guests also wait while the controller is forcing repair to swap
    (repair_forced_to_swap); staging, control and other protected guests do not.
    """
    global _start_memory_deferred
    kinds = (config or {}).get("ci_kinds") or []
    if "pr" in kinds and "staging" not in kinds and repair_forced_to_swap():
        if _start_memory_deferred != "repair":
            print("CI guest start deferred: the repair slice is being forced to swap", flush=True)
        _start_memory_deferred = "repair"
        return False
    available = config["_ci_start_available"] if config and "_ci_start_available" in config else start_memory_available()
    required = STAGING_START_MEMORY_BYTES if (config or {}).get("ci_kinds") == ["staging"] else START_MEMORY_BYTES
    if (config or {}).get("ci_kinds") in (["control"], ["pr-status"]):
        required = 5 * 1024**3
    if (config or {}).get("ci_kinds") == ["queue-control"]:
        required = 9 * 1024**3
    deferred = available is not None and available < required
    if deferred and _start_memory_deferred is not True:
        reservation = (config or {}).get("_ci_start_boot_reservation", 0)
        detail = f" ({config['_ci_start_measured_available'] / 1024**3:.1f} GiB measured, {reservation / 1024**3:.1f} GiB reserved for control boots)" if reservation else ""
        print(
            f"CI guest start deferred: {available / 1024**3:.1f} GiB available{detail}, "
            f"{required / 1024**3:.0f} GiB required",
            flush=True,
        )
    elif _start_memory_deferred and not deferred:
        print("CI guest starts resumed: memory available", flush=True)
    _start_memory_deferred = deferred
    return not deferred


# A PR guest's QEMU keeps the RAM its build touches until the job ends: free-page
# reporting returns only pages the guest frees, not its page cache (ref-380). A
# 112 GiB PR guest that touched 42 to 64 GB on tauchonki kept MemAvailable under the
# workers' 20 GiB admission reserve for its whole job, so 0 of 60 workers ran for
# hours, and back-to-back guests repeated it (TauCetiWorker ref-568, ref-569, 26 Dec
# 2026). So on a host that also runs workers, a shared slot's VM guest that takes PR
# jobs gets at most the RAM that, if it and every other live VM guest on the host
# touched all of their RAM (plus PR_QEMU_OVERHEAD_GIB for its QEMU), would still leave
# the workers' reserve and one worker's footprint above it (Scaler grows the allowance
# only by whole footprints above the reserve, so a host at 0 workers could otherwise
# never admit one), and would leave CI's two-file compiler margin under the CI slice's
# own and ancestor memory ceilings. Its vCPUs are cut in proportion, so each Lean
# process keeps the full shape's share (the nightly build failed with 96 CPUs exposed
# at a 54 GiB cap). The fit is checked again with fresh measurements just before QEMU
# starts (pr_guest_refit), after JIT registration and disk creation.
# Below PR_MIN_MEMORY_GIB the start waits PR_MEMORY_DEFER_SECONDS for memory to
# return (a retiring guest, finishing rounds), then starts at that minimum anyway if
# CI's hard ceilings have room for it now: PR CI throughput is short too, and its job
# could not go to a busy host's runner instead. That check leaves out the other
# guests' growth (the overcommit CI's guests already share): on tauchonki a warm idle
# nightly guest's 62 GiB of untouched shape would otherwise keep the PR slot empty for
# as long as it stays warm (112 GiB ceiling, 19 GiB compiler margin). A ceiling too
# small to hold the minimum even with nothing else running caps it at what it could
# hold, at least PR_MIN_MEMORY_FLOOR_GIB (pr_fit_minimum), and the fitted event says so. The size is chosen at boot; an idle guest keeps it until its
# job ends. Protected and reserved staging slots keep their shape. host.json
# `ci_pr_min_memory_gib` (0 turns this off; otherwise at least PR_MIN_MEMORY_FLOOR_GIB)
# and `ci_pr_memory_defer_seconds` override the defaults.
PR_MIN_MEMORY_GIB = 32
# A guest needs one worst-case Lean file (about 8.8 GiB) free inside it after its
# kernel, runner and Lake, or no compiler there can ever start.
PR_MIN_MEMORY_FLOOR_GIB = 16
PR_MEMORY_DEFER_SECONDS = 300
PR_QEMU_OVERHEAD_GIB = 2
# A wait not retried for this long (the slot was held for another reason, or withdrawn)
# starts afresh. It outlasts the controller's 60 s back-off after a failed launch (a
# broker 502), and the wait is kept in the slot's state, so neither a launch error nor
# a controller restart begins another wait.
PR_DEFER_STALE_SECONDS = 900


def pr_fit_settings(config):
    """(minimum GiB, defer seconds) for fitting PR guests beside workers, each its default unless valid."""
    def setting(name, default, least=0):
        value = config.get(name, default)
        valid = not isinstance(value, bool) and isinstance(value, int) and (value == 0 or value >= least)
        return value if valid else default
    return (setting("ci_pr_min_memory_gib", PR_MIN_MEMORY_GIB, PR_MIN_MEMORY_FLOOR_GIB),
            setting("ci_pr_memory_defer_seconds", PR_MEMORY_DEFER_SECONDS))


def pr_fit_scope(config):
    """True for a shared slot's PR guest on a host with workers (see PR_MIN_MEMORY_GIB)."""
    return bool(pr_fit_settings(config)[0] and "pr" in (config.get("ci_kinds") or [])
                and not config.get("ci_staging_reserved") and config.get("ci_slot_runner_group_id") is None
                and config.get("workers_enabled") and config.get("max_workers"))


def untouched_guest_bytes(slot, deadline=None):
    """RAM the other slots' live VM guests may still take: see untouched_by_peer."""
    return sum(untouched_by_peer(slot, deadline).values())


# The longest the peer reads of one fit may take together (pr_fit_room reads every peer
# twice). The controller pass waits on them under the start lock, and its worker
# admission decision stands for at most host.ADMISSION_HOLD (180 s) after the last pass.
PR_PEER_SCAN_SECONDS = 20
# The most the systemctl queries made for starts in one controller pass may take together
# (peer_scan_pass starts a pass's budget, which lasts the whole pass), well under
# ADMISSION_HOLD however many slots defer. In a process with no controller passes a
# budget older than PR_PEER_SCAN_WINDOW_SECONDS restarts by itself.
PR_PEER_SCAN_PASS_SECONDS = 30
PR_PEER_SCAN_WINDOW_SECONDS = 180
_scan_budget = dict(anchor=None, spent=0.0, controller=False)
# Each unit's control group, looked up at most once per budget (unit_group): every later
# read in the pass, for any slot, is a cgroup file read.
_unit_groups = {}
# Each unit's last control group path seen, across passes (unit_group).
_known_groups = {}
# The outcome of a unit lookup that timed out; one whose systemctl failed is None.
TIMED_OUT = "timed out"
# A lookup not made because the budget is spent (budgeted callers only).
UNQUERIED = "unqueried"
# Fit queries stop this far into a controller pass, so they cannot push its worker
# admission decision past the hold however slow the rest of the pass is.
PR_PEER_SCAN_PASS_DEADLINE_SECONDS = 120


# Whether the shared start check (every guest's, before the fit) is measuring: start sets it.
_shared_check = dict(active=False)
# The shared start check's lookups in this controller pass, failures and timeouts included.
# On main the first eligible slot launches and the start pacing then holds the others
# before they measure anything; a PR fit deferral does not arm that pacing, so every later
# slot reuses these outcomes, applied as main applies them, rather than asking again.
# No slot is skipped, and the pass makes no more lookups than main's.
_shared_outcomes = {}


def peer_scan_pass(*, controller=True):
    """Start a budget for the starts' systemctl queries; `controller` for a controller pass.

    A controller pass keeps its one budget until the next pass starts another, however
    long it runs. In a process with no controller passes (an enable, a manual start), a
    budget older than PR_PEER_SCAN_WINDOW_SECONDS restarts by itself. Starting a budget
    forgets every cached unit lookup.
    """
    _scan_budget.update(anchor=time.monotonic(), spent=0.0, controller=controller)
    _unit_groups.clear()
    _shared_outcomes.clear()
    # Forget retired guests' paths: keep the slices' and the units slots still record.
    live = {CI_SLICE, REPAIR_SLICE}
    for index in slots_in_use():
        try:
            unit = read(slot_file({"ci_slot": index}, "vm.json"), {}).get("unit")
        except (FleetError, OSError, ValueError):
            unit = None
        if unit:
            live.add(unit)
    for unit in [unit for unit in _known_groups if unit not in live]:
        del _known_groups[unit]


def scan_budget_left():
    """Seconds of systemctl queries left in the current budget, starting one if due."""
    now = time.monotonic()
    if (not _scan_budget.get("controller") and (_scan_budget["anchor"] is None
                                                or now - _scan_budget["anchor"] > PR_PEER_SCAN_WINDOW_SECONDS)):
        peer_scan_pass(controller=False)
    left = PR_PEER_SCAN_PASS_SECONDS - _scan_budget["spent"]
    if _scan_budget.get("controller"):
        left = min(left, PR_PEER_SCAN_PASS_DEADLINE_SECONDS - (now - _scan_budget["anchor"]))
    return left


def unit_group(unit, *, timeout=30, budgeted=False):
    """A unit's control group path ("" for none), None if systemctl failed, or TIMED_OUT.

    A path, or "" (no control group), is cached for the rest of the budget, so a slow
    systemd costs one successful query per unit per controller pass rather than one per
    slot. A failure or timeout is not cached: the next caller asks again, as main does. A
    cached "" is trusted only while the unit's last known control group (systemd's path
    for a unit does not change) is still absent, so a slice that came up during the pass
    is seen; for a unit never seen with one, "" is asked again. Each query's time is charged to the budget. A `budgeted` caller gets
    UNQUERIED instead of a query once the budget is spent, and its query's timeout is cut
    to what is left; an unbudgeted one (main's start check) is always answered.
    """
    left = scan_budget_left()
    shared = _shared_check["active"] and not budgeted and _scan_budget.get("controller")
    if shared and unit in _shared_outcomes:
        return _shared_outcomes[unit]
    if unit in _unit_groups:
        cached = _unit_groups[unit]
        if cached:
            return cached
        known = _known_groups.get(unit)
        if known is not None:
            if (Path("/sys/fs/cgroup") / known.lstrip("/")).is_dir():
                _unit_groups[unit] = known  # It came up again where it was.
                return known
            return ""  # Still absent.
        # Never seen with a control group, so its absence cannot be checked: ask again.
    if budgeted:
        if left <= 0:
            return UNQUERIED
        timeout = min(timeout, left)
    now = time.monotonic()
    try:
        result = run(["systemctl", "--user", "show", unit, "-p", "ControlGroup", "--value"],
                     check=False, timeout=timeout)
        outcome = (result.stdout or "").strip() if result.returncode == 0 else None
    except FleetError:
        outcome = TIMED_OUT
    except OSError:
        if not budgeted:
            raise  # The shared start check's error stands, as on main.
        outcome = None  # systemctl could not be started (EAGAIN): a failed fit lookup.
    finally:
        _scan_budget["spent"] += max(0.0, time.monotonic() - now)
    if shared:
        _shared_outcomes[unit] = outcome
    if outcome not in (None, TIMED_OUT):
        _unit_groups[unit] = outcome
        if outcome:
            _known_groups[unit] = outcome
    return outcome


CI_SLICE = "tauceti-fleet-ci.slice"
# The ceiling's lookup of the CI slice, when it is the pass's first.
PR_CI_SLICE_LOOKUP_SECONDS = 5


def untouched_by_peer(slot, deadline=None):
    """{slot: RAM its live VM guest may still take}: each shape less what its QEMU holds.

    What a guest holds is its QEMU's anonymous memory (guest_held_bytes), less up to
    PR_QEMU_OVERHEAD_GIB taken as QEMU's own. A small control guest still booting is
    left out, because control_boot_reservation counts it; once online or busy it counts
    here. A guest whose unit cannot be queried, or whose usage cannot be read, counts its
    whole shape: only a unit with no control group has stopped. Past `deadline` (a
    time.monotonic value) no more units are queried and the rest count whole shapes.
    """
    from . import native_runner

    untouched = {}
    for index in slots_in_use():
        if index == slot:
            continue
        value = read(slot_file({"ci_slot": index}, "vm.json"), {})
        if not value.get("unit") or native_runner.is_native(value) or not value.get("memory_gib"):
            continue
        if value.get("ci_kinds") in SMALL_CONTROL_KINDS and not (value.get("online_observed_at") or value.get("busy")):
            continue
        remaining = 5 if deadline is None else min(5, deadline - time.monotonic())
        relative = unit_group(value["unit"], timeout=remaining, budgeted=True) if remaining > 0 else UNQUERIED
        if relative == "":
            continue  # Not running: it holds nothing and will touch nothing.
        # Unknown usage counts the guest's whole shape.
        known = relative not in (None, TIMED_OUT, UNQUERIED)
        held = guest_held_bytes(Path("/sys/fs/cgroup") / relative.lstrip("/")) if known else 0
        held = max(0, held - PR_QEMU_OVERHEAD_GIB * 1024**3)
        untouched[index] = max(0, value["memory_gib"] * 1024**3 - held)
    return untouched


def guest_held_bytes(group, unreadable=0):
    """A guest cgroup's anonymous memory, where QEMU keeps guest RAM, or `unreadable`.

    Host file cache, clean or dirty (qcow2 writes awaiting writeback), is not guest RAM.
    """
    try:
        stats = {k: int(v) for k, v in (line.split() for line in (group / "memory.stat").read_text().splitlines())}
        return max(0, stats["anon"])
    except (OSError, ValueError, KeyError):
        return unreadable


def ci_ceiling():
    """(total, headroom) under the CI slice's own and ancestor hard memory limits.

    None when no ancestor has a hard limit. Raises OSError or ValueError when a limit
    cannot be read, including when the slice has no control group (inactive or being
    recreated: its limits apply again when it returns). Unlike start_memory_available this leaves
    host MemAvailable out: that is the workers' figure, and folding it in here would let
    host pressure alone hold back a guest the ceilings can take. Headroom counts clean
    file cache as reclaimable, as CI's compiler gate does.
    """
    # Within the budget: a successful lookup is cached for the pass (start_memory_available
    # and pr_fit_room make it before any peer is read), so only a lookup that failed is
    # asked again, while the budget lasts.
    relative = unit_group(CI_SLICE, timeout=PR_CI_SLICE_LOOKUP_SECONDS, budgeted=True)
    if relative in (None, TIMED_OUT, UNQUERIED):
        raise OSError("systemctl could not show the CI slice")
    root = Path("/sys/fs/cgroup")
    group = root / relative.lstrip("/")
    if not relative:
        raise OSError("the CI slice has no control group")
    if not group.is_dir():
        # The slice exists but its cgroup is gone (being recreated): its limits still
        # apply when it returns, so this is an unreadable ceiling, not an absent one.
        raise OSError(f"CI slice cgroup {relative} is missing")
    total = headroom = None
    while group.is_relative_to(root) and group != root:
        value = (group / "memory.max").read_text().strip() if (group / "memory.max").exists() else "max"
        if value != "max":
            limit = int(value)
            stats = {k: int(v) for k, v in (line.split() for line in (group / "memory.stat").read_text().splitlines())}
            used = int((group / "memory.current").read_text()) - clean_file_bytes(dict(stats, file_dirty=stats.get(
                "file_dirty", 0), file_writeback=stats.get("file_writeback", 0)))
            total = limit if total is None else min(total, limit)
            headroom = max(0, limit - used) if headroom is None else min(headroom, max(0, limit - used))
        group = group.parent
    return None if total is None else (total, headroom)


def pr_fit_room(config, reserved, caps=None):
    """The room for a PR guest, in GiB of its RAM (see PR_MIN_MEMORY_GIB), as a dict.

    `workers`: what fits beside the workers if every live VM guest touched all of its RAM;
    None when host memory is unmeasurable. `ceiling`: what fits under CI's hard memory
    ceilings on the same assumption, and `ceiling_now`: what fits under them now, leaving
    the other guests' growth out (the overcommit CI's guests already share).
    `ceiling_cap`: what fits under them with nothing else running, the most a minimum can
    be. All four None without a hard ceiling or when one could not be read;
    `ceiling_unreadable` True in the second case, when neither the read before the peer
    scan nor the one after it succeeded. `reserved` is RAM promised to booting control
    guests, or a function giving it, then read before and after the samples and the larger
    taken. Each other guest is read before and after the free memory and its larger growth taken, so a guest
    growing or returning RAM between the reads never makes the room look bigger.
    """
    from .capabilities import GIB, resources
    from .host import WORKER_FOOTPRINT, worker_headroom

    slot = config.get("ci_slot", 0)
    deadline = time.monotonic() + PR_PEER_SCAN_SECONDS
    # `reserved` may be a function, read on both sides of the samples like the peers.
    reserve = reserved if callable(reserved) else (lambda: reserved)
    # The CI slice first, while the budget is whole, so a spent budget cannot hide a ceiling.
    unit_group(CI_SLICE, timeout=PR_CI_SLICE_LOOKUP_SECONDS, budgeted=True)
    reserved_before = reserve()
    before = untouched_by_peer(slot, deadline)
    caps = caps or resources()

    def ceiling():
        try:
            return ci_ceiling(), False
        except (OSError, ValueError, KeyError):
            return None, True

    measured, unreadable = ceiling()
    after = untouched_by_peer(slot, deadline)
    # Again after the scan, which can take seconds while peers keep touching RAM: the smaller.
    again, unreadable_again = ceiling()
    # Whichever reading succeeded; the smaller where both did.
    readable = [value for value, bad in ((measured, unreadable), (again, unreadable_again)) if not bad]
    unreadable = not readable
    limits = [value for value in readable if value is not None]
    measured = (min(total for total, _ in limits), min(headroom for _, headroom in limits)) if limits else None
    untouched = sum(max(before.get(index, 0), after.get(index, 0)) for index in {*before, *after})
    reserved = max(reserved_before, reserve())
    room = dict(caps=caps, workers=None, ceiling=None, ceiling_now=None, ceiling_cap=None,
                ceiling_unreadable=unreadable)
    if caps.get("memory_total"):
        room["workers"] = int((caps["memory_available"] - reserved - untouched - worker_headroom(caps, ci_busy=True)
                               - WORKER_FOOTPRINT) // GIB) - PR_QEMU_OVERHEAD_GIB
    if measured is not None:
        # CI's compiler gate under the ceilings: two worst-case files of the ceilings' own total.
        total, headroom = measured
        # A ceiling of 0 is a measured ceiling with no room.
        margin = int(total * (1 - lean_pressure.memory_limit(total) / 100)) if total > 0 else 0
        now = headroom - margin
        room["ceiling_cap"] = int((total - margin) // GIB) - PR_QEMU_OVERHEAD_GIB
        # Room now leaves booting control guests' growth out too, like the other guests':
        # it is part of the overcommit, and start_memory_ok already holds their reservation.
        room["ceiling_now"] = int(now // GIB) - PR_QEMU_OVERHEAD_GIB
        room["ceiling"] = int((now - reserved - untouched) // GIB) - PR_QEMU_OVERHEAD_GIB
    return room


def pr_fit_minimum(config, full, room):
    """(the least a PR guest gets, whether CI's ceilings capped it below the setting).

    A ceiling too small to ever hold the configured minimum, even with nothing else
    running, caps it at what it could hold (at least PR_MIN_MEMORY_FLOOR_GIB), so the slot
    stays usable without booting a guest past the ceiling.
    """
    minimum = min(pr_fit_settings(config)[0], full["memory_gib"])
    cap = room["ceiling_cap"]
    if cap is not None and cap < minimum:
        return max(PR_MIN_MEMORY_FLOOR_GIB, cap), True
    return minimum, False


def pr_fit_reservation(config):
    """Booting control guests' reservation for the fit, within the pass's scan budget.

    Never raises: once the budget is spent, or if the reading fails, it is the start
    check's figure (start's `_ci_start_boot_reservation`, main's arithmetic), so a slow or
    failing systemd neither stalls the pass nor backs the slot off from inside the fit.
    """
    try:
        value = control_boot_reservation(budgeted=True)
    except (FleetError, OSError, ValueError, KeyError):
        value = None
    return (config.get("_ci_start_boot_reservation") or 0) if value is None else value


def pr_fit_shape(full, memory):
    """`full` cut to `memory` GiB, its vCPUs in the same proportion."""
    return dict(vcpus=max(1, min(full["vcpus"], full["vcpus"] * memory // full["memory_gib"])), memory_gib=memory)


def pr_fit_wait_clear(config):
    slot_file(config, "pr-fit-wait.json").unlink(missing_ok=True)


def pr_guest_fit(config, reserved=None, *, caps=None):
    """The configuration to start a VM guest with, or None to defer the start.

    A shared slot's PR guest on a host with workers gets `_ci_fit` (its full shape and
    the room measured), and a smaller `_ci_shape` when its full shape does not fit (see
    PR_MIN_MEMORY_GIB). `reserved` is RAM already promised to booting control guests,
    by default control_boot_reservation's figure for the fit.
    """
    config = {k: v for k, v in config.items() if k not in ("_ci_shape", "_ci_fit")}
    if not pr_fit_scope(config):
        pr_fit_wait_clear(config)
        return config
    from .capacity import guest_shape

    if reserved is None:
        reserved = lambda: pr_fit_reservation(config)  # noqa: E731
    room = pr_fit_room(config, reserved, caps)
    # Either measurement alone still bounds the guest: a failed host probe leaves the ceiling.
    terms = [value for value in (room["workers"], room["ceiling"]) if value is not None]
    full = guest_shape(config, room["caps"])
    minimum, capped = pr_fit_minimum(config, full, room)
    if room["ceiling_unreadable"]:
        # Unknown room under the ceilings neither blocks CI nor counts as unlimited: at most
        # the minimum, still under start_memory_ok's 20 GiB check (main boots the full shape).
        terms.append(minimum)
    if not terms:
        pr_fit_wait_clear(config)
        return config  # Unmeasurable memory does not change CI.
    defer = pr_fit_settings(config)[1]
    fits = min(terms)
    fit = pr_fit_record(full, room, minimum, capped)
    memory = fits
    path = slot_file(config, "pr-fit-wait.json")
    try:
        wait = read(path, {})
    except FleetError:
        wait = {}  # An unreadable wait is no wait: it never stops the start, and is rewritten.
    now = time.time()
    since, seen = wait.get("since"), wait.get("seen")
    fresh = not (type(since) in (int, float) and type(seen) in (int, float)
                 and since <= now and now - seen <= PR_DEFER_STALE_SECONDS)
    if fits >= minimum:
        if wait and fresh:
            pr_fit_wait_clear(config)  # Gone stale: a later shortfall waits afresh.
        elif wait:
            # Still retrying (a launch may be failing): keep the wait from going stale.
            atomic(path, dict(wait, seen=now))
    else:
        if fresh:
            since = now
        due = now - since >= defer
        # The minimum needs room under CI's ceilings now; the other guests' growth is the
        # overcommit CI already shares, which a warm idle nightly guest would otherwise
        # make permanent (tauchonki: 112 GiB ceiling, 64 GiB nightly shape).
        ceiling = due and room["ceiling_now"] is not None and room["ceiling_now"] < minimum
        atomic(path, dict(since=since, seen=now, ceiling=ceiling))
        if not due:
            if fresh:
                print(f"PR guest start deferred: {max(0, fits)} GiB fits beside the workers' reserve and under "
                      f"CI's memory ceiling, {minimum} GiB is the least a PR guest gets; starting at that after "
                      f"{defer}s", flush=True)
            return None
        if ceiling:
            if not wait.get("ceiling"):
                print(f"PR guest start deferred: {max(0, room['ceiling_now'])} GiB fits under CI's memory ceiling, "
                      f"{minimum} GiB is the least a PR guest gets", flush=True)
            return None
        memory = minimum
    # The approved shape is pinned even when it is the full one: QEMU's arguments would
    # otherwise recompute it from a later host probe. The wait is kept until a guest
    # launches, so a failed launch does not restart it.
    return dict(config, _ci_shape=pr_fit_shape(full, min(memory, full["memory_gib"])), _ci_fit=fit)


class LaunchWithheld(FleetError):
    """pr_guest_refit's veto: _start retires the registration and defers, as the fit would."""


def pr_guest_refit(config):
    """Shrink, never grow, a fitted PR guest to fresh measurements just before QEMU starts.

    JIT registration and disk creation run between pr_guest_fit and the launch, while
    running guests and worker rounds keep allocating. The registration is made by then,
    so beside the workers this never defers: a guest that now fits less than the minimum
    starts at it, as does one whose ceilings cannot be read now. One CI's ceilings cannot
    hold now raises LaunchWithheld, and _start defers as the first fit would.
    """
    fit = config.get("_ci_fit")
    if not fit:
        return config
    from .capacity import guest_shape

    try:
        room = pr_fit_room(config, lambda: pr_fit_reservation(config))
    except (FleetError, OSError, ValueError, KeyError) as exc:
        # Never abort a registered launch on a failed measurement: it keeps the approved shape.
        print(f"PR guest launch-time check skipped: {exc}", flush=True)
        return config
    full = dict(vcpus=fit["full_vcpus"], memory_gib=fit["full_memory_gib"])
    minimum, capped = pr_fit_minimum(config, full, room)
    # Either measurement alone still bounds the guest: a failed host probe does not skip the
    # ceiling, and an unreadable ceiling caps the guest at the minimum, as in pr_guest_fit.
    terms = [value for value in (room["workers"], room["ceiling"]) if value is not None]
    if room["ceiling_unreadable"]:
        terms.append(minimum)
    if not terms:
        return config
    fits = min(terms)
    current = guest_shape(config, room["caps"])["memory_gib"] if config.get("_ci_shape") else full["memory_gib"]
    memory = min(current, max(minimum, fits))
    if room["ceiling_now"] is not None and room["ceiling_now"] < memory:
        # Where pr_guest_fit would defer: _start's failure path retires the registration
        # and returns a deferral, and the slot's wait is kept for the retry.
        raise LaunchWithheld(f"PR guest launch withheld: {max(0, room['ceiling_now'])} GiB fits under CI's memory "
                         f"ceiling, the guest needs {memory} GiB")
    if memory >= current:
        return config
    print(f"PR guest refitted to {memory} GiB: {max(0, fits)} GiB fits now", flush=True)
    return dict(config, _ci_shape=pr_fit_shape(full, memory), _ci_fit=pr_fit_record(full, room, minimum, capped))


def pr_fit_record(full, room, minimum, capped):
    """The fit's figures, kept with the guest and its ci_pr_guest_fitted event."""
    return dict(full_vcpus=full["vcpus"], full_memory_gib=full["memory_gib"], spare_gib=room["workers"],
                ceiling_spare_gib=room["ceiling"], ceiling_now_gib=room["ceiling_now"], minimum_gib=minimum,
                minimum_capped_by_ceiling=capped)


def pr_guest_launched(config, value):
    """End a PR slot's wait once its guest has launched, and record a smaller guest."""
    fit = value.get("pr_fit") or config["_ci_fit"]  # The launch-time figures, if refitted.
    pr_fit_wait_clear(config)
    if not value.get("memory_gib") or value["memory_gib"] >= fit["full_memory_gib"]:
        return
    slot = config.get("ci_slot", 0)
    event("ci_pr_guest_fitted", slot=slot, vcpus=value["vcpus"], memory_gib=value["memory_gib"], **fit)
    print(f"PR guest sized {value['vcpus']} vCPUs, {value['memory_gib']} GiB (full shape {fit['full_vcpus']} vCPUs, "
          f"{fit['full_memory_gib']} GiB) to keep the workers' memory reserve", flush=True)


def slot_file(config, name):
    slot = config.get("ci_slot", 0)
    return (state_dir() if slot == 0 else state_dir() / "ci-slots" / str(slot)) / name


# Reserved staging slots used to keep one disk (`warm.qcow2`) across their guests so a batch's
# next attempt could reuse its build tree. TauCetiTools no longer uses it (the reuse never
# activated: TauCetiTools #354), so each slot deletes its leftover disk when it next starts a guest.
WARM_DISK = "warm.qcow2"


def remove_warm_disk(config):
    """Delete the slot's leftover staging disk, unless something still holds it open.

    Called with the slot lock held and the slot's previous guest retired. A disk that
    `qemu-img check` cannot open (exit 1, for example one a QEMU that has not exited still
    locks) is left for the next start. No failure here stops the slot.
    """
    path = slot_file(config, WARM_DISK)
    try:
        if path.exists():
            result = run([executable("qemu-img"), "check", "-q", path], timeout=60, check=False)
            if result.returncode == 1:
                print("Leftover staging disk is still open; keeping it until the next start", flush=True)
                return
            path.unlink()
    except (OSError, FleetError) as error:
        print(f"Leftover staging disk not removed: {error}", flush=True)


def slots_in_use():
    """Include old slot zero and every draining slot, regardless of configured limit."""
    return sorted({0} | {int(p.parent.name) for name in ("vm.json", "ci-registration.json")
                         for p in (state_dir() / "ci-slots").glob("*/" + name) if p.parent.name.isdecimal()})


def outstanding():
    return any(slot_file({"ci_slot": slot}, name).exists() for slot in slots_in_use()
               for name in ("vm.json", "ci-registration.json"))


def cancel_registration(config):
    """Retire an unlaunched registration without minting another runner."""
    with locked(slot_file(config, "vm.lock")):
        return _cancel_registration(config)


def _cancel_registration(config):
    path = slot_file(config, "ci-registration.json")
    intent = read(path)
    if not intent or slot_file(config, "vm.json").exists():
        return
    if not config.get("ci_broker_url"):
        raise FleetError("Retain the broker enrollment until its pending CI registration is reconciled")
    from .broker import request

    name = "fleet-" + config["machine_id"][:12] + "-" + intent["instance"]
    request(config, f"/v1/slots/{config.get('ci_slot', 0)}/cancel-registration", method="POST", data=dict(name=name))
    path.unlink(missing_ok=True)


def _start(config):
    from . import native_runner
    from .capacity import INFRA_CPU_WEIGHT, disk_root, disk_startup_gib, guest_disk_gib, guest_shape

    root = data_dir() / "images"
    if not (root / "prepared.json").exists():
        raise FleetError("Prepared CI image missing; run prepare before enabling CI")
    # Host-local lock is the capacity authority, including across daemon restarts.
    prior = read(slot_file(config, "vm.json"), {})
    if prior.get("unit"):
        result = run(["systemctl", "--user", "is-active", prior["unit"]], check=False)
        if result.returncode == 0:
            return prior
        if _retire(config, prior) is False:
            return {}
    if config.get("ci_kinds") == ["infra"] and config.get("_ci_backend") != native_runner.RUNTIME:
        raise FleetError("Infra slots run only on the native backend")
    # Before the space check, so a leftover staging disk is reclaimed first.
    remove_warm_disk(config)
    startup_disk = native_runner.DISK_START_GIB if config.get("_ci_backend") == native_runner.RUNTIME else disk_startup_gib(config)
    # One reading for both this minimum and a priority-only guest's larger budget below.
    free = shutil.disk_usage(disk_root()).free
    if free < startup_disk * 1024**3:
        raise FleetError("Insufficient free space on the guest overlay filesystem for another guest")
    registration = slot_file(config, "ci-registration.json")
    intent = read(registration, {}) if config.get("ci_broker_url") else {}
    if intent and (intent.get("ci_kinds") is not None or config.get("ci_staging_slots", 0)):
        if intent.get("ci_kinds") != config["ci_kinds"]:
            # The broker cannot replay a JIT registration with different classes.
            # It retains ambiguous/busy registrations; never forget ownership or
            # mint another instance until cancellation is positively confirmed.
            _cancel_registration(config)
            intent = {}
    instance = intent.get("instance") or config.get("ci_recover_instance") or secrets.token_hex(8)
    if not re.fullmatch(r"[a-f0-9]{16}", instance):
        raise FleetError("Invalid CI instance identity")
    # A runner only priority PR builds can take (ci_pool.PRIORITY_CLASS). A pending
    # registration keeps the choice it was requested with, so the broker can replay it.
    priority_only = (bool(intent.get("priority_only")) if intent else bool(config.get("ci_priority_only"))) and (
        "pr" in config["ci_kinds"] and config.get("ci_slot_runner_group_id") is None)
    # A priority-only native guest gets the larger disk budget when the host has room for it
    # now. A new registration without the room is an ordinary one; a pending priority-only
    # registration keeps its class for the broker's replay, with the ordinary budget.
    large_disk = False
    if priority_only and config.get("_ci_backend") == native_runner.RUNTIME:
        large_disk = free >= native_runner.PRIORITY_START_GIB * 1024**3
        if not large_disk:
            event("ci_priority_disk_unavailable", slot=config.get("ci_slot", 0), replayed=bool(intent),
                  required_gib=native_runner.PRIORITY_START_GIB)
            priority_only = bool(intent)
    config = dict(config, ci_priority_only=priority_only)
    if config.get("ci_broker_url"):
        # Keep the request identity across lost replies and controller restarts.
        # The broker can replay the existing JIT config without registering twice.
        atomic(registration, dict(instance=instance, ci_kinds=config["ci_kinds"], **({"priority_only": True} if priority_only else {})))
    name = "fleet-" + config["machine_id"][:12] + "-" + instance
    runner_id, jit = github.jit_config(config, name)
    directory = state_dir() / "vms" / instance
    disk = directory / "disk.qcow2"
    unit = "tauceti-fleet-vm-" + instance
    launched = False
    try:
        directory.mkdir(parents=True, mode=0o700)
        native = config.get("_ci_backend") == native_runner.RUNTIME
        runtime_fields = {}
        if native:
            infra = config.get("ci_kinds") == ["infra"]
            shared_tree = None
            if not infra and ci_tree.offered(config):
                try:
                    shared_tree = ci_tree.lease(instance)
                except (FleetError, OSError) as exc:
                    # The shared tree is an optimisation: a job without one takes today's path.
                    event("ci_shared_tree_unavailable", reason=str(exc)[:200])
            runtime_fields = native_runner.stage(directory, jit, infra=infra, shared_tree=shared_tree,
                                                  large_disk=large_disk)
        else:
            run(
                [
                    executable("qemu-img"),
                    "create",
                    "-f",
                    "qcow2",
                    "-F",
                    "qcow2",
                    "-b",
                    root / "prepared.qcow2",
                    disk,
                    str(guest_disk_gib(config)) + "G",
                ]
            )
            # Actions runs .sh hooks with bash, regardless of their shebang.
            hook = "#!/bin/sh\nexec /usr/bin/python3 - <<'PY'\nimport json,os,time\nwith open('/dev/virtio-ports/org.tauceti.events','w') as f: print(json.dumps(dict(kind=KIND,run_id=os.environ.get('GITHUB_RUN_ID'),at=time.time())),file=f)\nPY\n"
            commands = [
                # Disposable, image-pinned guests must not run apt's periodic
                # upgrades concurrently with the workflow's checksum-pinned dpkg.
                # Stop timers, not a running package transaction; let it finish.
                "systemctl mask --now apt-daily.timer apt-daily-upgrade.timer",
                "systemctl mask apt-daily.service apt-daily-upgrade.service",
                "while systemctl is-active --quiet apt-daily.service || systemctl is-active --quiet apt-daily-upgrade.service; do sleep 1; done",
                "printf %s "
                + shlex.quote(jit)
                + " > /opt/actions-runner/.jit; chmod 600 /opt/actions-runner/.jit; chown runner:runner /opt/actions-runner/.jit",
                "printf %s "
                + shlex.quote(hook.replace("KIND", "'ci_started'"))
                + " > /opt/hook-start.sh; chmod 755 /opt/hook-start.sh",
                "printf %s "
                + shlex.quote(hook.replace("KIND", "'ci_completed'"))
                + " > /opt/hook-complete.sh; chmod 755 /opt/hook-complete.sh",
                "chmod 666 /dev/virtio-ports/org.tauceti.events; printf '%s\\n' ACTIONS_RUNNER_HOOK_JOB_STARTED=/opt/hook-start.sh ACTIONS_RUNNER_HOOK_JOB_COMPLETED=/opt/hook-complete.sh > /opt/actions-runner/.env; chown runner:runner /opt/actions-runner/.env",
                *lean_runtime.ci_commands(),
                "cd /opt/actions-runner; set +e; su -s /bin/bash runner -c './run.sh --jitconfig \"$(cat .jit)\"'; poweroff",
            ]
            seed = cloud_seed(directory, commands, name=name)
            config = pr_guest_refit(config)
        value = dict(
            slot=config.get("ci_slot", 0),
            ci_kinds=config.get("ci_kinds", ["staging"]),
            **({"ci_priority_only": True} if priority_only else {}),
            repository="TauCetiProject/TauCetiRoadmap" if config.get("ci_kinds") in (["roadmap"], ["control"]) else "TauCetiProject/TauCeti",
            instance=instance,
            unit=unit + ".service",
            runner_id=runner_id,
            runner_name=name,
            directory=str(directory),
            started_at=time.time(),
            busy=False,
            phase="starting",
            pressure_protocol=2,
            lean_statistics_protocol=1,
            **(runtime_fields if native else dict(guest_shape(config), disk_gib=guest_disk_gib(config))),
            **({"pr_fit": config["_ci_fit"]} if config.get("_ci_fit") else {}),
        )
        # Record the prospective unit before launch: a controller/process crash
        # can then recover either the existing guest or the unused registration.
        atomic(slot_file(config, "vm.json"), value)
        # A transient user service survives controller restart; its slice bounds
        # all QEMU threads. No guest-writable path is shared with host secrets.
        launched = True
        run(
            [
                "systemd-run",
                "--user",
                "--quiet",
                "--unit=" + unit,
                "--slice=tauceti-fleet-ci.slice",
                "-p",
                "CPUWeight=" + ("10000" if config.get("ci_kinds") in (["staging"], ["queue-control"], ["pr-status"])
                                else str(INFRA_CPU_WEIGHT) if config.get("ci_kinds") == ["infra"] else "100"),
                *oom_properties(config, native=native),
                "-p",
                "MemorySwapMax=0",
                "-p",
                "KillMode=control-group",
                "-p",
                "RemainAfterExit=yes",
                *(native_runner.properties() if native else []),
                *(native_runner.argv(directory) if native else qemu_args(config, directory, disk, seed)),
            ],
            timeout=30,
        )
        value["phase"] = "ready"
        atomic(slot_file(config, "vm.json"), value)
        event("ci_vm_started", runner_id=runner_id)
        registration.unlink(missing_ok=True)
        return value
    except Exception as exc:
        withheld = isinstance(exc, LaunchWithheld)
        if launched:
            # A unit never launched (a withheld launch, a failed disk) has nothing to stop,
            # and a stop that timed out would skip retiring the registration below.
            run(["systemctl", "--user", "stop", unit + ".service"], check=False)
        try:
            github.retire_runner(config, runner_id)
            registration.unlink(missing_ok=True)
        except FleetError:
            pass
        if config.get("_ci_backend") == native_runner.RUNTIME and (directory / "rootfs").exists():
            native_runner.cleanup(dict(directory=str(directory), unit=unit + ".service"))
        shutil.rmtree(directory, ignore_errors=True)
        if (config.get("_ci_backend") == native_runner.RUNTIME
                and run(["systemctl", "--user", "is-active", unit + ".service"], check=False).returncode in (3, 4)):
            ci_tree.release(instance)
        if read(slot_file(config, "vm.json"), {}).get("instance") == instance:
            slot_file(config, "vm.json").unlink(missing_ok=True)
        if withheld:
            print(str(exc), flush=True)
            return {}  # Deferred: the slot retries at its ordinary interval, not the back-off.
        raise


def retire(config, value):
    config = dict(config, ci_slot=value.get("slot", 0))
    with locked(slot_file(config, "vm.lock")):
        return _retire(config, value)


def retire_idle(config, value):
    """GitHub must accept deregistration before an idle guest is stopped."""
    config = dict(config, ci_slot=value.get("slot", 0))
    with locked(slot_file(config, "vm.lock")):
        current = read(slot_file(config, "vm.json"), {})
        if current.get("instance") != value.get("instance") or current.get("busy"):
            return False
        from .ci_pool import remember

        remember(value)
        # GitHub rejects deletion if a job started after our last observation.
        github.retire_runner(config, value["runner_id"])
        return _retire(config, value, registration_removed=True) is not False


def _retire(config, value, *, registration_removed=False):
    from . import native_runner
    cleaning = native_runner.is_native(value) and value.get("phase") == "cleanup"
    if not cleaning:
        run(["systemctl", "--user", "stop", value["unit"]], check=False)
        run(["systemctl", "--user", "reset-failed", value["unit"]], check=False)
        try:
            if not registration_removed:
                github.retire_runner(config, value["runner_id"])
        except FleetError:
            if config.get("ci_broker_url"):
                # Preserve local ownership for an idempotent retirement retry. The
                # broker handles GitHub's already-deregistered (404) case itself.
                raise
        registration = slot_file(config, "ci-registration.json")
        if read(registration, {}).get("instance") == value.get("instance"):
            registration.unlink(missing_ok=True)
    directory = Path(value["directory"])
    if directory.parent == state_dir() / "vms":
        if native_runner.is_native(value):
            value["phase"] = "cleanup"
            atomic(slot_file(config, "vm.json"), value)
            if not native_runner.cleanup(value, asynchronous=True):
                return False
        shutil.rmtree(directory, ignore_errors=True)
    if read(slot_file(config, "vm.json"), {}).get("instance") == value.get("instance"):
        slot_file(config, "vm.json").unlink(missing_ok=True)
    retired_at = time.time()
    atomic(slot_file(config, "ci-last-retired.json"), dict(at=retired_at, runner_id=value["runner_id"]))
    event("ci_vm_retired", at=retired_at, runner_id=value["runner_id"])
    return True


def smoke(config=None):
    """Two small guests prove execution/sandboxing and fresh-disk replacement.

    No GitHub runner registration, publication credentials, or model calls.
    """
    config = config or host_config()
    manifest = read(data_dir() / "images/prepared.json")
    if not manifest:
        raise FleetError("Run prepare before the guest smoke test")
    base = data_dir() / "images/prepared.qcow2"
    if digest(base) != manifest["sha256"]:
        raise FleetError("Prepared base image failed its integrity check")
    root = state_dir() / "smoke"
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    canary = "fleet-smoke-canary"
    for number in (1, 2):
        directory = root / str(number)
        directory.mkdir(exist_ok=True, mode=0o700)
        disk = directory / "disk.qcow2"
        disk.unlink(missing_ok=True)
        run([executable("qemu-img"), "create", "-f", "qcow2", "-F", "qcow2", "-b", base, disk, "20G"])
        commands = ["test ! -e /" + canary]
        if number == 1:
            probe = """import os,pathlib,socket
assert pathlib.Path('/proc/self/ns/net').stat().st_ino != int(os.environ['PARENT_NET'])
try:
    pathlib.Path('/etc/fleet-write-probe').write_text('no')
except OSError:
    pass
else:
    raise SystemExit('sandbox allowed a write to /etc')
try:
    socket.create_connection(('1.1.1.1',443),timeout=1)
except OSError:
    pass
else:
    raise SystemExit('sandbox allowed network access')
print('FLEET_SANDBOX_OK')
"""
            commands += [
                "su -s /bin/bash runner -c 'set -e; gh --version; git --version; jq --version; sudo -n dpkg --version >/dev/null; sudo -n apparmor_parser --version'",
                "export DEBIAN_FRONTEND=noninteractive; apt-get update; apt-get install -y bubblewrap",
                "if [ \"$(sysctl -n kernel.apparmor_restrict_unprivileged_userns 2>/dev/null || echo 0)\" = 1 ]; then printf '%s\\n' 'abi <abi/4.0>,' 'include <tunables/global>' 'profile bwrap /usr/bin/bwrap flags=(unconfined) {' '  userns,' '  include if exists <local/bwrap>' '}' > /etc/apparmor.d/bwrap; apparmor_parser -r /etc/apparmor.d/bwrap; fi",
                "PARENT_NET=$(stat -Lc %i /proc/self/ns/net); export PARENT_NET; runuser -u runner -- env -i PARENT_NET=$PARENT_NET /usr/bin/bwrap --unshare-all --unshare-user --tmpfs / --ro-bind /usr /usr --ro-bind /etc /etc --symlink usr/bin /bin --symlink usr/lib /lib --symlink usr/lib64 /lib64 --proc /proc --dev /dev /usr/bin/python3 -c "
                + shlex.quote(probe),
                "cd /opt/actions-runner; su -s /bin/bash runner -c './bin/Runner.Listener --version'",
                "touch /" + canary,
            ]
        commands += [f"echo FLEET_SMOKE_{number}_OK; sync; poweroff"]
        seed = cloud_seed(directory, commands, name="fleet-smoke-" + secrets.token_hex(6))
        unit = "tauceti-fleet-smoke-" + secrets.token_hex(4)
        require_helper_memory()
        try:
            result = run(
                scope_args(unit, qemu_args(config, directory, disk, seed, small=True), small=True),
                timeout=600,
                check=False,
            )
        finally:
            run(["systemctl", "--user", "stop", unit + ".scope"], check=False)
        console = (directory / "console.log").read_text(errors="replace")
        if (
            result.returncode
            or f"FLEET_SMOKE_{number}_OK" not in console
            or number == 1
            and "FLEET_SANDBOX_OK" not in console
        ):
            raise FleetError(f"Guest smoke test {number} failed; inspect {directory / 'console.log'}")
        disk.unlink()
        (directory / "seed.iso").unlink()
    if digest(base) != manifest["sha256"]:
        raise FleetError("Guest testing modified the trusted base image")
    result = dict(
        version=1,
        observed_at=time.time(),
        image_sha256=manifest["sha256"],
        guest_execution=True,
        sandbox_enforced=True,
        clean_replacement=True,
        build_tools=True,
        production_registered=False,
    )
    atomic(state_dir() / "smoke.json", result)
    return result
