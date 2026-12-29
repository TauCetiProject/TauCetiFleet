"""Subscription usage as the workers last read it; only their cached responses, never a request."""

import hashlib
import json
import math
import os
import sys
import time
from datetime import datetime
from pathlib import Path

from . import capabilities, claude_credentials, slot_groups
from .store import data_dir, state_dir, worker_data_home

SESSION, WEEK = 5 * 3600.0, 7 * 86400.0
# How long a worker keeps serving its cached reading for the credential it was fetched under.
SERVED = dict(claude=3600.0, codex=600.0)
# Where the worker takes a Claude token from the Keychain first, the login's file does not name the token in use.
KEYCHAIN = sys.platform == "darwin"


def providers(config):
    """Providers whose usage windows the host's workers follow; none under API billing.

    Each slot group's workers run the agent their definitions are written with
    (slot_groups.agents), and an auto worker reads both providers' usage. Claude's
    billing is the account's, the same for every group.
    """
    agents = set(slot_groups.agents(config))
    names = []
    if agents - {"codex"} and config.get("claude_billing") == "subscription":
        names.append("claude")
    if agents - {"claude"}:
        names.append("codex")
    return names


def claude_login(config):
    """The Claude login directory the profile's workers copy; the worker environment may not move it."""
    return Path.home() / ".claude"


USAGE_LOGIN = "TAUCETI_CLAUDE_USAGE_CREDENTIALS"
# Settings in the manager's environment that move the workers' readings, and the file under
# Fleet's state that keeps each as the manager inherited it: status runs without that environment.
LAUNCH_RECORDS = {"TAUCETI_LEGACY_DATA_ROOT": "worker-data-root", "XDG_DATA_HOME": "worker-xdg-data-home",
                  USAGE_LOGIN: "worker-claude-usage-credentials"}


def launch_record(name):
    return state_dir() / LAUNCH_RECORDS[name]


def launched_data_root():
    return launch_record("TAUCETI_LEGACY_DATA_ROOT")


def record_launch_environment(environment=None, names=tuple(LAUNCH_RECORDS)):
    """Keep these LAUNCH_RECORDS settings as the manager inherited them; the readers add the host's worker_env."""
    environment = os.environ if environment is None else environment
    for name in names:
        value = environment.get(name)
        if value:
            launch_record(name).parent.mkdir(parents=True, exist_ok=True)
            launch_record(name).write_text(value + "\n")
        else:
            launch_record(name).unlink(missing_ok=True)


def selected_roots(config):
    """The data root Worker selects for this host's workers (capabilities.worker_data_root), which is
    their per-user root while that holds state and Fleet's holds none.

    The host's worker_env is laid over the manager's environment, which the launcher recorded. A
    manager that has settled the root hands it to its workers, so an XDG_DATA_HOME in worker_env
    moves only workers that settle it themselves; the root under the manager's is listed as well.
    """
    manager = {name: recorded_value(launch_record(name)) or "" for name in ("TAUCETI_LEGACY_DATA_ROOT", "XDG_DATA_HOME")}
    worker = {**manager, **(config.get("worker_env") or {})}
    roots = []
    for environment in (worker, {**worker, "XDG_DATA_HOME": manager["XDG_DATA_HOME"]}):
        try:
            roots.append(capabilities.worker_data_root(environment))
        except OSError:
            continue  # it cannot be located or inspected; the other roots are still read
    return roots


def worker_roots(config):
    # Workers keep state under the shared data root; earlier worker revisions kept it inside the
    # runtime that created it, so such a runtime can still hold the newest reading.
    roots = [worker_data_home() / "root"]
    roots += (data_dir() / "worker-runtimes").glob("*/lib/python*/site-packages/tauceti_worker")
    for root in (*selected_roots(config), recorded_source(launched_data_root())):
        if root and root.is_absolute() and root not in roots:
            roots.append(root)
    return roots


def recorded_value(marker):
    try:
        with marker.open() as stream:
            value = stream.read(4097).strip()
    except (OSError, UnicodeError):
        return None
    return value if value and len(value) <= 4096 else None


def recorded_source(marker):
    value = recorded_value(marker)
    return Path(value) if value and Path(value).is_absolute() else None


