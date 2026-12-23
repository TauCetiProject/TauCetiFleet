"""A trusted, read-only shared build tree per host for native CI guests (TauCetiWorker decision 211).

Phase 1: the pool, its builder and the read-only bind into guests. No job uses it yet.

Layout under ``data_dir()/ci-tree/v1``:

* ``entries/<id>/``: one immutable entry. ``lake/`` is a complete ``.lake`` as CI's trusted steps
  leave it for one published ``main`` commit, ``ready.json`` its key and summary, and
  ``inventory.jsonl.gz`` the stat record of every file, taken after the final permission state.
  Optionally ``toolchain/<name>/``: the official Lean toolchain the builder restored and verified
  ``lake/`` with, which guests whose pin is that exact release bind instead of installing it
  (``ready.json``'s ``toolchain`` record, with ``toolchain-inventory.jsonl.gz``).
* ``staging/<id>/``: a builder instance, and an entry being assembled before its atomic rename.
* ``trash/<id>/``: entries collection has retired, awaiting removal.
* ``leases/<id>/<instance>``: one file per guest using the entry.

Nothing in an entry comes from a job: the builder is a Fleet-owned native instance that runs only
trusted code (TauCeti ``main``'s Lake configuration, Mathlib's cache tool and Tools ``main``'s
scripts) and restores CI's published outputs with ``lake build --no-build``. The guest verifier
(``ci_tree_guest.py``) checks every output against its content hash and the published map; the
host then checks structure (types, owners, modes, links) and records the inventory. A guest's
lease is taken under the collection lock before its unit starts and released only after the unit
and all its processes have gone. Guests see one leased entry, bound read-only at
``/opt/tauceti-shared-tree``. When its job starts, the guest asks for the newest entry: if a newer
one was published since, it is leased the same way and bound over the first (``refresh``).
"""

import gzip
import hashlib
import json
import os
import re
import secrets
import stat
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import ci_tree_guest, lean_pressure
from .ci_tree_guest import map_url
from .process import run
from .store import FleetError, atomic, data_dir, locked, read, state_dir

SETTING = "ci_shared_tree"
# Which PR slots are offered an entry: all, or only even- or odd-numbered ones, so the other half
# runs today's path on the same PRs and drives at the same time (decision 216).
SLOTS_SETTING = "ci_shared_tree_slots"
SLOT_CHOICES = ("all", "even", "odd")
GUEST_PATH = "/opt/tauceti-shared-tree"
WORKSPACE = "/opt/actions-runner/_work/TauCeti/TauCeti"
ENTRY = re.compile(r"[0-9]{8}T[0-9]{6}Z-[0-9a-f]{12}-[0-9a-f]{8}")
INSTANCE = re.compile(r"[a-f0-9]{16}")
# Collection keeps every leased entry plus the newest KEEP.
KEEP = 2
# Never build while this many entries exist (leased ones included): a disk bound.
MAX_ENTRIES = 4
# A build's peak is its entry (38 GB measured, plus a 3.3 GB toolchain copy) plus its rootfs,
# toolchain and Mathlib download scratch: 60 GiB bounds it. After that, two guest starts must still pass their own 48 GiB
# start checks, with the 8 GiB host margin on top.
BUILD_PEAK_GIB = 60
BUILD_FREE_GIB = BUILD_PEAK_GIB + 2 * 48 + 8
# Without an answer from the probe below, the builder checks main this often.
CHECK_SECONDS = 30 * 60
# The probe: a few small requests asking whether main's tip has a published map the newest
# entry lacks, so a build starts within minutes of a landing instead of up to CHECK_SECONDS.
# It runs in a child process killed after PROBE_DEADLINE_SECONDS, which bounds how long it
# can hold up the controller loop.
PROBE_SECONDS = 5 * 60
PROBE_TIMEOUT_SECONDS = 10
PROBE_DEADLINE_SECONDS = 30
# While the probe answers, a full check runs only this often, to catch a key change (Tools'
# watchdog) on an unchanged commit. A Fleet update that changes the host's own key inputs (the
# wrapper, the key computation: KEY_INPUTS) is caught at the next tick instead.
KEY_CHECK_SECONDS = 2 * 3600
MAIN_REPOSITORY = "https://github.com/TauCetiProject/TauCeti.git"
MAIN_TOOLCHAIN = "https://raw.githubusercontent.com/TauCetiProject/TauCeti/{commit}/lean-toolchain"
# Published main maps come about every 1.2 hours (phase 0): do not rebuild an entry younger.
MIN_AGE_SECONDS = 45 * 60
FAILURE_BACKOFF_SECONDS = 2 * 3600
BUILD_TIMEOUT_SECONDS = 2 * 3600
# Bounds for a sane entry; a larger tree is a bug, not an entry.
MAX_ENTRY_BYTES = 120 * 1024**3
MAX_ENTRY_FILES = 4_000_000
RUNNER_UID = RUNNER_GID = 1000
# Run as `python -m`, where __name__ would be __main__.
MODULE = "tauceti_fleet.ci_tree"
ISOLATION = ("TAUCETI_FLEET_STATE", "TAUCETI_FLEET_DATA", "TAUCETI_FLEET_CONFIG")
# Where the builder leaves its toolchain copy inside the tree; publication moves it out of lake/.
TOOLCHAIN_STAGE = ".tauceti-entry-toolchain"
# Fleet files that feed the entry key in every guest: the pressure wrapper and the key's code.
KEY_INPUTS = (lean_pressure, ci_tree_guest)
OFFICIAL_PIN = re.compile(r"leanprover/lean4:(v[0-9][A-Za-z0-9.\-]*)")

