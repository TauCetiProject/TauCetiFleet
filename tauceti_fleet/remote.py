"""SSH deployment and a JSON stdin protocol. No shell interpolation of payloads."""

import io
import json
import re
import shlex
import zipfile
from pathlib import Path

from . import claude_credentials
from .process import run
from .store import FleetError, atomic, config_dir, locked, read


def validate_target(target):
    if not re.fullmatch(r"(?:[a-zA-Z0-9_][a-zA-Z0-9_.-]*@)?[a-zA-Z0-9_][a-zA-Z0-9_.-]*", target):
        raise FleetError("Use an SSH hostname/alias or user@hostname; configure ports and jump hosts in ~/.ssh/config")
    return target


def ssh(target, remote_command, *, input=None, timeout=60):
    validate_target(target)
    # Existing known-host verification remains enabled. Never accept new host
    # keys silently, disable verification, or retry an ambiguous mutation.
    return run(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "--", target, remote_command],
        input=input,
        timeout=timeout,
    )


def call(target, payload, *, timeout=90, expected_machine_id=None):
    if expected_machine_id is not None:
        payload = dict(payload, expected_machine_id=expected_machine_id)
        if payload.get("action") != "status":
            # Older hosts ignore the new RPC field. Read their stable identity
            # before sending a mutation or replacing their installed release.
            call(target, dict(action="status"), timeout=min(timeout, 90), expected_machine_id=expected_machine_id)
    if target == "local":
        from .host import rpc

        value = rpc(payload)
    else:
        result = ssh(target, '"$HOME/.local/bin/tauceti-fleet" _host', input=json.dumps(payload), timeout=timeout)
        try:
            reply = json.loads(result.stdout)
        except ValueError:
            raise FleetError(
                "Remote host did not return a fleet response; check its installation and SSH login shell"
            ) from None
        if not reply.get("ok"):
            raise FleetError(reply.get("error", "Remote operation failed"))
        value = reply["result"]
    if expected_machine_id is not None and payload.get("action") == "status" and value.get("machine_id") != expected_machine_id:
        raise FleetError("Host identity differs from inventory; verify the SSH target before acting")
    return value


# store.data_dir() for scripts that run on a host before any release is importable.
DATA_DIR = r"""base=os.environ.get('TAUCETI_FLEET_DATA')
if base is None:
    try: base=json.loads((pathlib.Path(os.environ.get('TAUCETI_FLEET_CONFIG',pathlib.Path.home()/'.config/tauceti-fleet')).expanduser()/'host.json').read_text()).get('data_dir')
    except FileNotFoundError: pass
base=pathlib.Path(base or pathlib.Path.home()/'.local/share/tauceti-fleet').expanduser()
"""

BOOTSTRAP = r"""import hashlib,io,json,os,pathlib,shlex,sys,tempfile,zipfile
raw=sys.stdin.buffer.read(32*1024*1024+1)
if len(raw)>32*1024*1024: raise SystemExit('Fleet release exceeds deployment limit')
digest=hashlib.sha256(raw).hexdigest()
""" + DATA_DIR + r"""base.mkdir(parents=True,exist_ok=True,mode=0o700)
release=base/'releases'/digest
release.parent.mkdir(exist_ok=True,mode=0o700)
with zipfile.ZipFile(io.BytesIO(raw)) as archive:
    for entry in archive.infolist():
        p=pathlib.PurePosixPath(entry.filename)
        if p.is_absolute() or '..' in p.parts or not (entry.filename.startswith('tauceti_fleet/') or entry.filename=='release.json'):
            raise SystemExit('Invalid release archive member')
        if entry.file_size>4*1024*1024: raise SystemExit('Release member too large')
    if not release.exists():
        temporary=pathlib.Path(tempfile.mkdtemp(dir=release.parent))
        archive.extractall(temporary)
        temporary.rename(release)
if len(sys.argv)>1 and sys.argv[1]=='live':
    sys.path.insert(0,str(release))
    from tauceti_fleet.update import install
    from tauceti_fleet.store import FleetError
    checked={} if len(sys.argv)<4 else dict(expected_revision=None if sys.argv[3]=='none' else sys.argv[3])
    try:
        result=install(release,expected_machine_id=sys.argv[2],**checked)
    except FleetError as exc:
        result=dict(installed=False,error=str(exc))
    print(json.dumps(result))
    raise SystemExit(0)
sys.path.insert(0,str(release))
from tauceti_fleet.host import preflight_deploy
from tauceti_fleet.store import FleetError
try:
    preflight_deploy()
except FleetError as exc:
    print(json.dumps(dict(installed=False,error=str(exc))))
    raise SystemExit(0)
current=base/'current'
temporary=base/('.current-'+str(os.getpid()))
temporary.symlink_to(release)
os.replace(temporary,current)
metadata=json.loads((release/'release.json').read_text())
(base/'release.json').write_text(json.dumps(metadata))
binary=pathlib.Path.home()/'.local/bin/tauceti-fleet'
binary.parent.mkdir(parents=True,exist_ok=True)
launcher='import os,sys; sys.path.insert(0,os.path.realpath('+repr(str(current))+')); from tauceti_fleet.cli import main; raise SystemExit(main())'
python=getattr(sys,'_base_executable',sys.executable)
binary.write_text('#!/bin/sh\nexec '+shlex.quote(python)+' -c '+shlex.quote(launcher)+' "$@"\n')
binary.chmod(0o755)
print(json.dumps(dict(installed=True,release=digest)))
"""