def usage_setting(config):
    """TAUCETI_CLAUDE_USAGE_CREDENTIALS as the workers see it, or "" when they read usage with the agents' login.

    Every worker definition names the login the profile transferred to the host
    (claude_credentials.worker_env), and worker_env may not name another beside it.
    Without one, the host's worker_env is laid over the manager's environment,
    which the launcher recorded.
    """
    if transferred := config.get(claude_credentials.USAGE):
        return transferred
    environment = config.get("worker_env") or {}
    raw = environment[USAGE_LOGIN] if USAGE_LOGIN in environment else recorded_value(launch_record(USAGE_LOGIN))
    return raw.strip() if isinstance(raw, str) else ""


def usage_login(raw):
    """The credentials file a usage_setting names, as the worker takes it, or None when it cannot be followed.

    `~` is the login home, a directory stands for its .credentials.json, and links
    are resolved. A relative path depends on the worker's working directory.
    """
    try:
        path = Path.home() / raw[1:].lstrip("/") if raw == "~" or raw.startswith("~/") else Path(raw).expanduser()
    except RuntimeError:
        return None
    if not path.is_absolute():
        return None
    path = Path(os.path.abspath(path))
    try:
        if path.is_dir():
            path /= ".credentials.json"
    except OSError:
        pass
    try:
        return path.resolve()
    except (OSError, RuntimeError):
        return path


def claude_logins(config):
    """Each Claude login the pacer keeps readings beside, with the file whose token names its current reading.

    A usage login (usage_setting) replaces the others: the pacer then reads usage
    with that file alone, on every platform, and keeps its readings beside it; one
    that cannot be followed leaves no login to read. Otherwise claude_login, then
    each login a worker recorded as the source of its isolated copy; a worker
    launched with CLAUDE_CONFIG_DIR in the launcher's environment copies that login
    instead and keeps its Claude usage cache beside it. The file is None where the
    worker reads the Keychain first.
    """
    if setting := usage_setting(config):
        usage = usage_login(setting)
        return {usage.parent: usage} if usage else {}
    markers = [path for root in worker_roots(config) for path in root.glob("state/*/home/.claude/.tauceti-creds-source")]
    markers += (Path.home() / ".tauceti").glob("*/.claude/.tauceti-creds-source")
    logins = dict.fromkeys([claude_login(config), *filter(None, map(recorded_source, markers))])
    return {login: None if KEYCHAIN else login / ".credentials.json" for login in logins}


def reading_files(config, provider):
    """Every place the worker's pacer may have cached this provider's last usage response.

    Codex readings are kept per worker. Claude readings are shared beside the
    login the pacer reads (claude_logins), or under the worker state when that is read-only.
    """
    roots = worker_roots(config)
    if provider == "codex":
        return [path for root in roots for path in root.glob("state/*/cache/quota-codex.json")]
    return [
        *(path for login in claude_logins(config) for path in login.glob(".tauceti-quota/usage/quota-claude-*.json")),
        *(path for root in roots for path in root.glob("state/.quota-usage/*/quota-claude-*.json")),
    ]


def number(value):
    try:
        value = float(value) if type(value) in (int, float) else math.nan
    except OverflowError:
        return None
    return value if math.isfinite(value) else None


def percent(value):
    value = number(value)
    return value if value is not None and value >= 0 else None


def timestamp(value):
    try:
        return datetime.fromisoformat(value).timestamp()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def window(seconds, used, resets_at, now):
    # Past its reset, a figure describes the window that ended.
    if resets_at is not None and resets_at <= now:
        used = None
    return dict(seconds=seconds, used=used, left=None if used is None else max(0.0, 100 - used), resets_at=resets_at)


def claude_window(record, seconds, now):
    if record is None:
        return window(seconds, 0.0, None, now)
    if not isinstance(record, dict):
        return window(seconds, None, None, now)
    raw = record.get("percent", record.get("utilization"))
    used, resets_at = percent(raw), timestamp(record.get("resets_at"))
    # An unopened window has a null usage or reset time and no value for the other.
    if raw is None and record.get("resets_at") is None and record.keys() & {"percent", "utilization", "resets_at"}:
        used = 0.0
    return window(seconds, used, resets_at, now)


