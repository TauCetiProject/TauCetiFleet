"""Project-wide merges into TauCeti main over the last 24 hours, from public data only.

PRs are the distinct members of queue batches that landed in the window and carry a landing
receipt, excluding members the queue removed or withdrew. A duplicate PR rejected as empty gets
an empty commit on main but no receipt, so it is not counted. This matches the controller ledger's
``landed_prs``.

Lean lines are insertions in ``*.lean`` files of each landed batch's ``base..tip``, read from
Forgejo's compare diff, which is ``git diff -M --histogram``: rename-aware, so a moved file counts
only its edits. The window's landings must form one unbroken chain from the landing before the
window, so the sum covers main's history across the window; a line inserted and later replaced in
the same window counts each time it lands. Commits pushed to main outside the queue are not
counted, and the report says when main's tip is not the last landing.

A landed batch never changes, so its figures are computed once and cached by batch, commit range
and member detail; a warm refresh reads only the public queue snapshot and a few batch shards.
"""

import fcntl
import http.client
import re
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from concurrent.futures import TimeoutError as FuturesTimeout
from datetime import datetime
from zoneinfo import ZoneInfo

from . import ci_overview, queue_status
from .store import FleetError, atomic, config_dir, read

WINDOW = 86400
# Follow mode refreshes public data every 30 s; landings come every hour or two.
REFRESH_SECONDS = 300
RETRY_SECONDS = 60
# One refresh never holds up status longer than this; measured batches are kept for the next one.
DEADLINE_SECONDS = 30
REQUEST_TIMEOUT = 20
FORGEJO_COMPARE = "https://git.taucetiproject.org/TauCetiProject/TauCeti/compare/{base}...{tip}.diff"
MAX_DIFF_BYTES = 256 * 1024 * 1024
MAX_MEMBER_PAGES = 20
# How far below the newest batch to look for the landing that closes the window's chain.
MAX_LOOKBACK = 400
VERSION = 2
SHA = re.compile(r"[0-9a-f]{40}")
HUNK = re.compile(rb"@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@")
DEFINITION = dict(
    prs="Distinct PRs with a landing receipt on TauCeti main (queue members, not removed or withdrawn)",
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


def patch_path(name):
    """The path in a ``+++`` header, or None for /dev/null; undoes git's quoting of unusual names."""
    name = name.rstrip(b"\r\n").split(b"\t", 1)[0]
    if name.startswith(b'"') and name.endswith(b'"'):
        name = name[1:-1].decode("unicode_escape").encode("latin-1")
    return name[2:] if name.startswith(b"b/") else None


def lean_insertions(lines):
    """Lines added to ``*.lean`` files in a unified git diff, given as an iterable of bytes lines.

    Hunk headers give each hunk's length, so a diff cut short is an error rather than a low count.
    """
    inserted, path, old, new, first = 0, None, 0, 0, True
    for line in lines:
        if first:
            first = False
            if not line.startswith(b"diff --git "):
                raise ValueError("Response is not a git diff")
        if old or new:
            if line.startswith(b"+"):
                new -= 1
                inserted += path is not None and path.endswith(b".lean")
            elif line.startswith(b"-"):
                old -= 1
            elif line.startswith(b" ") or line in (b"\n", b"\r\n"):
                old, new = old - 1, new - 1
            elif not line.startswith(b"\\"):
                raise ValueError("Diff hunk is shorter than its header")
            if old < 0 or new < 0:
                raise ValueError("Diff hunk is longer than its header")
        elif line.startswith(b"diff --git "):
            path = None
        elif line.startswith(b"+++ "):
            path = patch_path(line[4:])
        elif line.startswith(b"@@"):
            match = HUNK.match(line)
            if not match:
                raise ValueError("Invalid diff hunk header")
            old, new = (1 if n is None else int(n) for n in match.groups())
    if old or new:
        raise ValueError("Diff ends inside a hunk")
    return inserted


def diff_insertions(base, tip, *, timeout=REQUEST_TIMEOUT):
    if not SHA.fullmatch(base) or not SHA.fullmatch(tip):
        raise ValueError("Invalid batch commit")
    request = urllib.request.Request(FORGEJO_COMPARE.format(base=base, tip=tip),
                                     headers={"User-Agent": "TauCetiFleetStatus/1.0"})
    opener = urllib.request.build_opener(ci_overview.NoRedirect(),
                                         urllib.request.HTTPSHandler(context=ci_overview.status_ssl_context()))
    with opener.open(request, timeout=timeout) as response:
        if not response.headers.get("Content-Type", "").startswith("text/plain"):
            raise ValueError("Forgejo did not return a plain diff")
        declared = response.headers.get("Content-Length")
        received = 0

        def lines():
            nonlocal received
            for line in response:
                received += len(line)
                if received > MAX_DIFF_BYTES:
                    raise FleetError("Batch diff exceeds limit")
                yield line

        inserted = lean_insertions(lines())
        if declared is not None and int(declared) != received:
            raise ValueError("Batch diff was cut short")
        return inserted


def pr_key(record):
    return f"{record.get('pr_url') or ''}#{queue_status.identity(str(record.get('pr')))}"


def landed_prs(manifest, batch):
    """Keys of one landed batch's members with a landing receipt."""
    detail = ci_overview.fetch(queue_status.object_url(manifest, batch.get("detail")), timeout=REQUEST_TIMEOUT)
    pages = detail.get("member_pages")
    if detail.get("member_details_complete") is not True or not isinstance(pages, list) or len(pages) > MAX_MEMBER_PAGES:
        raise ValueError("Incomplete batch member details")
    records = [r for page in pages
               for r in ci_overview.fetch(queue_status.object_url(manifest, page),
                                          timeout=REQUEST_TIMEOUT).get("records") or []]
    if len(records) != queue_status.count(detail.get("member_count")) + queue_status.count(detail.get("removed_count", 0)):
        raise ValueError("Batch member pages disagree with the member count")
    return sorted({pr_key(r) for r in records
                   if r.get("landed_at") and not (r.get("removed") or r.get("withdrawn"))})


def batch_key(batch):
    return f"{batch['id']}:{batch['base']}..{batch['tip']}"


def landing(original):
    """A landed batch's identity and commit range, or None for any other batch."""
    if original.get("repository") != ci_overview.REPOSITORY or original.get("state") != "landed":
        return None
    if not isinstance(original.get("base"), str) or not SHA.fullmatch(original["base"]) \
            or not isinstance(original.get("tip"), str) or not SHA.fullmatch(original["tip"]):
        raise ValueError("Invalid landed batch commits")
    detail = original.get("detail")
    return dict(id=queue_status.identity(original.get("id")), base=original["base"], tip=original["tip"],
                landed_at=queue_status.timestamp(original.get("landed_at")),
                detail=detail.get("url") if isinstance(detail, dict) else None)


def window_batches(manifest, root, as_of):
    """The window's landed batches, oldest first, with their raw records, and the landing before them.

    The batches must form one chain: the first one's base is the previous landing's tip and each
    later base is the tip before it. A fork, overlap or gap is an error, not a guess.
    """
    shards = root.get("batch_shards")
    if not isinstance(shards, list) or not shards:
        raise ValueError("Queue batch shards are unavailable")
    known = {b.get("id"): b for b in root.get("batches") or [] if isinstance(b, dict)}
    loaded = set()

    def lookup(number):
        index = number % len(shards)
        if str(number) not in known and index not in loaded:
            loaded.add(index)
            shard = ci_overview.fetch(queue_status.object_url(manifest, shards[index]), timeout=REQUEST_TIMEOUT)
            for b in shard.get("batches") or []:
                if isinstance(b, dict) and int(queue_status.identity(b.get("id"))) % len(shards) == index:
                    known.setdefault(b["id"], b)
        return known.get(str(number))

    newest = max((int(queue_status.identity(i)) for i in known), default=None)
    if newest is None:
        raise ValueError("Queue snapshot lists no batches")
    inside, earlier = [], []
    for number in range(newest, max(0, newest - MAX_LOOKBACK), -1):
        original = lookup(number)
        batch = landing(original) if original else None
        if batch is None or batch["landed_at"] > as_of:
            continue
        if batch["landed_at"] > as_of - WINDOW:
            inside.append((batch, original))
            continue
        earlier.append(batch)
        inside.sort(key=lambda item: item[0]["landed_at"])
        # The landing before the window is the latest one seen so far that is older than it.
        before = max(earlier, key=lambda b: b["landed_at"])
        tip = before["tip"]
        for batch, _ in inside:
            if batch["base"] != tip:
                break
            tip = batch["tip"]
        else:
            return inside, before
    raise ValueError("Landed batches of the last 24 hours do not form one unbroken chain")


def measure_all(manifest, missing, figures, deadline):
    """Measure missing batches into ``figures``, within the deadline; the first failure is raised."""
    def measure(batch, original):
        lean = 0 if batch["base"] == batch["tip"] else diff_insertions(batch["base"], batch["tip"])
        return dict(batch, prs=landed_prs(manifest, original), lean_lines_inserted=lean)

    pool = ThreadPoolExecutor(4)
    try:
        futures = {pool.submit(measure, b, o): b for b, o in missing}
        for future in as_completed(futures, timeout=max(0, deadline - time.monotonic())):
            row = future.result()
            figures[batch_key(row)] = row
    except FuturesTimeout:
        raise FleetError(f"Measuring landed batches took over {DEADLINE_SECONDS}s; progress kept") from None
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def summarize(figures, inside, before, as_of, canonical):
    rows = [figures[batch_key(b)] for b, _ in inside]
    last = rows[-1]["tip"] if rows else before["tip"]
    return dict(
        as_of=as_of, window_seconds=WINDOW,
        prs=len({key for r in rows for key in r["prs"]}),
        lean_lines_inserted=sum(r["lean_lines_inserted"] for r in rows),
        batches=[dict(id=r["id"], landed_at=r["landed_at"], prs=len(r["prs"]),
                      lean_lines_inserted=r["lean_lines_inserted"], base=r["base"], tip=r["tip"])
                 for r in rows],
        since_tip=before["tip"], through_tip=last,
        main_tip=canonical, main_matches_last_landing=canonical in (None, last),
        definitions=DEFINITION,
    )


def failed(previous, message, clock):
    return dict(previous, error=message, checked_at=clock)


def collect(manifest, previous, clock):
    figures = previous.get("batches") if previous.get("version") == VERSION else None
    figures = dict(figures) if isinstance(figures, dict) else {}
    deadline = time.monotonic() + DEADLINE_SECONDS
    try:
        if not isinstance(manifest, dict) or "queue" not in manifest.get("domains", {}):
            raise FleetError("Public queue snapshot is unavailable")
        root = ci_overview.fetch(queue_status.object_url(manifest, manifest["domains"]["queue"]),
                                 timeout=REQUEST_TIMEOUT)
        if root.get("schema") != "tauceti.operations.queue/v1" \
                or ci_overview.REPOSITORY not in (root.get("scope") or {}).get("repositories", []):
            raise ValueError("Invalid queue schema or scope")
        as_of = queue_status.timestamp(root.get("observed_at"))
        last = (previous.get("value") or {}).get("as_of")
        if isinstance(last, (int, float)) and as_of < last:
            raise ValueError("Queue snapshot is older than the last figures")
        inside, before = window_batches(manifest, root, as_of)
        missing = [(b, o) for b, o in inside
                   if batch_key(b) not in figures or figures[batch_key(b)].get("detail") != b["detail"]]
        try:
            measure_all(manifest, missing, figures, deadline)
        finally:
            keep = {batch_key(b) for b, _ in inside}
            figures = {k: v for k, v in figures.items() if k in keep}
        canonical = root.get("canonical_sha")
        value = summarize(figures, inside, before, as_of, canonical if isinstance(canonical, str) else None)
        return dict(version=VERSION, value=value, checked_at=clock, batches=figures)
    except (OSError, FleetError, ValueError, KeyError, TypeError, AttributeError,
            http.client.HTTPException) as error:
        report = failed(previous, "Merged 24 h refresh failed (" + type(error).__name__ + ": "
                        + str(error)[:120] + ")", clock)
        if figures:
            report.update(version=VERSION, batches=figures)
        return report


def refresh(manifest, *, now=None, force=False):
    """Recompute the 24 h figures from the public queue snapshot, reusing cached batch figures.

    Only one process refreshes at a time; the others show the cache.
    """
    clock = time.time() if now is None else now
    path = cache_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(path.with_name(path.name + ".lock"), "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return cached()
        previous = cached()
        wait = RETRY_SECONDS if previous.get("error") else REFRESH_SECONDS
        if not force and clock - previous.get("checked_at", 0) < wait:
            return previous
        report = collect(manifest, previous, clock)
        try:
            atomic(path, report)
        except (OSError, ValueError):
            report["error"] = "Merged 24 h cache could not be saved"
        return report


def display(report, *, timezone=queue_status.DEFAULT_TIMEZONE, now=None):
    now = time.time() if now is None else now
    try:
        value = report.get("value") or None
        if value:
            as_of = value["as_of"]
            prs, lean = value["prs"], value["lean_lines_inserted"]
            if type(as_of) not in (int, float) or type(prs) is not int or type(lean) is not int:
                raise TypeError
    except (AttributeError, KeyError, TypeError):
        print("Merged last 24 h: unavailable (cached figures are invalid)")
        return
    if not value:
        reason = report.get("error")
        print("Merged last 24 h: unavailable (" + (reason or "not collected yet") + ")")
        return
    notes = ["as of " + datetime.fromtimestamp(as_of, ZoneInfo(timezone)).strftime("%H:%M %Z")]
    if value.get("main_matches_last_landing") is False:
        notes.append("main has commits outside the queue, not counted")
    if now - as_of > 3600:
        notes.append("STALE")
    if report.get("error"):
        notes.append("cached; " + report["error"])
    print(f"Merged last 24 h: {prs:,} PRs, {lean:,} Lean LOC ({'; '.join(notes)})")