REVISION = re.compile(r"[a-f0-9]{40}")
REPOSITORY = "TauCetiProject/TauCetiFleet"
# A live update may export both native images (up to 2,100 s each: the export VM
# plus extraction) before worker staging and handover.
LIVE_UPDATE_TIMEOUT = 5400

INSTALLED_REVISION = r"""import json,os,pathlib
""" + DATA_DIR + r"""try: value=json.loads((base/'release.json').read_text())
except FileNotFoundError: value={}
if not isinstance(value,dict): raise SystemExit('release.json is not an object')
print(json.dumps(value.get('revision')))
"""


def probe(args, **kwargs):
    """Run an optional lookup; a missing tool or timeout means unknown."""
    try:
        return run(args, check=False, **kwargs)
    except FleetError:
        return None


def source_revision(root):
    """The Fleet commit this package was built from, if it is known exactly."""
    checkout = root.parent
    if (checkout / ".git").exists():
        head = probe(["git", "-C", checkout, "rev-parse", "HEAD"])
        dirty = probe(["git", "-C", checkout, "status", "--porcelain", "--", "tauceti_fleet", "release.json"])
        # Local edits are not the recorded commit; an unknown revision is safer.
        if head and dirty and head.returncode == 0 and dirty.returncode == 0 and not dirty.stdout.strip():
            revision = head.stdout.strip()
            return revision if REVISION.fullmatch(revision) else None
        return None
    from importlib import metadata

    try:
        distribution = metadata.distribution("tauceti-fleet")
        if Path(distribution.locate_file("tauceti_fleet")).resolve() != root:
            return None
        revision = json.loads(distribution.read_text("direct_url.json") or "{}").get("vcs_info", {}).get("commit_id")
    except (metadata.PackageNotFoundError, ValueError, AttributeError):
        return None
    return revision if isinstance(revision, str) and REVISION.fullmatch(revision) else None


def manifest():
    root = Path(__file__).resolve().parent
    value = read(root / "release.json", read(root.parent / "release.json", {}))
    revision = source_revision(root)
    if revision:
        value = dict(value, revision=revision)
    return value


def archive():
    root = Path(__file__).resolve().parent
    stream = io.BytesIO()
    def member(zipped, name, contents):
        # A release is identified by contents, including when a host packages
        # its own extracted installation. Extraction timestamps are incidental.
        entry = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
        entry.compress_type = zipfile.ZIP_DEFLATED
        zipped.writestr(entry, contents)
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as zipped:
        for path in sorted(root.glob("*.py")):
            member(zipped, "tauceti_fleet/" + path.name, path.read_bytes())
        member(zipped, "release.json", json.dumps(manifest(), sort_keys=True))
    return stream.getvalue()


def installed_revision(target):
    """The Fleet commit recorded by the host's current release, if any."""
    if target == "local":
        import sys

        result = run([getattr(sys, "_base_executable", sys.executable), "-c", INSTALLED_REVISION])
    else:
        result = ssh(target, "python3 -c " + shlex.quote(INSTALLED_REVISION))
    try:
        revision = json.loads(result.stdout)
    except ValueError:
        raise FleetError("Cannot read the host's installed Fleet release") from None
    # Absent means a release from before revisions were recorded; anything
    # else unexpected must not silently disable the ancestry check.
    if revision is not None and not (isinstance(revision, str) and REVISION.fullmatch(revision)):
        raise FleetError("Host release records an invalid Fleet revision; inspect it or pass --allow-downgrade")
    return revision