def claude_windows(payload, now):
    limits = payload.get("limits")
    limits = [r for r in limits if isinstance(r, dict)] if isinstance(limits, list) else []
    groups = [(r, str(r.get("group") or r.get("kind") or "")) for r in limits]
    # Per-model weekly limits carry a scope and do not gate the worker.
    listed = dict(
        session=[r for r, group in groups if group == "session"],
        weekly=[r for r, group in groups if group.startswith("weekly") and not r.get("scope")],
    )
    result = {}
    for name, key, seconds in (("session", "five_hour", SESSION), ("weekly", "seven_day", WEEK)):
        if listed[name]:
            result[name] = claude_window(listed[name][0], seconds, now)
        elif key in payload:
            result[name] = claude_window(payload[key], seconds, now)
    return result


def codex_windows(payload, fetched_at, now):
    limits = payload.get("rate_limit")
    result = {}
    for key in ("primary_window", "secondary_window"):
        record = limits.get(key) if isinstance(limits, dict) else None
        if not isinstance(record, dict):
            continue
        seconds, after = number(record.get("limit_window_seconds")), number(record.get("reset_after_seconds"))
        # Codex has moved its windows between the two slots; only the length identifies one.
        name = "session" if seconds is not None and seconds <= 86400 else "weekly"
        result[name] = window(seconds, percent(record.get("used_percent")), None if after is None else fetched_at + after, now)
    return result


def credential(fp):
    """A short label for the credential a reading was fetched under; for Claude, the start of the cache file's suffix."""
    return hashlib.sha256(fp.encode()).hexdigest()[:8] if isinstance(fp, str) and fp else None


