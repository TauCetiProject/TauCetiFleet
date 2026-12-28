import contextlib
import hashlib
import io
import json
import os
import tempfile
import unittest
from datetime import UTC, datetime
from unittest.mock import patch

import fleet_test_home  # noqa: F401  # isolates HOME, XDG and systemctl; keep before project imports

from tauceti_fleet import ci_overview, cli, merged, queue_status, remote, store

SCOPE = "a" * 64
NOW = 1797886995.0
WINDOW_EDGE = merged.WINDOW


def iso(at):
    return datetime.fromtimestamp(at, UTC).isoformat().replace("+00:00", "Z")


def sha(n):
    return f"{n:040x}"


class Public:
    """A fake public operations origin: object paths map to JSON documents."""

    def __init__(self):
        self.objects, self.fetched = {}, []

    def put(self, name, value):
        path = f"/v1/operations/objects/{SCOPE}/{hashlib.sha256(name.encode()).hexdigest()}.json"
        self.objects[queue_status.ORIGIN + path] = value
        return dict(url=path)

    def fetch(self, url, timeout=10, **_):
        self.fetched.append(url)
        if url not in self.objects:
            raise OSError("not found")
        return json.loads(json.dumps(self.objects[url]))


def member(n, *, empty=False, removed=False, landed=True):
    return dict(pr=str(n), pr_url=f"https://git.example/pulls/{n}", empty=empty, removed=removed, withdrawn=False,
                landed_at=iso(NOW) if landed and not removed else None)