BUILD_SCRIPT = r"""#!/bin/bash
# Builds one shared-tree entry: the .lake pr-build.yml's trusted steps leave for a published
# main commit, at the same paths and with the same environment, restored and never compiled.
set -euxo pipefail
export PATH=/home/runner/.elan/bin:/usr/local/bin:/usr/bin:/bin HOME=/home/runner
export LAKE_OVERRIDE_LEAN=true LEAN=/usr/local/bin/tauceti-lean TAUCETI_LEAN_WRAPPER=/usr/local/bin/tauceti-lean BASH_ENV=/opt/tauceti-lean-env
export RUNNER_TEMP=/opt/actions-runner/_work/_temp GITHUB_WORKSPACE=/opt/actions-runner/_work/TauCeti/TauCeti
REPORT=/fleet-link/telemetry/ci-tree-report.json
TOOL=/usr/local/bin/tauceti_ci_tree.py
mkdir -p "$RUNNER_TEMP"
cd "$GITHUB_WORKSPACE"
ulimit -n 65536
phase() { printf '%s\t%s\n' "$1" "$(date +%s.%N)" >> /fleet-link/telemetry/ci-tree-phases.tsv; }
phase checkout
git -C pr init -q
git -C pr remote add origin https://github.com/TauCetiProject/TauCeti
git -C pr fetch -q --filter=blob:none origin main
commit=$(python3 "$TOOL" newest-published --repo pr --ref FETCH_HEAD --map-out "$RUNNER_TEMP/published-map.jsonl")
git -C pr checkout -q --detach "$commit"
# pr-build.yml's gate: the project's .github, scripts and tauceti.toml at the trusted ref, with
# Tools main materialized over its scripts.
mkdir gate
git -C pr archive "$commit" .github scripts tauceti.toml | tar -xf - -C gate
git clone -q --depth 1 https://github.com/TauCetiProject/TauCetiTools .tauceti-tools
PYTHONPATH=$PWD/.tauceti-tools python3 -m tauceti_tools materialize "$RUNNER_TEMP/tauceti-shared-scripts" --conf gate/tauceti.toml --policy-dir gate/scripts
cp -a "$RUNNER_TEMP/tauceti-shared-scripts/." gate/scripts/
phase toolchain
curl --fail --retry 3 --retry-all-errors --connect-timeout 15 --max-time 60 -sSL \
  "https://github.com/leanprover/elan/releases/download/v4.2.3/elan-x86_64-unknown-linux-gnu.tar.gz?download=1" -o "$RUNNER_TEMP/elan.tar.gz"
echo "df0b2b3a439961ffcbb3985214365ffe40f49bc871df04dff268c7d8e21ca8b2  $RUNNER_TEMP/elan.tar.gz" | sha256sum -c -
tar -xzf "$RUNNER_TEMP/elan.tar.gz" -C "$RUNNER_TEMP" elan-init
"$RUNNER_TEMP/elan-init" -y --default-toolchain none
(cd pr && elan toolchain install "$(cat lean-toolchain)")
watchdog="$RUNNER_TEMP/lean-watchdog-toolchain"
bash gate/scripts/perf/prepare-watchdog-toolchain.sh "$watchdog" "$(cd pr && elan which lean)"
# Same commit and same key (toolchain, wrapper, watchdog, pins): the newest entry still serves.
key=$(python3 "$TOOL" key --project pr --watchdog "$watchdog" | python3 -c 'import json,sys; print(json.load(sys.stdin)["key_digest"])')
if [ "$commit" = "$(cat /fleet-link/input/previous-commit 2>/dev/null || true)" ] \
   && [ "$key" = "$(cat /fleet-link/input/previous-key 2>/dev/null || true)" ]; then
  printf '{"ok": false, "unchanged": true, "commit": "%s"}\n' "$commit" > "$REPORT"
  exit 0
fi
phase mathlib
if (( $(nproc) > 16 )); then export RAYON_NUM_THREADS=16; fi
if ! (cd pr && lake exe cache get); then (cd pr && lake exe cache get!); fi
unset RAYON_NUM_THREADS
mkdir -p pr/.lake/tmp
phase restore
export LAKE_CACHE_DIR=$PWD/pr/.lake/cache LAKE_ARTIFACT_CACHE=true LAKE_RESTORE_ARTIFACTS=true
: > "$RUNNER_TEMP/github-env"
GITHUB_ENV="$RUNNER_TEMP/github-env" LAKE_CACHE_MAX_REVS=1 LAKE_CACHE_BASE_REV="$commit" bash gate/scripts/lake-cache-get.sh pr
# An unclean restore appends the cache-disable lines; that is not an entry.
test ! -s "$RUNNER_TEMP/github-env"
phase build

# The sandboxed build's environment (sandbox-build.sh), restoring only: --no-build fails if any
# module would need compiling.
(cd pr && env -i PATH="$HOME/.elan/bin:/usr/bin:/bin" HOME="$HOME" CI=true LAKE_NO_CACHE=true \
  LAKE_ARTIFACT_CACHE=true LAKE_RESTORE_ARTIFACTS=true LAKE_CACHE_DIR="$LAKE_CACHE_DIR" \
  LAKE_OVERRIDE_LEAN=true LEAN="$watchdog/bin/lean" TMPDIR="$PWD/.lake/tmp" RAYON_NUM_THREADS=4 \
  bash -c 'ulimit -s unlimited 2>/dev/null || ulimit -s "$(ulimit -H -s)"; exec lake build --iofail --no-build')
phase verify
python3 "$TOOL" verify --project pr --commit "$commit" --map "$RUNNER_TEMP/published-map.jsonl" \
  --hasher gate/scripts/CacheHash.lean --watchdog "$watchdog" --report "$REPORT"
phase toolchain-copy
# The toolchain the entry was just restored and verified with, for guests with the same exact pin
# to bind read-only instead of installing it (about 3.3 GB and 19,000 files a job). Optional: on
# any failure the entry ships without it and guests install the toolchain as before.
stage=pr/.lake/.tauceti-entry-toolchain
if ! { real_root=$("$(cd pr && elan which lean)" --print-prefix) && test -d "$real_root" \
       && mkdir "$stage" && cp -a "$real_root" "$stage/" \
       && python3 "$TOOL" toolchain-record --toolchain "$stage/$(basename "$real_root")" \
            --pin "$(cat pr/lean-toolchain)" --record /fleet-link/telemetry/ci-tree-toolchain.json; }; then
  rm -rf "$stage" /fleet-link/telemetry/ci-tree-toolchain.json
fi
phase done
"""


