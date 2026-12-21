"""Project-wide merges into TauCeti main over the last 24 hours, from public data only.

PRs are members of queue batches that landed in the window, excluding members the queue removed,
withdrew or landed as empty commits (a duplicate PR rejected as empty still gets a commit on main,
but it changes nothing). This matches the controller ledger's ``landed_prs``.

Lean lines are insertions in ``*.lean`` files of each landed batch's ``base..tip``, read from
Forgejo's compare diff, which is ``git diff -M --histogram``: rename-aware, so a moved file counts
only its edits. Landed batches form a chain on main, so the sum covers main's whole history across
the window; a line inserted and later replaced in the same window counts each time it lands.

A landed batch never changes, so its figures are computed once and cached by batch and commit
range; a warm refresh reads only the public queue snapshot.
"""

import re
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from zoneinfo import ZoneInfo

from . import ci_overview, queue_status
from .store import FleetError, atomic, config_dir, read

WINDOW = 86400
# Follow mode refreshes public data every 30 s; landings come every hour or two.
REFRESH_SECONDS = 300
FORGEJO_COMPARE = "https://git.taucetiproject.org/TauCetiProject/TauCeti/compare/{base}...{tip}.diff"
MAX_DIFF_BYTES = 256 * 1024 * 1024
MAX_MEMBER_PAGES = 20
# How far below the newest batch to look for the landing that closes the window's chain.
MAX_LOOKBACK = 400
SHA = re.compile(r"[0-9a-f]{40}")
DEFINITION = dict(
    prs="Distinct PRs whose changes landed on TauCeti main (queue members, not removed, withdrawn or empty)",
    lean_lines_inserted=("Lines inserted in *.lean files on TauCeti main, summed over landed batches "
                         "(rename-aware git diff -M --histogram of each batch's base..tip)"),
)


def cache_path():
    return config_dir() / "status-cache" / "merged-24h.json"


def cached():
    try:
        value = read(cache_path(), {})
    except FleetError:
        return dict(error="Merged 24 h cache is unreadable")
    return value if isinstance(value, dict) else {}


def lean_insertions(lines):
    """Lines added to ``*.lean`` files in a unified git diff, given as an iterable of bytes lines."""
    inserted, path, hunk = 0, None, False
    for line in lines:
        if line.startswith(b"diff --git "):
            path, hunk = None, False
        elif not hunk:
            if line.startswith(b"+++ "):
                name = line[4:].rstrip(b"\r\n")
                path = name[2:] if name.startswith(b"b/") else None
            elif line.startswith(b"@@"):
                hunk = True
        elif line.startswith(b"+") and path is not None and path.endswith(b".lean"):
            inserted += 1
    return inserted


def diff_insertions(base, tip, *, timeout=60):
    if not SHA.fullmatch(base) or not SHA.fullmatch(tip):
        raise ValueError("Invalid batch commit")
    request = urllib.request.Request(FORGEJO_COMPARE.format(base=base, tip=tip),
                                     headers={"User-Agent": "TauCetiFleetStatus/1.0"})
    opener = urllib.request.build_opener(ci_overview.NoRedirect(),
                                         urllib.request.HTTPSHandler(context=ci_overview.status_ssl_context()))
    with opener.open(request, timeout=timeout) as response:
        read_bytes = 0

        def lines():
            nonlocal read_bytes
            for line in response:
                read_bytes += len(line)
                if read_bytes > MAX_DIFF_BYTES:
                    raise FleetError("Batch diff exceeds limit")
                yield line

        return lean_insertions(lines())


def landed_prs(manifest, batch):
    """Members of one landed batch whose changes reached main."""
    detail = ci_overview.fetch(queue_status.object_url(manifest, batch.get("detail")), timeout=5)
    pages = detail.get("member_pages")
    if detail.get("member_details_complete") is not True or not isinstance(pages, list) or len(pages) > MAX_MEMBER_PAGES:
        raise ValueError("Incomplete batch member details")
    records = [r for page in pages
               for r in ci_overview.fetch(queue_status.object_url(manifest, page), timeout=5).get("records") or []]
    if len(records) != queue_status.count(detail.get("member_count")) + queue_status.count(detail.get("removed_count", 0)):
        raise ValueError("Batch member pages disagree with the member count")
    return sum(bool(r.get("landed_at")) and not (r.get("empty") or r.get("removed") or r.get("withdrawn"))
               for r in records)


def batch_key(batch):
    return f"{batch['id']}:{batch['base']}..{batch['tip']}"


def landing(original):
    """A landed batch's identity and commit range, or None for any other batch."""
    if original.get("repository") != ci_overview.REPOSITORY or original.get("state") != "landed":
        return None
    if not isinstance(original.get("base"), str) or not SHA.fullmatch(original["base"]) \
            or not isinstance(original.get("tip"), str) or not SHA.fullmatch(original["tip"]):
        raise ValueError("Invalid landed batch commits")
    return dict(id=queue_status.identity(original.get("id")), base=original["base"], tip=original["tip"],
                landed_at=queue_status.timestamp(original.get("landed_at")))