def descends(ancestor, revision):
    """True or False when known; None when neither git nor GitHub can decide."""
    if ancestor == revision:
        return True
    checkout = Path(__file__).resolve().parent.parent
    if (checkout / ".git").exists():
        result = probe(["git", "-C", checkout, "merge-base", "--is-ancestor", ancestor, revision])
        shallow = probe(["git", "-C", checkout, "rev-parse", "--is-shallow-repository"])
        complete = shallow is not None and shallow.returncode == 0 and shallow.stdout.strip() == "false"
        # Truncated history can hide a real ancestor; only a positive answer is final.
        if result and (result.returncode == 0 or result.returncode == 1 and complete):
            return result.returncode == 0
    result = probe(["gh", "api", f"repos/{REPOSITORY}/compare/{ancestor}...{revision}", "--jq", ".status"], timeout=60)
    status = result.stdout.strip() if result and result.returncode == 0 else ""
    return {"identical": True, "ahead": True, "behind": False, "diverged": False}.get(status)


def check_release_order(target, revision):
    """Refuse to replace the host's release with one that is not its descendant."""
    installed = installed_revision(target)
    if installed is None:
        return None  # Releases installed before revisions were recorded.
    if revision is None:
        raise FleetError(f"Host runs Fleet {installed[:12]}, but this CLI's revision is unknown; update from a clean "
                         "TauCetiFleet checkout or pass --allow-downgrade")
    order = descends(installed, revision)
    if order is None:
        raise FleetError(f"Cannot verify that Fleet {revision[:12]} descends from the host's {installed[:12]}; "
                         "fetch the checkout or pass --allow-downgrade")
    if not order:
        raise FleetError(f"Fleet {revision[:12]} does not descend from the host's {installed[:12]}; refusing to "
                         "replace a newer release (update from current main or pass --allow-downgrade)")
    return installed


def profile(name):
    profiles = read(config_dir() / "profiles.json", {})
    if name in profiles:
        value = dict(profiles[name])
    elif name == "ai-for-science":
        value = dict(
            github_account="tauceti-ai-for-science",
            anthropic_api_key_file=str(Path.home() / ".config/tauceti/secrets/TAUCETI_AI_FOR_SCIENCE_API_KEY"),
        )
        # Reuse the configured science profile's account/model/read-service
        # choices without copying a whole credential directory or raw config.
        import tomllib

        path = Path.home() / ".config/tauceti/workers.toml"
        if path.exists():
            workers = tomllib.loads(path.read_text()).get("workers", [])
            source = next((w for w in workers if w.get("id") == "tauceti-ai-for-science"), {})
            for key in (
                "github_account",
                "max_open_prs",
                "anthropic_api_key_file",
                "author_model",
                "author_effort",
                "github_state_url",
                "github_state_token_file",
            ):
                if source.get(key):
                    value[key] = source[key]
    else:
        raise FleetError(f"Profile {name!r} does not exist; define it in {config_dir() / 'profiles.json'}")
    if value.get("ci_broker_url") or value.get("ci_broker_token_file"):
        raise FleetError("Machine-bound CI credentials cannot be deployed as a profile; use enroll HOST")
    allowed = {"github_account", "max_open_prs", "runner_group_id", "github_state_url", "incidents", "hold_declined"}
    result = {k: v for k, v in value.items() if k in allowed}
    # Always sent, so removing one of these keys from a profile returns the host to its default.
    for key in ("author_model", "author_effort", "agent", "claude_billing", "sandbox", "pace", "progress_repo", "progress_ref"):
        result[key] = value.get(key)
    for key in claude_credentials.KINDS:
        result[key] = bool(value.get(key)) or None
    # Sent only when the profile names it, so groups edited on the host outlive a repeated add.
    if "slots" in value:
        result["slots"] = value["slots"]
    credentials = {}
    times = result["credential_times"] = {}
    for name in ("anthropic_api_key_file", "github_token_file", "ci_token_file", "github_state_token_file", *claude_credentials.KINDS):
        if name == "anthropic_api_key_file" and result["claude_billing"] == "subscription":
            continue
        if value.get(name):
            path = Path(value[name]).expanduser()
            if path.exists():
                if path.stat().st_mode & 0o077:
                    raise FleetError(f"Credential file {path} is not private; use chmod 600")
                credentials[name] = path.read_text().strip()
                if name in claude_credentials.KINDS:
                    times[name] = path.stat().st_mtime
    if "github_token_file" not in credentials and result.get("github_account"):
        token = run(["gh", "auth", "token", "--user", result["github_account"]], check=False)
        if token.returncode == 0:
            credentials["github_token_file"] = token.stdout.strip()
    result["credentials"] = credentials
    return result