def root():
    return data_dir() / "ci-tree" / "v1"


def enabled(config):
    return config.get(SETTING) == "on"


def slots(config):
    return config.get(SLOTS_SETTING, "all")


def validate(config):
    if config.get(SETTING, "off") not in ("on", "off"):
        raise FleetError(f"{SETTING} must be on or off")
    if slots(config) not in SLOT_CHOICES:
        raise FleetError(f"{SLOTS_SETTING} must be one of " + ", ".join(SLOT_CHOICES))


def offered(config):
    """Whether a guest starting in this slot config should lease an entry.

    Only PR-class slots: staging, infra and the protected special-purpose slots keep today's
    path (the Tools consumer takes the tree only for ordinary PR builds anyway). The slot split
    leaves the other half of the PR slots unbound, so they are a same-time control group.
    """
    if not enabled(config) or "pr" not in (config.get("ci_kinds") or []):
        return False
    choice = slots(config)
    if choice == "all":
        return True
    slot = config.get("ci_slot", 0)
    return isinstance(slot, int) and slot % 2 == (0 if choice == "even" else 1)


def entries():
    """Published entries, newest first, as (id, ready record)."""
    found = []
    directory = root() / "entries"
    for path in directory.iterdir() if directory.is_dir() else []:
        if not ENTRY.fullmatch(path.name):
            continue
        try:
            ready = read(path / "ready.json", None)
        except FleetError:
            ready = None
        if isinstance(ready, dict) and ready.get("id") == path.name and (path / "lake").is_dir():
            found.append((path.name, ready))
    return sorted(found, key=lambda item: item[0], reverse=True)


def leases(entry):
    directory = root() / "leases" / entry
    return sorted(path.name for path in directory.iterdir()) if directory.is_dir() else []