class Merged(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        env = patch.dict(os.environ, {"TAUCETI_FLEET_CONFIG": root.name})
        env.start()
        self.addCleanup(env.stop)
        self.public = Public()
        fetch = patch.object(ci_overview, "fetch", side_effect=self.public.fetch)
        fetch.start()
        self.addCleanup(fetch.stop)
        self.diffs = {}
        diff = patch.object(merged, "diff_insertions", side_effect=lambda base, tip: self.diffs[(base, tip)])
        self.diff = diff.start()
        self.addCleanup(diff.stop)

    def batch(self, number, state, base, tip, landed_at, members=()):
        value = dict(id=str(number), repository=ci_overview.REPOSITORY, state=state, base=sha(base), tip=sha(tip),
                     landed_at=iso(landed_at) if landed_at else None, size=len(members))
        removed = sum(m["removed"] for m in members)
        page = self.public.put(f"members-{number}", dict(records=list(members)))
        value["detail"] = self.public.put(f"detail-{number}", dict(
            member_details_complete=True, member_pages=[page],
            member_count=len(members) - removed, removed_count=removed))
        self.diffs[(sha(base), sha(tip))] = 100 * number
        return value

    def publish(self, root_batches, shard_batches, shards=4, canonical=None):
        buckets = [[] for _ in range(shards)]
        for b in shard_batches + root_batches:
            buckets[int(b["id"]) % shards].append(b)
        queue = dict(schema="tauceti.operations.queue/v1", scope=dict(repositories=[ci_overview.REPOSITORY]),
                     observed_at=iso(NOW), batches=root_batches, canonical_sha=canonical,
                     batch_shards=[self.public.put(f"shard-{i}", dict(batches=b)) for i, b in enumerate(buckets)])
        return dict(schema="tauceti.operations.manifest/v1", scope=SCOPE,
                    domains=dict(queue=self.public.put("queue", queue)))

    def standard(self, canonical=None):
        """Batch 10 landed before the window; 11 and 13 inside it; 12 was removed; 14 is the head."""
        old = self.batch(10, "landed", 0, 1, NOW - 90000, [member(1)])
        first = self.batch(11, "landed", 1, 2, NOW - 80000,
                           [member(2), member(3), member(4, landed=False, empty=True), member(5, removed=True)])
        removed = self.batch(12, "removed", 2, 2, None)
        second = self.batch(13, "landed", 2, 3, NOW - 100, [member(6), member(7)])
        head = self.batch(14, "head", 3, 4, None, [member(8, landed=False)])
        # The snapshot root lists only recent batches; older ones come from their shard.
        return self.publish([head, second, removed], [first, old], canonical=canonical or sha(3))

    def test_counts_landed_prs_and_lean_insertions_of_the_window(self):
        report = merged.refresh(self.standard(), now=NOW)
        value = report["value"]
        self.assertNotIn("error", report)
        self.assertEqual(value["prs"], 4)  # 2 + 3 in batch 11 (empty and removed excluded), 6 + 7 in 13
        self.assertEqual(value["lean_lines_inserted"], 1100 + 1300)
        self.assertEqual([b["id"] for b in value["batches"]], ["11", "13"])
        self.assertEqual(value["since_tip"], sha(1))
        self.assertIn("rename-aware", value["definitions"]["lean_lines_inserted"])
        with contextlib.redirect_stdout(io.StringIO()) as output:
            merged.display(report, now=NOW, timezone="UTC")
        self.assertEqual(output.getvalue(), "Merged last 24 h: 4 PRs, 2,400 Lean LOC (as of 21:03 UTC)\n")

    def test_warm_refresh_measures_only_new_landings(self):
        manifest = self.standard()
        merged.refresh(manifest, now=NOW)
        self.assertEqual(self.diff.call_count, 2)
        self.public.fetched.clear()
        report = merged.refresh(manifest, now=NOW + 60, force=True)
        self.assertEqual(self.diff.call_count, 2)
        self.assertEqual(report["value"]["prs"], 4)
        self.assertFalse([url for url in self.public.fetched if "members" in url or "detail" in url])

    def test_recent_refresh_is_reused_without_reading_the_snapshot(self):
        manifest = self.standard()
        merged.refresh(manifest, now=NOW)
        self.public.fetched.clear()
        merged.refresh(manifest, now=NOW + 60)
        self.assertEqual(self.public.fetched, [])

    def test_unreachable_source_keeps_the_last_figures_and_says_why(self):
        manifest = self.standard()
        merged.refresh(manifest, now=NOW)
        self.public.objects.clear()
        report = merged.refresh(manifest, now=NOW + 4000)
        self.assertEqual(report["value"]["prs"], 4)
        self.assertIn("OSError", report["error"])
        with contextlib.redirect_stdout(io.StringIO()) as output:
            merged.display(report, now=NOW + 4000, timezone="UTC")
        self.assertIn("STALE; cached; Merged 24 h refresh failed (OSError", output.getvalue())

    def test_never_collected_figures_are_unavailable_with_the_reason(self):
        self.diff.side_effect = OSError("forge down")
        report = merged.refresh(self.standard(), now=NOW)
        with contextlib.redirect_stdout(io.StringIO()) as output:
            merged.display(report, now=NOW)
        self.assertIn("Merged last 24 h: unavailable (Merged 24 h refresh failed (OSError: forge down)",
                      output.getvalue())

    def test_a_gap_in_the_landing_chain_is_an_error_not_an_undercount(self):
        old = self.batch(10, "landed", 0, 1, NOW - 90000, [member(1)])
        # Batch 11's base is not the tip of any earlier landing the snapshot holds.
        inside = self.batch(11, "landed", 5, 6, NOW - 100, [member(2)])
        report = merged.refresh(self.publish([inside], [old]), now=NOW)
        self.assertNotIn("value", report)
        self.assertIn("unbroken chain", report["error"])

    def test_lean_insertions_count_only_added_lean_lines_after_renames(self):
        diff = b"""diff --git a/A.lean b/B/A.lean
similarity index 90%
rename from A.lean
rename to B/A.lean
index 1..2 100644
--- a/A.lean
+++ b/B/A.lean
@@ -1,2 +1,3 @@
 keep
-old
+new
++++ looks like a header but is an added line
diff --git a/README.md b/README.md
--- a/README.md
+++ b/README.md
@@ -1 +1 @@
-was not lean
+not lean
diff --git a/Gone.lean b/Gone.lean
deleted file mode 100644
--- a/Gone.lean
+++ /dev/null
@@ -1 +0,0 @@
-gone
diff --git a/C.lean b/C.lean
new file mode 100644
--- /dev/null
+++ b/C.lean
@@ -0,0 +1,2 @@
+one
+two
diff --git a/Moved.lean b/Elsewhere/Moved.lean
similarity index 100%
rename from Moved.lean
rename to Elsewhere/Moved.lean
"""
        self.assertEqual(merged.lean_insertions(diff.splitlines(keepends=True)), 4)

    def test_a_diff_cut_short_or_not_a_diff_is_an_error(self):
        whole = b"diff --git a/A.lean b/A.lean\n--- a/A.lean\n+++ b/A.lean\n@@ -0,0 +1,2 @@\n+one\n+two\n"
        self.assertEqual(merged.lean_insertions(whole.splitlines(keepends=True)), 2)
        with self.assertRaisesRegex(ValueError, "inside a hunk"):
            merged.lean_insertions(whole.splitlines(keepends=True)[:-1])
        with self.assertRaisesRegex(ValueError, "not a git diff"):
            merged.lean_insertions([b"<html>\n"])

    def test_quoted_patch_paths_still_count_as_lean(self):
        self.assertEqual(merged.patch_path(b'"b/Caf\\303\\251.lean"\n'), "Café.lean".encode())
        self.assertEqual(merged.patch_path(b"b/A.lean\t\n"), b"A.lean")
        self.assertIsNone(merged.patch_path(b"/dev/null\n"))

    def test_a_fork_in_the_landing_chain_is_an_error_not_a_double_count(self):
        old = self.batch(10, "landed", 0, 1, NOW - 90000, [member(1)])
        one = self.batch(11, "landed", 1, 2, NOW - 200, [member(2)])
        other = self.batch(12, "landed", 1, 3, NOW - 100, [member(3)])
        report = merged.refresh(self.publish([other, one], [old]), now=NOW)
        self.assertNotIn("value", report)
        self.assertIn("unbroken chain", report["error"])

    def test_window_ends_at_the_snapshot_and_counts_a_pr_once(self):
        old = self.batch(10, "landed", 0, 1, NOW - WINDOW_EDGE, [member(1)])
        first = self.batch(11, "landed", 1, 2, NOW - 200, [member(2)])
        again = self.batch(12, "landed", 2, 3, NOW, [member(2), member(3)])
        later = self.batch(13, "landed", 3, 4, NOW + 1, [member(4)])
        report = merged.refresh(self.publish([later, again, first], [old]), now=NOW)
        value = report["value"]
        self.assertEqual([b["id"] for b in value["batches"]], ["11", "12"])
        self.assertEqual(value["prs"], 2)
        self.assertEqual(value["since_tip"], sha(1))

    def test_main_ahead_of_the_last_landing_is_noted(self):
        manifest = self.standard(canonical=sha(99))
        report = merged.refresh(manifest, now=NOW)
        self.assertFalse(report["value"]["main_matches_last_landing"])
        with contextlib.redirect_stdout(io.StringIO()) as output:
            merged.display(report, now=NOW)
        self.assertIn("main has commits outside the queue", output.getvalue())

    def test_invalid_cached_figures_do_not_break_status(self):
        for report in ({"value": {"as_of": NOW}}, {"value": "x"}, "x"):
            with contextlib.redirect_stdout(io.StringIO()) as output:
                merged.display(report, now=NOW)
            self.assertIn("unavailable (cached figures are invalid)", output.getvalue())

    def test_missing_snapshot_is_recorded_against_the_last_figures(self):
        merged.refresh(self.standard(), now=NOW)
        report = merged.refresh(None, now=NOW + 400)
        self.assertEqual(report["value"]["prs"], 4)
        self.assertIn("snapshot is unavailable", report["error"])
        self.public.fetched.clear()
        merged.refresh(self.standard(), now=NOW + 420)  # errors retry after a minute, not every call
        self.assertEqual(self.public.fetched, [])

    def test_measured_batches_survive_a_failed_refresh(self):
        manifest = self.standard()
        self.diffs[(sha(2), sha(3))] = OSError("forge down")
        self.diff.side_effect = lambda base, tip: (_ for _ in ()).throw(v) if isinstance(
            v := self.diffs[(base, tip)], Exception) else v
        report = merged.refresh(manifest, now=NOW)
        self.assertNotIn("value", report)
        self.assertEqual(list(report["batches"]), [f"11:{sha(1)}..{sha(2)}"])
        self.diffs[(sha(2), sha(3))] = 1300
        report = merged.refresh(manifest, now=NOW + 120)
        self.assertEqual(report["value"]["lean_lines_inserted"], 2400)
        self.assertEqual(self.diff.call_count, 3)

    def test_status_json_and_text_carry_the_merged_figures(self):
        report = merged.refresh(self.standard(), now=NOW)
        store.atomic(merged.cache_path(), report)
        entries = dict(one=dict(target="one", machine_id="one"))
        with (
            patch.object(remote, "inventory", return_value=entries),
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            cli.main(["status", "--json"], _status_results=dict(one=dict(machine_id="one")))
        figures = json.loads(output.getvalue())["_ci"]["merged_24h"]["value"]
        self.assertEqual((figures["prs"], figures["lean_lines_inserted"]), (4, 2400))
        with (
            patch.object(remote, "inventory", return_value=entries),
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            cli.main(["status", "--timezone", "UTC"], _status_results=dict(one=dict(machine_id="one")))
        self.assertIn("Merged last 24 h: 4 PRs, 2,400 Lean LOC (as of 21:03 UTC", output.getvalue())


if __name__ == "__main__":
    unittest.main()