def active_credential(credentials):
    """The label of the token a Claude credentials file holds now, as the worker's cache names it; None when it cannot tell.

    The worker starts a cache file per access token, so a login's renewed token
    leaves the earlier token's reading behind. Only the label leaves this function.
    """
    if credentials is None:
        return None
    try:
        token = json.loads(credentials.read_text())["claudeAiOauth"]["accessToken"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return credential(hashlib.sha256(token.encode()).hexdigest()[:16]) if isinstance(token, str) and token else None


def claude_entries(config, now):
    """Claude cache entries with those of a login's earlier tokens left out, and the label of each login still to be read under its token.

    A reading kept under the worker state cannot be tied to a login, so it is
    left out only when every login's token is known and none matches it.
    """
    logins = claude_logins(config)
    active = {login: active_credential(credentials) for login, credentials in logins.items()}
    known = set(active.values()) if all(active.values()) else None
    entries, awaiting = [], []
    for login in logins:
        mine = list(filter(None, (cached(path, now) for path in login.glob(".tauceti-quota/usage/quota-claude-*.json"))))
        if active[login] is None:
            entries += mine
            continue
        kept = [entry for entry in mine if entry["credential"] == active[login]]
        entries += kept
        if not kept and any(is_current("claude", entry, now) for entry in mine):
            awaiting.append(active[login])
    for path in (path for root in worker_roots(config) for path in root.glob("state/.quota-usage/*/quota-claude-*.json")):
        entry = cached(path, now)
        if entry and (known is None or entry["credential"] in known):
            entries.append(entry)
    return entries, [label for label in awaiting if label not in {entry["credential"] for entry in entries}]


def cached(path, now):
    try:
        value = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    fetched_at = number(value.get("fetched_at")) if isinstance(value, dict) else None
    if fetched_at is None or fetched_at > now or not isinstance(value.get("payload"), dict):
        return None
    valid_until = number(value.get("valid_until"))
    return dict(fetched_at=fetched_at, payload=value["payload"], credential=credential(value.get("fp")),
                valid_until=valid_until)


def limit_reached(payload):
    """Codex's own verdict that the account is blocked; the worker treats every window as spent while it is set."""
    limits = payload.get("rate_limit")
    return isinstance(limits, dict) and bool(limits.get("limit_reached"))


def exhausted(payload, windows, now):
    """Whether the reading shows a spent window that has not reset, which a worker keeps acting on after the reading expires."""
    reached = limit_reached(payload)
    return any(item["resets_at"] is not None and item["resets_at"] > now and (reached or (item["used"] or 0) >= 100)
               for item in windows.values())


def is_current(provider, entry, now):
    payload, fetched_at = entry["payload"], entry["fetched_at"]
    windows = claude_windows(payload, now) if provider == "claude" else codex_windows(payload, fetched_at, now)
    served = now - fetched_at <= SERVED[provider] and (entry["valid_until"] is None or now < entry["valid_until"])
    return served or exhausted(payload, windows, now)


def readings(config, now=None):
    """The cached readings per provider the host's workers use (providers), as plain data.

    {provider: None before any reading, or {credential, other_credentials, fetched_at,
    windows: {session | weekly: {seconds, used, left, resets_at}}}}, and for Codex
    limit_reached as the response gave it. Times are epoch
    seconds, used and left are percentages; both are None when the response gave no
    usable figure or the window has reset since. A reading is current while a worker
    would still serve it or while a spent window in it has not reset. While more than
    one credential has a current reading, the provider's value is {credentials:
    [reading, ...]}, newest first, since the active one cannot be told from the caches.
    A Claude login whose token was renewed counts once: readings under its earlier
    tokens are left out, and until a worker reads usage under the new token its
    reading is {credential, awaiting_reading: True} with no fetched_at or windows.
    """
    now = time.time() if now is None else now
    result = {}
    for provider in providers(config):
        newest = {}
        if provider == "claude":
            entries, awaiting = claude_entries(config, now)
        else:
            entries, awaiting = filter(None, (cached(path, now) for path in reading_files(config, provider))), []
        for entry in entries:
            if entry["fetched_at"] > newest.get(entry["credential"], {}).get("fetched_at", -math.inf):
                newest[entry["credential"]] = entry
        found = [(True, dict(credential=label, awaiting_reading=True)) for label in awaiting]
        for entry in sorted(newest.values(), key=lambda entry: entry["fetched_at"], reverse=True):
            payload, fetched_at = entry["payload"], entry["fetched_at"]
            windows = claude_windows(payload, now) if provider == "claude" else codex_windows(payload, fetched_at, now)
            reading = dict(credential=entry["credential"], fetched_at=fetched_at, windows=windows)
            if provider == "codex":
                reading["limit_reached"] = limit_reached(payload)
            found.append((is_current(provider, entry, now), reading))
        current = [reading for is_current, reading in found if is_current]
        if len(current) > 1:
            result[provider] = dict(credentials=current)
        elif found:
            result[provider] = dict((current or [found[0][1]])[0], other_credentials=len(found) - 1)
        else:
            result[provider] = None
    return result


def status(config):
    value = readings(config)
    return dict(subscription_usage=value) if value else {}


def span(seconds):
    minutes = max(0, int(seconds)) // 60
    if minutes < 60:
        return f"{minutes}m"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02}m" if hours < 48 else f"{hours // 24}d{hours % 24:02}h"


def windows_text(reading, now):
    if reading.get("awaiting_reading"):
        return "no reading under the current token yet"
    parts = []
    for name, item in sorted(reading["windows"].items(), key=lambda pair: pair[1]["seconds"] or 0):
        seconds, resets_at = item["seconds"], item["resets_at"]
        length = name if not seconds else f"{seconds / 3600:g}h" if seconds <= 86400 else f"{seconds / 86400:g}d"
        if resets_at is not None and resets_at <= now:
            parts.append(f"{length} reset since this reading")
        elif item["left"] is None:
            parts.append(f"{length} unreadable")
        else:
            reset = f", resets in {span(resets_at - now)}" if resets_at is not None else "" if item["used"] else ", no window open"
            parts.append(f"{length} {item['left']:.0f}% left{reset}")
    if reading.get("limit_reached") and any(item["resets_at"] is None or item["resets_at"] > now for item in reading["windows"].values()):
        parts.insert(0, "limit reached")
    return ("; ".join(parts) or "unreadable response") + f" (read {span(now - reading['fetched_at'])} ago)"


def display(value, now=None):
    now = time.time() if now is None else now
    for provider, reading in value.items():
        label = provider.capitalize() + " usage: "
        if not reading:
            print(label + "no reading yet")
        elif "credentials" in reading:
            print(label + f"{len(reading['credentials'])} credentials have current readings; the workers use the active one")
            for each in reading["credentials"]:
                print(f"  credential {each['credential'] or 'unknown'}: " + windows_text(each, now))
        else:
            others = reading.get("other_credentials")
            if others:
                label = f"{provider.capitalize()} usage, credential {reading['credential'] or 'unknown'} ({others} other credential{'s have' if others > 1 else ' has'} an older reading): "
            print(label + windows_text(reading, now))