def lease(instance):
    """Lease the newest entry for a guest about to start; None if there is none.

    Selection and the lease file are one step under the collection lock, which collection and
    publication also hold, so a selected entry can never be retired before its lease exists.
    """
    if not INSTANCE.fullmatch(instance):
        raise FleetError("Invalid CI instance identity")
    with locked(root() / "collection.lock"):
        available = entries()
        if not available:
            return None
        entry, ready = available[0]
        directory = root() / "leases" / entry
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            os.close(os.open(directory / instance, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        except FileExistsError:
            pass
        return dict(entry=entry, path=str(root() / "entries" / entry), commit=ready.get("commit"),
                    key_digest=ready.get("key_digest"))


def refresh(instance, current):
    """Lease the newest entry for a running guest whose job is starting; None if it holds it.

    A guest leases when it is staged, which can be well before its job reaches the tree: an
    entry published in between would otherwise go unused. The guest keeps its earlier lease,
    still bound beneath the new one, until cleanup releases every lease it holds.
    """
    leased = lease(instance)
    if leased is None or leased["entry"] == (current or {}).get("entry"):
        return None
    return leased


def release(instance):
    """Drop every lease the instance holds; called only once its unit and processes are gone."""
    if not INSTANCE.fullmatch(instance):
        return
    with locked(root() / "collection.lock"):
        (root() / "stale" / instance).unlink(missing_ok=True)
        for directory in (root() / "leases").glob("*") if (root() / "leases").is_dir() else []:
            (directory / instance).unlink(missing_ok=True)
            try:
                directory.rmdir()
            except OSError:
                pass


# While the builder runs, a newer entry is on its way, and a PR job starting on the entry its guest
# holds restores nearly all of main since that entry into its own upper layer: on chungus5, 23 Dec
# 2026, about 62 GB and 0.9 million files a job against 0.7 GB on a matching entry. About 15 such
# jobs ran at once while main's new entry was built (twice, after a release changed the key),
# held the RAID's I/O pressure at 51% (full, avg300) and timed out two PR builds' git checkouts.
# So at most STALE_JOBS jobs a host start on a stale entry; the job-start hook of any other holds
# its job until the new entry publishes (then binds it), the build ends, a stale place frees, or
# HOLD_SECONDS pass, and then goes on as before. Published builds took 20 minutes at the median
# and 30 at the 90th percentile (chungus5, Dec 2026); a held job started after its build did.
# host.json `ci_shared_tree_stale_jobs` (a whole number) and `ci_shared_tree_hold_seconds`
# (0 to 3600; 0 turns holding off) override them.
STALE_JOBS = 4
HOLD_SECONDS = 30 * 60
HOLD_SECONDS_MAX = 3600


def stale_policy(config):
    """(jobs, seconds): how many jobs may run on a stale entry and how long others wait."""
    jobs = config.get("ci_shared_tree_stale_jobs", STALE_JOBS)
    if isinstance(jobs, bool) or not isinstance(jobs, int) or jobs < 0:
        jobs = STALE_JOBS
    seconds = config.get("ci_shared_tree_hold_seconds", HOLD_SECONDS)
    # The range check alone also refuses NaN, infinity and integers too large for a float.
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not 0 <= seconds <= HOLD_SECONDS_MAX:
        seconds = HOLD_SECONDS
    return jobs, seconds


def building():
    """The identity of the build under way, or None.

    Only a unit systemd positively reports active counts: an inconclusive answer must not hold
    jobs for a build that may not exist.
    """
    state = builder_state()
    if not state.get("unit") or not state.get("identity"):
        return None
    if run(["systemctl", "--user", "is-active", state["unit"]], check=False).returncode != 0:
        return None
    return state["identity"]


def stale_jobs(exclude=None):
    """Instances recorded as running a job on a stale entry whose jobs have not ended.

    A guest's supervisor writes native-result.json as its unit's job ends; cleanup, which may
    come much later, then drops the record.
    """
    directory = root() / "stale"
    found = []
    for path in directory.iterdir() if directory.is_dir() else []:
        guest = state_dir() / "vms" / path.name
        if path.name != exclude and guest.is_dir() and not (guest / "native-result.json").exists():
            found.append(path.name)
    return found


def take_stale(instance, identity, entry=None, limit=None):
    """Record a job starting on stale entry `entry` while build `identity` runs.

    Checked with the record's write under the collection lock, which publication, collection
    and an unchanged build's forget_stale hold: "ended" if the builder record no longer names
    build `identity`, and, with a limit, "newer" if `entry` is no longer the newest and "full"
    if `limit` other recorded jobs run; otherwise "taken". Without a limit (a job going on
    unheld) only "ended" refuses, so an unchanged build's records never come back.
    """
    if not INSTANCE.fullmatch(instance):
        raise FleetError("Invalid CI instance identity")
    with locked(root() / "collection.lock"):
        state = builder_state()
        if not state.get("unit") or state.get("identity") != identity:
            return "ended"
        if limit is not None:
            available = entries()
            if available and available[0][0] != entry:
                return "newer"
            if len(stale_jobs(exclude=instance)) >= limit:
                return "full"
        (root() / "stale").mkdir(parents=True, exist_ok=True, mode=0o700)
        atomic(root() / "stale" / instance, dict(build=identity, entry=entry, at=time.time()))
        return "taken"


def forget_stale(identity):
    """Drop the stale-entry records of jobs that started while build `identity` ran."""
    if not identity:
        return
    with locked(root() / "collection.lock"):
        for path in (root() / "stale").iterdir() if (root() / "stale").is_dir() else []:
            try:
                recorded = read(path, {}) or {}
            except FleetError:
                recorded = {}
            if isinstance(recorded, dict) and recorded.get("build") == identity:
                path.unlink(missing_ok=True)


def guest_bind(value):
    """The entry directory a guest may bind, from its native.json lease, or None."""
    if not isinstance(value, dict) or not ENTRY.fullmatch(str(value.get("entry", ""))):
        return None
    path = root() / "entries" / value["entry"]
    if Path(value.get("path", "")) != path or not (path / "ready.json").is_file():
        return None
    return path


def collect():
    """Retire unneeded entries and stale leases; remove trash outside the lock."""
    with locked(root() / "collection.lock"):
        available = entries()
        keep = {entry for entry, _ in available[:KEEP]}
        for directory in (root() / "leases").glob("*") if (root() / "leases").is_dir() else []:
            for holder in list(directory.iterdir()):
                # An instance whose directory and unit are both gone can never release normally.
                if (not (state_dir() / "vms" / holder.name).exists()
                        and not unit_active("tauceti-fleet-vm-" + holder.name + ".service")):
                    holder.unlink(missing_ok=True)
            if any(directory.iterdir()):
                keep.add(directory.name)
            else:
                directory.rmdir()
        # A stale-entry record whose guest is gone no longer counts, nor one an unchanged build
        # left if finish() stopped before forgetting it.
        state = builder_state()
        unchanged = state.get("identity") if not state.get("unit") and state.get("last_outcome") == "unchanged" else None
        for path in (root() / "stale").iterdir() if (root() / "stale").is_dir() else []:
            try:
                recorded = read(path, {}) or {}
            except FleetError:
                recorded = {}
            if (not (state_dir() / "vms" / path.name).exists()
                    or (unchanged and isinstance(recorded, dict) and recorded.get("build") == unchanged)):
                path.unlink(missing_ok=True)
        retired = []
        for entry, _ in available:
            if entry not in keep:
                (root() / "trash").mkdir(parents=True, exist_ok=True, mode=0o700)
                os.rename(root() / "entries" / entry, root() / "trash" / entry)
                retired.append(entry)
        # Entry directories without a valid ready record never became entries.
        for path in (root() / "entries").iterdir() if (root() / "entries").is_dir() else []:
            if path.name not in {entry for entry, _ in available}:
                (root() / "trash").mkdir(parents=True, exist_ok=True, mode=0o700)
                os.rename(path, root() / "trash" / ("invalid-" + secrets.token_hex(4) + "-" + path.name[:40]))
        # Builder directories no build owns any more (a lost builder record, say).
        state = builder_state()
        for path in (root() / "staging").iterdir() if (root() / "staging").is_dir() else []:
            if str(path) != state.get("directory"):
                (root() / "trash").mkdir(parents=True, exist_ok=True, mode=0o700)
                os.rename(path, root() / "trash" / ("staging-" + path.name))
        for path in instances_root().iterdir() if instances_root().is_dir() else []:
            if str(path) != state.get("instance"):
                remove_async(path)
    for path in (root() / "trash").iterdir() if (root() / "trash").is_dir() else []:
        remove_async(path)
    return retired


def remove_async(path):
    """Remove a mapped-UID tree in a bounded background unit, like native cleanup."""
    unit = "tauceti-ci-tree-remove-" + re.sub(r"[^A-Za-z0-9]", "-", path.name)[-60:] + ".service"
    if unit_active(unit):
        return
    run(["systemctl", "--user", "reset-failed", unit], check=False)
    run(["systemd-run", "--user", "--quiet", "--unit=" + unit, "-p", "MemoryMax=256M", "-p", "RuntimeMaxSec=1800",
         "-p", "CPUWeight=10", "-p", "IOWeight=10",
         "unshare", "--user", "--map-auto", "--map-root-user", "rm", "-rf", "--", path], check=False)


# The builder.


def builder_state():
    try:
        return read(root() / "builder.json", {}) or {}
    except FleetError:
        return {}


def unit_active(unit):
    """Whether the unit may still have processes: anything but positively stopped."""
    result = run(["systemctl", "--user", "is-active", unit], check=False)
    return not (result.returncode in (3, 4) and result.stdout.strip() in ("inactive", "failed", "unknown", ""))


def free_bytes():
    usage = os.statvfs(root())
    return usage.f_bavail * usage.f_frsize


def due(config, now=None):
    """Why a build should not start now, or None."""
    now = time.time() if now is None else now
    if not enabled(config):
        return "disabled"
    state = builder_state()
    if state.get("unit") and unit_active(state["unit"]):
        return "building"
    since = now - state.get("last_attempt_at", 0)
    if state.get("last_outcome") == "failed" and since < FAILURE_BACKOFF_SECONDS:
        return "backing off after a failure"
    # A Fleet update changed the wrapper or the key computation: every job now likely misses the
    # newest entry (about 60 GB a job instead of 10), so check at once, whatever its age.
    changed = state.get("key_inputs_sha256") != key_inputs_sha256()
    available = entries()
    if available and not changed and now - available[0][1].get("created_at", 0) < MIN_AGE_SECONDS:
        return "newest entry is recent"
    if len(list((root() / "entries").iterdir())) >= MAX_ENTRIES:
        return "entry limit"
    if free_bytes() < BUILD_FREE_GIB * 1024**3:
        return "disk headroom"
    from . import native_runner
    if not native_runner.ready():
        return "native image not prepared"
    # Last, so the probe's network requests run only when a build could start.
    if since < KEY_CHECK_SECONDS and not changed:
        news = published_news(state, now)
        if news is False or (news is None and since < CHECK_SECONDS):
            return "checked recently"
    return None


def key_inputs_sha256():
    """One digest of the key's inputs that come from this Fleet install, not from the job.

    The guest copies of these files (native_runner.materialize) are the key's wrapper_sha256 and
    the code computing the key. The last build attempt records the digest it ran with.
    """
    digest = hashlib.sha256()
    for module in KEY_INPUTS:
        digest.update(hashlib.sha256(Path(module.__file__).read_bytes()).digest())
    return digest.hexdigest()


def _request(url, method="GET"):
    request = urllib.request.Request(url, method=method, headers={"User-Agent": "curl/8"})
    with urllib.request.urlopen(request, timeout=PROBE_TIMEOUT_SECONDS) as response:
        return response.read(4096)


def probe_main():
    """main's tip and whether its revision map is published, as the builder would find it.

    The builder's newest-published walk starts at the tip, and a landing fast-forwards main to a
    staging tip whose map was published before it landed, so the tip is the commit to ask about.
    """
    listed = run(["git", "ls-remote", "--exit-code", MAIN_REPOSITORY, "refs/heads/main"],
                 timeout=PROBE_TIMEOUT_SECONDS, env=dict(os.environ, GIT_TERMINAL_PROMPT="0"))
    fields = listed.stdout.split()
    commit = fields[0] if fields else ""
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise FleetError("main's tip is not a commit")
    toolchain = _request(MAIN_TOOLCHAIN.format(commit=commit)).decode().strip()
    if not re.fullmatch(r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+:[A-Za-z0-9._-]+", toolchain):
        raise FleetError("main's lean-toolchain is not a toolchain name")
    # The builder's scope spelling (ci_tree_guest.newest_published).
    scope = toolchain.replace("/", "--").replace(":", "---")
    try:
        _request(map_url(scope, commit), method="HEAD")
    except urllib.error.HTTPError as error:
        if error.code in (403, 404):
            return commit, False
        raise
    return commit, True


def module_env():
    """The environment for a ``python -m tauceti_fleet...`` child of this process.

    The controller imports Fleet from its release by editing ``sys.path`` (bin/tauceti-fleet),
    which a child interpreter does not inherit; without PYTHONPATH it cannot import this module.
    """
    package_parent = str(Path(__file__).resolve().parent.parent)
    inherited = os.environ.get("PYTHONPATH")
    return dict(os.environ, PYTHONPATH=package_parent + (os.pathsep + inherited if inherited else ""))


def ask_probe():
    """probe_main's answer from a child process, so one deadline bounds all its requests."""
    return json.loads(run([sys.executable, "-m", MODULE, "probe"], timeout=PROBE_DEADLINE_SECONDS,
                           env=module_env()).stdout)


def published_news(state, now):
    """True when main's tip has a published map no entry or recent build has; None if unknown.

    The answer is cached in builder.json for PROBE_SECONDS. Any failure answers None, and the
    caller then keeps today's CHECK_SECONDS schedule.
    """
    probe = state.get("probe") if isinstance(state.get("probe"), dict) else {}
    if not 0 <= now - probe.get("at", 0) < PROBE_SECONDS:
        try:
            answer = ask_probe()
            if not re.fullmatch(r"[0-9a-f]{40}", str(answer.get("commit"))) or type(answer.get("published")) is not bool:
                raise ValueError("malformed probe answer")
            probe = dict(at=now, commit=answer["commit"], published=answer["published"])
        except (FleetError, ValueError, AttributeError) as error:
            probe = dict(at=now, error=f"{type(error).__name__}: {error}"[:200])
        state["probe"] = probe
        atomic(root() / "builder.json", state)
    if probe.get("error") or not isinstance(probe.get("commit"), str):
        return None
    known = {ready.get("commit") for _, ready in entries()[:1]}
    last = state.get("last_result") if isinstance(state.get("last_result"), dict) else {}
    if last.get("outcome") in ("published", "unchanged"):
        known.add(last.get("commit"))
    if not probe.get("published"):
        # A landing publishes its tip's map first, so an unpublished new tip is a push outside
        # the queue, with perhaps a published ancestor the builder would take: today's schedule.
        return False if probe["commit"] in known else None
    return probe["commit"] not in known


def tick(config):
    """Controller loop hook: finish a build, collect, then maybe start the next build."""
    root().mkdir(parents=True, exist_ok=True, mode=0o700)
    for name in ("entries", "staging", "trash", "leases"):
        (root() / name).mkdir(exist_ok=True, mode=0o700)
    finish()
    collect()
    reason = due(config)
    if reason is None:
        start()
    return reason


def instances_root():
    # Short: the instance's AF_UNIX sockets must fit in 108 bytes.
    return state_dir() / "ct"


def start():
    """Launch one builder instance as a transient unit at PR CI priority.

    The instance (sockets, control link, rootfs) lives under a short state path; the tree it
    writes lives in the pool's staging directory, on the entries' filesystem, so publication is
    a rename.
    """
    from . import native_inside, native_runner
    # Record the attempt before any setup can fail, so a failing setup backs off rather than
    # retrying at every tick.
    state = builder_state()
    state.update(last_attempt_at=time.time(), key_inputs_sha256=key_inputs_sha256())
    atomic(root() / "builder.json", state)
    try:
        unit = _launch(native_inside, native_runner)
    except (FleetError, OSError, ValueError, KeyError) as error:
        state = builder_state()
        # A unit that may have started stays recorded for finish(); its failure is finish()'s.
        if not state.get("unit"):
            state.update(last_outcome="failed", last_error=f"builder setup: {type(error).__name__}: {error}"[:500])
            atomic(root() / "builder.json", state)
        if isinstance(error, FleetError):
            raise
        raise FleetError(f"shared-tree builder setup failed: {error}") from error
    return unit


def _launch(native_inside, native_runner):
    identity = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "-" + secrets.token_hex(4)
    directory = root() / "staging" / identity
    instance = instances_root() / identity[-8:]
    (directory / "tree").mkdir(parents=True, mode=0o700)
    (instance / "control/input").mkdir(parents=True, mode=0o700)
    # The guest's runner reads its inputs; the host directories are the guest's root's.
    (instance / "control/input").chmod(0o755)
    previous = entries()
    if previous:
        for name, value in (("previous-commit", previous[0][1]["commit"]), ("previous-key", previous[0][1]["key_digest"])):
            (instance / "control/input" / name).write_text(value)
            (instance / "control/input" / name).chmod(0o644)
    (instance / "control/offline-job.sh").write_text(BUILD_SCRIPT)
    # The guest bootstrap consumes a JIT input; the offline runner never registers.
    (instance / "control/jit").write_text("unregistered-ci-tree-builder")
    (instance / "control/jit").chmod(0o600)
    atomic(instance / "native.json", dict(image=native_runner.image(), disk_budget_gib=native_inside.DISK_BUDGET_GIB,
                                          memory_gib=native_runner.MEMORY_GIB, lean_runtime=True,
                                          ci_tree_builder=str(directory / "tree")))
    # The host pressure service finds guests under vms/; the builder's Lean waits for permits too.
    bridge = state_dir() / "vms" / ("ci-tree-" + identity)
    bridge.parent.mkdir(parents=True, exist_ok=True)
    bridge.symlink_to(instance, target_is_directory=True)
    unit = "tauceti-ci-tree-build-" + identity + ".service"
    state = builder_state()
    state.update(unit=unit, identity=identity, directory=str(directory), instance=str(instance),
                 started_at=time.time(), last_attempt_at=time.time(), bridge=str(bridge))
    atomic(root() / "builder.json", state)
    try:
        run(["systemd-run", "--user", "--quiet", "--unit=" + unit, "--slice=tauceti-fleet-ci.slice",
             "-p", "CPUWeight=100", "-p", "ManagedOOMPreference=avoid", "-p", "MemorySwapMax=0",
             # No RemainAfterExit: an exited builder must read as inactive to finish().
             "-p", "KillMode=control-group", "-p", f"RuntimeMaxSec={BUILD_TIMEOUT_SECONDS}",
             *native_runner.properties(),
             # An isolated test root (tests/integration/ci_tree_build.py) reaches the unit too.
             *[f"--setenv={k}={v}" for k, v in sorted(os.environ.items()) if k in ISOLATION],
             sys.executable, "-m", MODULE, "build", instance, directory], timeout=30)
    except FleetError:
        # A timeout can come after systemd created the unit: keep ownership (and the pressure
        # bridge) for finish() unless the unit is positively stopped.
        if not unit_active(unit):
            state.update(unit=None, last_outcome="failed", last_error="builder unit did not start")
            atomic(root() / "builder.json", state)
            bridge.unlink(missing_ok=True)
        raise
    return unit


def builder_tree(value):
    """The staging tree a builder instance may bind at its workspace's .lake, or None."""
    path = Path(str(value or ""))
    if path.name != "tree" or path.parent.parent != root() / "staging" or not path.is_dir() or path.is_symlink():
        return None
    return path


def finish():
    """Record a finished builder unit's outcome and release its staging directory."""
    state = builder_state()
    unit = state.get("unit")
    if not unit or unit_active(unit):
        return None
    directory = Path(state.get("directory") or "")
    instance = Path(state.get("instance") or "")
    result = {}
    try:
        result = read(directory / "build-result.json", {}) or {}
    except FleetError:
        pass
    outcome = result.get("outcome") or "failed"
    state.update(unit=None, directory=None, instance=None, last_outcome=outcome, last_finished_at=time.time(), last_result=result,
                 last_error=result.get("error") if outcome == "failed" else None)
    run(["systemctl", "--user", "reset-failed", unit], check=False)
    run(["systemctl", "--user", "stop", unit], check=False)
    Path(state.get("bridge", "/nonexistent")).unlink(missing_ok=True)
    if directory.parent == root() / "staging" and directory.exists():
        (root() / "trash").mkdir(parents=True, exist_ok=True, mode=0o700)
        os.rename(directory, root() / "trash" / ("staging-" + directory.name))
    if instance.parent == instances_root() and instance.exists():
        remove_async(instance)
    with (root() / "builds.jsonl").open("a") as stream:
        stream.write(json.dumps(dict(at=time.time(), unit=unit, **result), sort_keys=True) + "\n")
    history = root() / "builds.jsonl"
    if history.stat().st_size > 1024**2:
        lines = history.read_text().splitlines(keepends=True)
        history.write_text("".join(lines[len(lines) // 2:]))
    atomic(root() / "builder.json", state)
    if outcome == "unchanged":
        # The newest entry still served: jobs that started during this build were not stale.
        # After builder.json drops the unit, so take_stale can no longer add one of them.
        forget_stale(state.get("identity"))
    return outcome


def build(instance, directory):
    """The builder unit's body: run the offline instance, then verify and publish its tree."""
    from . import native_runner
    instance, directory = Path(instance), Path(directory)
    started = time.time()
    result = dict(identity=directory.name, started_at=started)
    try:
        code = native_runner.serve(instance, offline=True)
        report = native_runner.shared_json(instance / "control/telemetry/ci-tree-report.json", {}) or {}
        native = read(instance / "native-result.json", {}) or {}
        result.update(build_seconds=round(time.time() - started, 1), exit_code=code, io=native.get("io"),
                      phases=_phases(instance / "control/telemetry/ci-tree-phases.tsv"))
        if report.get("unchanged"):
            result.update(outcome="unchanged", commit=report.get("commit"))
        elif code != 0 or report.get("ok") is not True:
            result.update(outcome="failed", error=str(report.get("error") or f"builder exited {code}")[:500])
        else:
            toolchain = native_runner.shared_json(instance / "control/telemetry/ci-tree-toolchain.json", None)
            result.update(outcome="published", **publish(directory, report, toolchain))
    except (FleetError, OSError, ValueError, KeyError) as error:
        result.update(outcome="failed", error=f"{type(error).__name__}: {error}"[:500])
    result["seconds"] = round(time.time() - started, 1)
    atomic(directory / "build-result.json", result)
    return 0 if result["outcome"] != "failed" else 1


def _phases(path):
    try:
        rows = [line.split("\t") for line in Path(path).read_text().splitlines()]
        return [[name, float(at)] for name, at in rows]
    except (OSError, ValueError):
        return None


def toolchain_name(pin):
    match = OFFICIAL_PIN.fullmatch(pin) if isinstance(pin, str) else None
    return "leanprover--lean4---" + match[1] if match else None


def ship_toolchain(entry, record, key):
    """Check the builder's toolchain copy at ``entry/toolchain``; its ready record, or None.

    It must be one elan toolchain directory named for an official release pin equal to the
    entry key's toolchain, with the guest's record of it, and pass the same structure check as
    ``lake/``. Anything else means the entry ships without it, never that publication fails.
    """
    pin = (key or {}).get("toolchain") if isinstance(key, dict) else None
    name = toolchain_name(pin)
    directory = entry / "toolchain"
    if (name is None or not isinstance(record, dict) or record.get("pin") != pin or record.get("name") != name
            or not isinstance(record.get("digest"), str) or not re.fullmatch(r"[0-9a-f]{64}", record["digest"])):
        return None
    try:
        children = sorted(path.name for path in directory.iterdir())
    except OSError:
        return None
    if children != [name] or (directory / name).is_symlink() or not (directory / name).is_dir():
        return None
    inventory = entry / "toolchain-inventory.jsonl.gz"
    checked = run(["unshare", "--user", "--map-auto", "--map-root-user", sys.executable, "-m", MODULE,
                   "inventory", directory, inventory], timeout=3600, check=False, env=module_env())
    if checked.returncode != 0:
        inventory.unlink(missing_ok=True)
        return None
    summary = json.loads(checked.stdout.strip().splitlines()[-1])
    os.chmod(inventory, 0o644)
    return dict(pin=pin, name=name, digest=record["digest"], files=summary["files"], bytes=summary["bytes"],
                inventory_sha256=summary["inventory_sha256"])


def publish(directory, report, toolchain=None):
    """Check the tree's structure, record its inventory and rename it into entries/ atomically."""
    commit = report.get("commit")
    if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise FleetError("builder report has no commit")
    if not isinstance(report.get("key_digest"), str) or not re.fullmatch(r"[0-9a-f]{64}", report["key_digest"]):
        raise FleetError("builder report has no key")
    identity = directory.name[:16] + "-" + commit[:12] + "-" + secrets.token_hex(4)
    if not ENTRY.fullmatch(identity):
        raise FleetError("invalid entry identity")
    entry = directory / "entry"
    entry.mkdir(mode=0o755)
    # The tree is owned by the guest's mapped runner; moving a directory needs its owner's rights.
    # The toolchain copy leaves the tree first, so lake/ is exactly what the guest verified.
    staged = directory / "tree" / TOOLCHAIN_STAGE
    # The tree's root is the guest runner's 0700 directory, which this account cannot search, so
    # Path.exists here always says no: ask the mapped root whether the copy is there.
    present = run(["unshare", "--user", "--map-auto", "--map-root-user", "sh", "-c",
                   'test -e "$1" || test -L "$1"', "sh", staged], timeout=60, check=False)
    if present.returncode == 0:
        run(["unshare", "--user", "--map-auto", "--map-root-user", "mv", "-T", "--", staged, entry / "toolchain"],
            timeout=60)
    run(["unshare", "--user", "--map-auto", "--map-root-user", "mv", "-T", "--", directory / "tree", entry / "lake"],
        timeout=60)
    inventory = entry / "inventory.jsonl.gz"
    checked = run(["unshare", "--user", "--map-auto", "--map-root-user", sys.executable, "-m", MODULE,
                   "inventory", entry / "lake", inventory], timeout=3600, check=False, env=module_env())
    if checked.returncode != 0:
        detail = (checked.stdout.strip().splitlines() or checked.stderr.strip().splitlines() or ["no detail"])[-1]
        raise FleetError("structure check failed: " + detail[:300])
    summary = json.loads(checked.stdout.strip().splitlines()[-1])
    shipped = None
    if (entry / "toolchain").exists() or (entry / "toolchain").is_symlink():
        shipped = ship_toolchain(entry, toolchain, report.get("key"))
        if shipped is None:
            (root() / "trash").mkdir(parents=True, exist_ok=True, mode=0o700)
            run(["unshare", "--user", "--map-auto", "--map-root-user", "mv", "-T", "--", entry / "toolchain",
                 root() / "trash" / ("toolchain-" + identity)], timeout=60)
            remove_async(root() / "trash" / ("toolchain-" + identity))
    ready = dict(version=1, id=identity, commit=commit, key=report.get("key"), key_digest=report["key_digest"],
                 created_at=time.time(), files=summary["files"], bytes=summary["bytes"],
                 inventory_sha256=summary["inventory_sha256"], verifier={k: report.get(k) for k in (
                     "modules", "root_traces", "unmapped_root_traces", "package_outputs", "artifacts",
                     "hashed_files", "removed", "verify_seconds")})
    if shipped is not None:
        ready["toolchain"] = shipped
    atomic(entry / "ready.json", ready)
    os.chmod(entry / "ready.json", 0o644)
    os.chmod(inventory, 0o644)
    with locked(root() / "collection.lock"):
        os.rename(entry, root() / "entries" / identity)
    return dict(entry=identity, commit=commit, files=summary["files"], bytes=summary["bytes"],
                toolchain=shipped["name"] if shipped else None)


def inventory(tree, output):
    """Fail-closed structure check and stat inventory of an entry tree, as the mapped root.

    Only directories, regular files and symlinks that stay inside the tree; every file owned by
    the guest's runner; no set-ID, sticky or world-writable modes; and every hard link's other
    names inside the tree, so no inode is shared with anything outside it. Modes stay as Lake
    left them: read-only comes from the bind, and Lake rewrites `.hash` and `.trace` in place.
    """
    import hashlib
    tree = Path(tree)
    if not tree.is_dir() or tree.is_symlink():
        raise FleetError("entry tree is missing")
    real_tree = os.path.realpath(tree)
    links = {}
    count = total = 0
    digest = hashlib.sha256()
    with gzip.open(output, "wt") as stream:
        def fail(error):
            raise FleetError(f"cannot read the entry tree: {error}")
        for directory, directories, files in os.walk(tree, onerror=fail):
            directories.sort()
            for name in sorted(directories) + sorted(files):
                path = Path(directory) / name
                info = path.lstat()
                relative = str(path.relative_to(tree))
                mode = info.st_mode
                if info.st_uid != RUNNER_UID or info.st_gid != RUNNER_GID:
                    raise FleetError(f"{relative} is not owned by the guest runner")
                if mode & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX) or (mode & stat.S_IWOTH and not stat.S_ISLNK(mode)):
                    raise FleetError(f"{relative} has a forbidden mode {stat.filemode(mode)}")
                target = None
                if stat.S_ISLNK(mode):
                    target = os.readlink(path)
                    try:
                        # The whole chain, not the text: `b -> a/..` with `a -> .` escapes.
                        resolved = os.path.realpath(path, strict=True)
                    except (OSError, RuntimeError):
                        raise FleetError(f"{relative} is a dangling or looping link") from None
                    if os.path.isabs(target) or os.path.commonpath([real_tree, resolved]) != real_tree:
                        raise FleetError(f"{relative} links outside the entry")
                elif stat.S_ISREG(mode):
                    if info.st_nlink > 1:
                        seen = links.setdefault(info.st_ino, [info.st_nlink, 0])
                        seen[1] += 1
                        if seen[1] == 1:
                            total += info.st_blocks * 512  # Each inode's blocks once.
                    else:
                        total += info.st_blocks * 512
                elif not stat.S_ISDIR(mode):
                    raise FleetError(f"{relative} has a forbidden file type")
                count += 1
                if count > MAX_ENTRY_FILES or total > MAX_ENTRY_BYTES:
                    raise FleetError("entry exceeds its size bounds")
                record = [relative, stat.S_IFMT(mode), stat.S_IMODE(mode), info.st_size, info.st_mtime_ns,
                          info.st_ctime_ns, info.st_ino, info.st_nlink, target]
                line = json.dumps(record) + "\n"
                digest.update(line.encode())
                stream.write(line)
    outside = [ino for ino, (nlink, seen) in links.items() if seen != nlink]
    if outside:
        raise FleetError(f"{len(outside)} hard-linked files have names outside the entry")
    return dict(files=count, bytes=total, inventory_sha256=digest.hexdigest())


def status():
    """Small summary for status.json; never walks a tree."""
    try:
        state = builder_state()
        return dict(entries=[dict(id=entry, commit=ready.get("commit"), created_at=ready.get("created_at"),
                                  files=ready.get("files"), bytes=ready.get("bytes"), leases=len(leases(entry)))
                             for entry, ready in entries()],
                    building=bool(state.get("unit")), stale_jobs=len(stale_jobs()), last_outcome=state.get("last_outcome"),
                    last_finished_at=state.get("last_finished_at"), last_error=state.get("last_error"),
                    last_result={k: (state.get("last_result") or {}).get(k) for k in (
                        "outcome", "commit", "entry", "seconds", "build_seconds", "files", "bytes")})
    except (OSError, FleetError) as error:
        return dict(error=str(error)[:200])


def main():
    action, *args = sys.argv[1:]
    if action == "build":
        return build(args[0], args[1])
    if action == "probe":
        # Every failure is a nonzero exit: the controller then keeps the CHECK_SECONDS schedule.
        commit, published = probe_main()
        print(json.dumps(dict(commit=commit, published=published)))
        return 0
    if action == "inventory":
        try:
            print(json.dumps(inventory(args[0], args[1])))
        except (FleetError, OSError) as error:
            print(f"{type(error).__name__}: {error}")
            return 1
        return 0
    raise FleetError("Unknown shared tree action")


if __name__ == "__main__":
    raise SystemExit(main())