def window_batches(manifest, root, now):
    """The landed batches of the window and the landing just before it, each with its raw record."""
    shards = root.get("batch_shards")
    if not isinstance(shards, list) or not shards:
        raise ValueError("Queue batch shards are unavailable")
    known = {b.get("id"): b for b in root.get("batches") or [] if isinstance(b, dict)}
    loaded = set()

    def lookup(number):
        index = number % len(shards)
        if str(number) not in known and index not in loaded:
            loaded.add(index)
            shard = ci_overview.fetch(queue_status.object_url(manifest, shards[index]), timeout=5)
            for b in shard.get("batches") or []:
                if isinstance(b, dict) and int(queue_status.identity(b.get("id"))) % len(shards) == index:
                    known.setdefault(b["id"], b)
        return known.get(str(number))

    newest = max((int(queue_status.identity(i)) for i in known), default=None)
    if newest is None:
        raise ValueError("Queue snapshot lists no batches")
    inside, before = [], None
    for number in range(newest, max(0, newest - MAX_LOOKBACK), -1):
        original = lookup(number)
        batch = landing(original) if original else None
        if batch is None:
            continue
        if batch["landed_at"] > now - WINDOW:
            inside.append((batch, original))
            continue
        before = batch
        # Batches land as a chain: each one's base is the previous landing's tip.
        tips = {b["tip"] for b, _ in inside} | {before["tip"]}
        if all(b["base"] in tips for b, _ in inside):
            return inside, before
    raise ValueError("Landed batches of the last 24 hours do not form a complete chain")


def refresh(manifest, *, now=None, force=False):
    """Recompute the 24 h figures from the public queue snapshot, reusing cached batch figures."""
    previous = cached()
    clock = time.time() if now is None else now
    if not force and not previous.get("error") and clock - previous.get("checked_at", 0) < REFRESH_SECONDS:
        return previous
    figures = previous.get("batches") if isinstance(previous.get("batches"), dict) else {}
    try:
        root = ci_overview.fetch(queue_status.object_url(manifest, manifest.get("domains", {}).get("queue")), timeout=5)
        if root.get("schema") != "tauceti.operations.queue/v1" \
                or ci_overview.REPOSITORY not in (root.get("scope") or {}).get("repositories", []):
            raise ValueError("Invalid queue schema or scope")
        as_of = queue_status.timestamp(root.get("observed_at"))
        inside, before = window_batches(manifest, root, as_of)
        missing = [(b, o) for b, o in inside if batch_key(b) not in figures]

        def measure(item):
            batch, original = item
            lean = 0 if batch["base"] == batch["tip"] else diff_insertions(batch["base"], batch["tip"])
            return batch_key(batch), dict(batch, prs=landed_prs(manifest, original), lean_lines_inserted=lean)

        with ThreadPoolExecutor(4) as pool:
            figures = dict(figures, **dict(pool.map(measure, missing)))
        rows = [figures[batch_key(b)] for b, _ in inside]
        value = dict(
            as_of=as_of, window_seconds=WINDOW, prs=sum(r["prs"] for r in rows),
            lean_lines_inserted=sum(r["lean_lines_inserted"] for r in rows),
            batches=[dict(id=r["id"], landed_at=r["landed_at"], prs=r["prs"],
                          lean_lines_inserted=r["lean_lines_inserted"], base=r["base"], tip=r["tip"])
                     for r in sorted(rows, key=lambda r: r["landed_at"])],
            since_tip=before["tip"], definitions=DEFINITION,
        )
        keep = {batch_key(b) for b, _ in inside}
        report = dict(value=value, checked_at=clock, batches={k: v for k, v in figures.items() if k in keep})
    except (OSError, FleetError, ValueError, KeyError, TypeError, AttributeError) as error:
        report = dict(previous, error="Merged 24 h refresh failed (" + type(error).__name__ + ": "
                      + str(error)[:120] + ")", checked_at=clock)
    try:
        atomic(cache_path(), report)
    except (OSError, ValueError):
        report["error"] = "Merged 24 h cache could not be saved"
    return report


def display(report, *, timezone=queue_status.DEFAULT_TIMEZONE, now=None):
    now = time.time() if now is None else now
    value = report.get("value") if isinstance(report, dict) else None
    if not value:
        reason = report.get("error") if isinstance(report, dict) else None
        print("Merged last 24 h: unavailable (" + (reason or "not collected yet") + ")")
        return
    notes = ["as of " + datetime.fromtimestamp(value["as_of"], ZoneInfo(timezone)).strftime("%H:%M %Z")]
    if now - value["as_of"] > 3600:
        notes.append("STALE")
    if report.get("error"):
        notes.append("cached; " + report["error"])
    print(f"Merged last 24 h: {value['prs']:,} PRs, {value['lean_lines_inserted']:,} Lean LOC ({'; '.join(notes)})")