def inventory():
    return read(config_dir() / "inventory.json", {})


def resolve(name):
    entries = inventory()
    if name in entries:
        return entries[name]
    for entry in entries.values():
        if name in (entry["target"], entry["machine_id"]) or name in entry.get("aliases", []):
            return entry
    raise FleetError(f"Unknown fleet host {name!r}; use add or enroll first")


def deploy(target, *, live=False, expected_machine_id=None, allow_downgrade=False):
    """Install this release on the explicitly selected machine."""
    args = ["live", expected_machine_id] if live else []
    if live:
        if not expected_machine_id:
            raise FleetError("Live update requires the installed host identity")
        call(target, dict(action="status"), expected_machine_id=expected_machine_id)
        if not allow_downgrade:
            # The host rechecks this under its update lock, so a concurrent
            # update cannot slip an older release past the ancestry check.
            args.append(check_release_order(target, manifest().get("revision")) or "none")
    if target != "local":
        command = "python3 -c " + shlex.quote(BOOTSTRAP)
        command += "".join(" " + shlex.quote(a) for a in args)
        result = ssh(target, command, input=archive(), timeout=LIVE_UPDATE_TIMEOUT if live else 120)
    else:
        import sys

        python = getattr(sys, "_base_executable", sys.executable)
        result = run([python, "-c", BOOTSTRAP, *args], input=archive(), timeout=LIVE_UPDATE_TIMEOUT if live else 120)
    try:
        reply = json.loads(result.stdout)
    except ValueError:
        raise FleetError("Deployment did not return a Fleet response; inspect the installed release before retrying") from None
    if not reply.get("installed"):
        raise FleetError(reply.get("error", "Deployment did not complete"))
    return reply


def remember(target, status, *, profile_name):
    name = target.split("@")[-1]
    path = config_dir() / "inventory.json"
    with locked(path.with_suffix(".lock")):
        entries = inventory()
        matching = next((k for k, v in entries.items() if v["machine_id"] == status["machine_id"]), name)
        prior = entries.get(matching, {})
        if prior.get("machine_id") != status["machine_id"]:
            prior = {}
        aliases = sorted(set(prior.get("aliases", []) + [target, name]))
        entries[matching] = dict(target=target, machine_id=status["machine_id"], aliases=aliases,
                                 profile=profile_name, ci_enrolled=bool(status.get("ci_enrolled")))
        atomic(path, entries)
    return matching


def add(target, *, profile_name="ai-for-science", no_ci=False, preserve_profile=False, expected_machine_id=None):
    if expected_machine_id:
        call(target, dict(action="status"), expected_machine_id=expected_machine_id)
    deploy(target)
    # Enrolled hosts generate their credential on the server. Updating the
    # release must not require (or copy) that credential onto the SSH client.
    payload = dict(action="configure") if preserve_profile else dict(
        action="configure", profile=profile_name, ci_allowed=not no_ci, **profile(profile_name)
    )
    usage = payload.get("credentials", {}).get(claude_credentials.USAGE)
    if usage is None:
        status = call(target, payload, expected_machine_id=expected_machine_id)
    else:
        machine = expected_machine_id or call(target, dict(action="status"))["machine_id"]
        names = {entry["machine_id"]: name for name, entry in inventory().items()}
        claude_credentials.reserve(machine, usage, names)
        status = call(target, payload, expected_machine_id=machine)
    matching = remember(target, status, profile_name=status["profile"])
    readiness = call(target, dict(action="doctor"), expected_machine_id=status["machine_id"])
    return dict(host=matching, installed=status, doctor=readiness)


def enroll(target, *, url, token_file=None, replace_machine=False):
    from . import broker

    if target != "local":
        validate_target(target)
    url = broker.validate_url(url)
    entries = inventory()
    known = next((entry for name, entry in entries.items() if target in
                  (name, entry["target"], entry["machine_id"], *entry.get("aliases", []))), None)
    expected = known["machine_id"] if known and not replace_machine else None
    if expected:
        call(target, dict(action="status"), expected_machine_id=expected)
    invitation = broker.invitation(token_file, target=target)
    deploy(target)
    # Only the invitation crosses SSH stdin. The long-lived credential is
    # created and retained by the selected machine, and never returned here.
    value = call(target, dict(action="enroll", broker=url, invitation=invitation), timeout=180,
                 expected_machine_id=expected)
    value["host"] = remember(target, value["installed"], profile_name=value["installed"]["profile"])
    return value
