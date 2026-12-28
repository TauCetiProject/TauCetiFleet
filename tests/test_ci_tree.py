"""The shared CI build tree: leases, collection, publication and its fail-closed checks."""

import gzip
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import fleet_test_home  # noqa: F401  # isolates HOME, XDG and systemctl; keep before project imports

from tauceti_fleet import ci_tree, ci_tree_guest, native_runner, store
from tauceti_fleet.store import FleetError

COMMIT = "c" * 40
INSTANCE = "0123456789abcdef"
OTHER = "fedcba9876543210"
# Pool replaces it in setUp; its tests of the digest itself use this.
KEY_INPUTS_SHA256 = ci_tree.key_inputs_sha256


def stopped(args, **_kwargs):
    return subprocess.CompletedProcess(args, 3, "inactive\n", "")


class Pool(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        environment = patch.dict(os.environ, {"TAUCETI_FLEET_" + key: str(self.root / key)
                                               for key in ("STATE", "CONFIG", "DATA")})
        environment.start()
        self.addCleanup(environment.stop)
        for name in ("entries", "staging", "trash", "leases"):
            (ci_tree.root() / name).mkdir(parents=True)
        self.runs = []

        def fake_run(args, **kwargs):
            self.runs.append([str(a) for a in args])
            return stopped(args)
        runner = patch.object(ci_tree, "run", side_effect=fake_run)
        runner.start()
        self.addCleanup(runner.stop)
        # The fixtures' builder.json records no key inputs: treat that as this install's.
        inputs = patch.object(ci_tree, "key_inputs_sha256", return_value=None)
        inputs.start()
        self.addCleanup(inputs.stop)

    def entry(self, stamp, commit=COMMIT, created_at=None):
        identity = f"{stamp}-{commit[:12]}-{int(stamp[9:15]):08x}"
        path = ci_tree.root() / "entries" / identity
        (path / "lake").mkdir(parents=True)
        store.atomic(path / "ready.json", dict(id=identity, commit=commit, key_digest="d" * 64,
                                               created_at=created_at or time.time()))
        return identity

    def instance(self, name):
        (store.state_dir() / "vms" / name).mkdir(parents=True, exist_ok=True)

    def test_lease_takes_the_newest_entry_and_release_is_idempotent(self):
        self.assertIsNone(ci_tree.lease(INSTANCE))
        older = self.entry("20261125T010000Z")
        newer = self.entry("20261125T020000Z")
        value = ci_tree.lease(INSTANCE)
        self.assertEqual(value["entry"], newer)
        self.assertEqual(Path(value["path"]), ci_tree.root() / "entries" / newer)
        self.assertEqual(ci_tree.leases(newer), [INSTANCE])
        self.assertEqual(ci_tree.lease(INSTANCE)["entry"], newer)
        self.assertEqual(ci_tree.leases(older), [])
        ci_tree.release(INSTANCE)
        ci_tree.release(INSTANCE)
        self.assertEqual(ci_tree.leases(newer), [])
        with self.assertRaises(FleetError):
            ci_tree.lease("../etc")

    def test_collection_keeps_leased_and_newest_two(self):
        oldest = self.entry("20261125T010000Z")
        middle = self.entry("20261125T020000Z")
        self.entry("20261125T030000Z")
        self.entry("20261125T040000Z")
        self.instance(INSTANCE)
        directory = ci_tree.root() / "leases" / oldest
        directory.mkdir()
        (directory / INSTANCE).touch()
        retired = ci_tree.collect()
        self.assertEqual(retired, [middle])
        remaining = {entry for entry, _ in ci_tree.entries()}
        self.assertIn(oldest, remaining)
        self.assertNotIn(middle, remaining)
        self.assertTrue((ci_tree.root() / "trash" / middle).exists())
        self.assertTrue(any("tauceti-ci-tree-remove-" in " ".join(r) for r in self.runs))

    def test_stale_lease_needs_both_directory_and_unit_gone(self):
        oldest = self.entry("20261125T010000Z")
        self.entry("20261125T020000Z")
        self.entry("20261125T030000Z")
        directory = ci_tree.root() / "leases" / oldest
        directory.mkdir()
        (directory / INSTANCE).touch()
        # Directory gone but the unit may still be running: keep the lease and the entry.
        with patch.object(ci_tree, "unit_active", return_value=True):
            ci_tree.collect()
        self.assertTrue((directory / INSTANCE).exists())
        self.assertIn(oldest, {entry for entry, _ in ci_tree.entries()})
        with patch.object(ci_tree, "unit_active", return_value=False):
            ci_tree.collect()
        self.assertNotIn(oldest, {entry for entry, _ in ci_tree.entries()})

    def test_entries_without_a_valid_ready_record_are_retired(self):
        good = self.entry("20261125T010000Z")
        broken = ci_tree.root() / "entries" / "20261125T020000Z-cccccccccccc-00000002"
        (broken / "lake").mkdir(parents=True)
        (ci_tree.root() / "entries" / "not-an-entry").mkdir()
        self.assertEqual([entry for entry, _ in ci_tree.entries()], [good])
        ci_tree.collect()
        self.assertEqual(sorted(p.name for p in (ci_tree.root() / "entries").iterdir()), [good])

    def test_guest_bind_accepts_only_the_leased_entry_path(self):
        identity = self.entry("20261125T010000Z")
        path = ci_tree.root() / "entries" / identity
        self.assertEqual(ci_tree.guest_bind(dict(entry=identity, path=str(path))), path)
        self.assertIsNone(ci_tree.guest_bind(None))
        self.assertIsNone(ci_tree.guest_bind(dict(entry=identity, path="/etc")))
        self.assertIsNone(ci_tree.guest_bind(dict(entry="../x", path=str(path))))
        (path / "ready.json").unlink()
        self.assertIsNone(ci_tree.guest_bind(dict(entry=identity, path=str(path))))

    def test_due_reasons(self):
        config = {ci_tree.SETTING: "on"}
        self.assertEqual(ci_tree.due({}), "disabled")
        with patch.object(ci_tree, "free_bytes", return_value=10**15), patch.object(native_runner, "ready", return_value=True), \
                patch.object(ci_tree, "ask_probe", side_effect=FleetError("offline")):
            self.assertIsNone(ci_tree.due(config))
            store.atomic(ci_tree.root() / "builder.json", dict(last_attempt_at=time.time()))
            self.assertEqual(ci_tree.due(config), "checked recently")
            store.atomic(ci_tree.root() / "builder.json", dict(last_attempt_at=time.time() - 3600, last_outcome="failed"))
            self.assertEqual(ci_tree.due(config), "backing off after a failure")
            store.atomic(ci_tree.root() / "builder.json", dict(unit="u.service"))
            with patch.object(ci_tree, "unit_active", return_value=True):
                self.assertEqual(ci_tree.due(config), "building")
            store.atomic(ci_tree.root() / "builder.json", {})
            self.entry("20261125T010000Z")
            self.assertEqual(ci_tree.due(config), "newest entry is recent")
            for stamp in ("20261125T020000Z", "20261125T030000Z", "20261125T040000Z"):
                self.entry(stamp, created_at=1)
            self.assertEqual(ci_tree.due(config), "entry limit")
        with patch.object(ci_tree, "free_bytes", return_value=10 * 1024**3):
            for path in list((ci_tree.root() / "entries").iterdir()):
                os.rename(path, ci_tree.root() / "trash" / path.name)
            self.assertEqual(ci_tree.due(config), "disk headroom")

    def test_probe_starts_a_build_soon_after_main_moves(self):
        config = {ci_tree.SETTING: "on"}
        other = "e" * 40
        self.entry("20261125T010000Z", created_at=1)
        now = time.time()
        with patch.object(ci_tree, "free_bytes", return_value=10**15), patch.object(native_runner, "ready", return_value=True):
            # The tip is the newest entry's commit: wait, without a full check, for KEY_CHECK_SECONDS.
            store.atomic(ci_tree.root() / "builder.json", dict(last_attempt_at=now - ci_tree.CHECK_SECONDS - 60))
            with patch.object(ci_tree, "ask_probe", return_value=dict(commit=COMMIT, published=True)) as probe:
                self.assertEqual(ci_tree.due(config, now), "checked recently")
                # The answer is cached for PROBE_SECONDS.
                self.assertEqual(ci_tree.due(config, now + 60), "checked recently")
                self.assertEqual(probe.call_count, 1)
            # A new tip whose map is not published (a push outside the queue): the old schedule.
            with patch.object(ci_tree, "ask_probe", return_value=dict(commit=other, published=False)):
                self.assertIsNone(ci_tree.due(config, now + ci_tree.PROBE_SECONDS))
            store.atomic(ci_tree.root() / "builder.json", dict(last_attempt_at=now - 60))
            with patch.object(ci_tree, "ask_probe", return_value=dict(commit=other, published=False)):
                self.assertEqual(ci_tree.due(config, now), "checked recently")
            # Its map is published: build now, well inside CHECK_SECONDS of the last attempt.
            store.atomic(ci_tree.root() / "builder.json", dict(last_attempt_at=now - 60))
            with patch.object(ci_tree, "ask_probe", return_value=dict(commit=other, published=True)):
                self.assertIsNone(ci_tree.due(config, now))
            # A build that found that commit unchanged counts as known.
            store.atomic(ci_tree.root() / "builder.json", dict(
                last_attempt_at=now - 60, last_result=dict(outcome="unchanged", commit=other)))
            with patch.object(ci_tree, "ask_probe", return_value=dict(commit=other, published=True)):
                self.assertEqual(ci_tree.due(config, now), "checked recently")
            # A failed build still backs off, whatever the probe says.
            store.atomic(ci_tree.root() / "builder.json", dict(
                last_attempt_at=now - 60, last_outcome="failed", last_result=dict(outcome="failed", commit=other)))
            with patch.object(ci_tree, "ask_probe", return_value=dict(commit=other, published=True)):
                self.assertEqual(ci_tree.due(config, now), "backing off after a failure")
            # Past KEY_CHECK_SECONDS a full check runs even with nothing new.
            store.atomic(ci_tree.root() / "builder.json", dict(last_attempt_at=now - ci_tree.KEY_CHECK_SECONDS - 60))
            with patch.object(ci_tree, "ask_probe", return_value=dict(commit=COMMIT, published=True)) as probe:
                self.assertIsNone(ci_tree.due(config, now))
                probe.assert_not_called()

    def test_a_fleet_update_to_the_key_inputs_checks_at_once(self):
        config = {ci_tree.SETTING: "on"}
        now = time.time()
        with patch.object(ci_tree, "free_bytes", return_value=10**15), patch.object(native_runner, "ready", return_value=True), \
                patch.object(ci_tree, "ask_probe", return_value=dict(commit=COMMIT, published=True)) as probe, \
                patch.object(ci_tree, "key_inputs_sha256", return_value="a" * 64):
            self.entry("20261125T010000Z")
            store.atomic(ci_tree.root() / "builder.json", dict(last_attempt_at=now - 60, key_inputs_sha256="a" * 64))
            self.assertEqual(ci_tree.due(config, now), "newest entry is recent")
            # A new wrapper or key computation: today's entry misses in every job, so check now,
            # whatever the entry's age and without waiting for KEY_CHECK_SECONDS or for main.
            for state in (dict(last_attempt_at=now - 60, key_inputs_sha256="b" * 64), dict(last_attempt_at=now - 60)):
                store.atomic(ci_tree.root() / "builder.json", state)
                self.assertIsNone(ci_tree.due(config, now))
            probe.assert_not_called()
            # The attempt records the digest, so the next tick waits as before.
            store.atomic(ci_tree.root() / "builder.json", dict(last_attempt_at=now - 60, key_inputs_sha256="a" * 64))
            self.assertEqual(ci_tree.due(config, now), "newest entry is recent")
            # Backoff, a running build, the entry limit and disk headroom still hold.
            store.atomic(ci_tree.root() / "builder.json", dict(last_attempt_at=now - 60, last_outcome="failed"))
            self.assertEqual(ci_tree.due(config, now), "backing off after a failure")
            store.atomic(ci_tree.root() / "builder.json", dict(unit="u.service"))
            with patch.object(ci_tree, "unit_active", return_value=True):
                self.assertEqual(ci_tree.due(config, now), "building")
            store.atomic(ci_tree.root() / "builder.json", {})
            for stamp in ("20261125T020000Z", "20261125T030000Z", "20261125T040000Z"):
                self.entry(stamp, created_at=1)
            self.assertEqual(ci_tree.due(config, now), "entry limit")

    def test_key_inputs_digest_follows_the_wrapper_and_the_key_code(self):
        from tauceti_fleet import lean_pressure
        self.assertEqual(ci_tree.KEY_INPUTS, (lean_pressure, ci_tree_guest))
        files = [self.root / "wrapper.py", self.root / "key.py"]
        for path in files:
            path.write_text("one\n")
        modules = tuple(type("Module", (), dict(__file__=str(path))) for path in files)
        with patch.object(ci_tree, "KEY_INPUTS", modules):
            first = KEY_INPUTS_SHA256()
            files[0].write_text("two\n")
            self.assertNotEqual(KEY_INPUTS_SHA256(), first)
            files[0].write_text("one\n")
            self.assertEqual(KEY_INPUTS_SHA256(), first)
            files[1].write_text("two\n")
            self.assertNotEqual(KEY_INPUTS_SHA256(), first)

    def launching(self):
        """Patches for a real start() whose only outside effects are the recorded commands."""
        image = dict(sha256="f" * 64)
        return (patch.object(native_runner, "image", return_value=image),
                patch.object(native_runner, "properties", return_value=[]),
                patch.object(ci_tree, "key_inputs_sha256", return_value="a" * 64))

    def test_start_records_the_key_inputs_through_launch_and_finish(self):
        config = {ci_tree.SETTING: "on"}
        image, properties, inputs = self.launching()
        with image, properties, inputs:
            unit = ci_tree.start()
            self.assertTrue(any(args[0] == "systemd-run" for args in self.runs))
            state = store.read(ci_tree.root() / "builder.json")
            self.assertEqual((state["unit"], state["key_inputs_sha256"]), (unit, "a" * 64))
            store.atomic(Path(state["directory"]) / "build-result.json", dict(outcome="unchanged", commit=COMMIT))
            with patch.object(ci_tree, "unit_active", return_value=False):
                self.assertEqual(ci_tree.finish(), "unchanged")
            state = store.read(ci_tree.root() / "builder.json")
            self.assertEqual(state["key_inputs_sha256"], "a" * 64)
            # The same install does not check again before KEY_CHECK_SECONDS.
            with patch.object(ci_tree, "free_bytes", return_value=10**15), \
                    patch.object(native_runner, "ready", return_value=True), \
                    patch.object(ci_tree, "ask_probe", return_value=dict(commit=COMMIT, published=True)):
                self.assertEqual(ci_tree.due(config), "checked recently")

    def test_a_failed_setup_backs_off_instead_of_retrying_every_tick(self):
        config = {ci_tree.SETTING: "on"}
        for error in (FleetError("native image manifest unreadable"), OSError("no space")):
            store.atomic(ci_tree.root() / "builder.json", {})
            image, properties, inputs = self.launching()
            with self.subTest(error=error), image as fake_image, properties, inputs:
                fake_image.side_effect = error
                with self.assertRaises(FleetError):
                    ci_tree.start()
                state = store.read(ci_tree.root() / "builder.json")
                self.assertEqual(state["key_inputs_sha256"], "a" * 64)
                self.assertEqual(state["last_outcome"], "failed")
                self.assertIn(str(error), state["last_error"])
                self.assertIsNone(state.get("unit"))
                self.assertEqual(ci_tree.due(config), "backing off after a failure")

    def test_a_launch_timeout_keeps_a_unit_that_may_have_started(self):
        image, properties, inputs = self.launching()
        with image, properties, inputs, patch.object(ci_tree, "run", side_effect=FleetError("timed out")), \
                patch.object(ci_tree, "unit_active", return_value=True):
            with self.assertRaises(FleetError):
                ci_tree.start()
        state = store.read(ci_tree.root() / "builder.json")
        self.assertTrue(state["unit"])
        self.assertNotEqual(state.get("last_outcome"), "failed")
        self.assertTrue(Path(state["bridge"]).is_symlink())

    def test_probe_failure_keeps_the_old_schedule(self):
        config = {ci_tree.SETTING: "on"}
        now = time.time()
        with patch.object(ci_tree, "free_bytes", return_value=10**15), patch.object(native_runner, "ready", return_value=True), \
                patch.object(ci_tree, "ask_probe", side_effect=FleetError("python3 timed out after 30s")):
            store.atomic(ci_tree.root() / "builder.json", dict(last_attempt_at=now - 60))
            self.assertEqual(ci_tree.due(config, now), "checked recently")
            self.assertIn("timed out", store.read(ci_tree.root() / "builder.json")["probe"]["error"])
            store.atomic(ci_tree.root() / "builder.json", dict(last_attempt_at=now - ci_tree.CHECK_SECONDS - 60))
            self.assertIsNone(ci_tree.due(config, now))

    def test_probe_main_asks_for_the_tips_published_map(self):
        import io
        import urllib.error
        tip = "a" * 40
        requests = []

        def fake_request(url, method="GET"):
            requests.append((method, url))
            if url.endswith("/lean-toolchain"):
                return b"leanprover/lean4:v4.37.0-rc1\n"
            if self.published:
                return b""
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, io.BytesIO())

        listed = subprocess.CompletedProcess([], 0, f"{tip}\trefs/heads/main\n", "")
        with patch.object(ci_tree, "run", return_value=listed), patch.object(ci_tree, "_request", side_effect=fake_request):
            self.published = True
            self.assertEqual(ci_tree.probe_main(), (tip, True))
            self.assertEqual(requests[-1], ("HEAD", ci_tree_guest.map_url("leanprover--lean4---v4.37.0-rc1", tip)))
            self.published = False
            self.assertEqual(ci_tree.probe_main(), (tip, False))
        with patch.object(ci_tree, "run", return_value=subprocess.CompletedProcess([], 0, "junk\n", "")):
            with self.assertRaises(FleetError):
                ci_tree.probe_main()

    def test_probe_answer_is_checked_and_its_failures_are_unknown(self):
        now = time.time()
        for answer in (dict(commit="junk", published=True), dict(commit=COMMIT, published="yes"), ["x"]):
            with patch.object(ci_tree, "ask_probe", return_value=answer):
                self.assertIsNone(ci_tree.published_news({}, now))
        with patch.object(ci_tree, "run", return_value=subprocess.CompletedProcess([], 0, "not json", "")):
            self.assertIsNone(ci_tree.published_news({}, now))
        with patch.object(ci_tree, "probe_main", return_value=(COMMIT, True)), \
                patch("sys.argv", ["ci_tree", "probe"]), patch("builtins.print") as printed:
            self.assertEqual(ci_tree.main(), 0)
        self.assertEqual(json.loads(printed.call_args[0][0]), dict(commit=COMMIT, published=True))

    def test_module_children_import_fleet_without_the_controllers_sys_path(self):
        # The controller imports Fleet through a sys.path edit that child interpreters do not
        # inherit; a `python -m tauceti_fleet...` child started from $HOME must still import.
        bare = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        with tempfile.TemporaryDirectory() as elsewhere, patch.dict(os.environ, bare, clear=True):
            probe = [sys.executable, "-c", "import tauceti_fleet.ci_tree"]
            self.assertNotEqual(subprocess.run(probe, cwd=elsewhere, capture_output=True).returncode, 0)
            self.assertEqual(subprocess.run(probe, cwd=elsewhere, capture_output=True,
                                            env=ci_tree.module_env()).returncode, 0)
        with patch.dict(os.environ, {"PYTHONPATH": "/kept"}):
            self.assertEqual(ci_tree.module_env()["PYTHONPATH"].split(os.pathsep)[1:], ["/kept"])
        calls = []
        with patch.object(ci_tree, "run", side_effect=lambda args, **kw: calls.append(kw) or
                          subprocess.CompletedProcess(args, 0, json.dumps(dict(commit=COMMIT, published=True)), "")):
            ci_tree.ask_probe()
        self.assertIn(str(Path(ci_tree.__file__).resolve().parent.parent), calls[0]["env"]["PYTHONPATH"])

    def test_finish_records_the_outcome_and_retires_staging(self):
        directory = ci_tree.root() / "staging" / "20261125T010000Z-00000000"
        directory.mkdir()
        store.atomic(directory / "build-result.json", dict(outcome="published", entry="x", seconds=10))
        bridge = store.state_dir() / "vms" / "ci-tree-x"
        bridge.parent.mkdir(parents=True)
        bridge.symlink_to(directory)
        store.atomic(ci_tree.root() / "builder.json", dict(unit="u.service", directory=str(directory), bridge=str(bridge)))
        with patch.object(ci_tree, "unit_active", return_value=False):
            self.assertEqual(ci_tree.finish(), "published")
        state = store.read(ci_tree.root() / "builder.json")
        self.assertIsNone(state["unit"])
        self.assertEqual(state["last_outcome"], "published")
        self.assertFalse(directory.exists())
        self.assertFalse(bridge.is_symlink())
        self.assertEqual(json.loads((ci_tree.root() / "builds.jsonl").read_text())["entry"], "x")
        self.assertIsNone(ci_tree.finish())

    def test_validate_setting(self):
        ci_tree.validate({})
        ci_tree.validate({ci_tree.SETTING: "off"})
        with self.assertRaises(FleetError):
            ci_tree.validate({ci_tree.SETTING: True})
        for choice in ("all", "even", "odd"):
            ci_tree.validate({ci_tree.SLOTS_SETTING: choice})
        with self.assertRaises(FleetError):
            ci_tree.validate({ci_tree.SLOTS_SETTING: "half"})

    def test_offered_follows_the_setting_the_slot_class_and_the_split(self):
        on = {ci_tree.SETTING: "on", "ci_kinds": ["pr"]}
        self.assertFalse(ci_tree.offered(dict(on, **{ci_tree.SETTING: "off"}, ci_slot=0)))
        self.assertEqual([ci_tree.offered(dict(on, ci_slot=i)) for i in range(4)], [True] * 4)
        even = dict(on, **{ci_tree.SLOTS_SETTING: "even"})
        self.assertEqual([ci_tree.offered(dict(even, ci_slot=i)) for i in range(4)], [True, False, True, False])
        odd = dict(on, **{ci_tree.SLOTS_SETTING: "odd"})
        self.assertEqual([ci_tree.offered(dict(odd, ci_slot=i)) for i in range(4)], [False, True, False, True])
        self.assertTrue(ci_tree.offered(dict(on, ci_kinds=["pr", "staging"], ci_slot=0)))
        for kinds in (["staging"], ["infra"], ["docs"], ["roadmap"], None):
            self.assertFalse(ci_tree.offered(dict(on, ci_kinds=kinds, ci_slot=0)))

    def test_rpc_sets_the_split_without_touching_the_switch(self):
        from tauceti_fleet import host
        store.config_dir().mkdir(parents=True, exist_ok=True)
        store.atomic(store.config_dir() / "host.json", {ci_tree.SETTING: "on"})
        with patch.object(host, "event"):
            result = host.rpc(dict(action="ci-tree", setting=None, slots="even"))
            self.assertEqual(result["slots"], "even")
            self.assertTrue(result["enabled"])
            with self.assertRaises(FleetError):
                host.rpc(dict(action="ci-tree", setting=None, slots="half"))
        self.assertEqual(store.read(store.config_dir() / "host.json")[ci_tree.SLOTS_SETTING], "even")

    def test_cli_refuses_to_switch_on_when_the_host_ignores_the_split(self):
        import io
        from tauceti_fleet import remote
        from tauceti_fleet.cli import main
        entry = dict(target="c5", machine_id="m")
        calls = []

        def old_host(target, payload, **kwargs):
            calls.append(payload)
            return dict(enabled=payload.get("setting") == "on")  # no `slots`: an older revision

        with (patch.object(remote, "inventory", return_value={"c5": entry}), patch.object(remote, "resolve", return_value=entry),
              patch.object(remote, "call", side_effect=old_host), patch("sys.stdout", new=io.StringIO()),
              patch("sys.stderr", new=io.StringIO())):
            main(["ci-tree", "c5", "--on", "--slots", "even", "--json"])
        self.assertEqual(calls, [dict(action="ci-tree", setting=None, slots="even")])

        calls.clear()

        def new_host(target, payload, **kwargs):
            calls.append(payload)
            return dict(enabled=payload.get("setting") == "on", slots="even")

        with (patch.object(remote, "inventory", return_value={"c5": entry}), patch.object(remote, "resolve", return_value=entry),
              patch.object(remote, "call", side_effect=new_host), patch("sys.stdout", new=io.StringIO())):
            self.assertEqual(main(["ci-tree", "c5", "--on", "--slots", "even", "--json"]), 0)
        self.assertEqual(calls, [dict(action="ci-tree", setting=None, slots="even"),
                                 dict(action="ci-tree", setting="on", slots=None)])

    def test_native_cleanup_keeps_the_shared_tree_record(self):
        directory = store.state_dir() / "vms" / INSTANCE
        (directory / "control/telemetry").mkdir(parents=True)
        (directory / "control/telemetry/shared-tree.json").write_text('{"shared_tree": "hit"}\n')
        with patch.object(native_runner, "run", side_effect=stopped), patch.object(native_runner, "remove_root"):
            native_runner.cleanup(dict(directory=str(directory), unit="tauceti-fleet-vm-x.service"))
        kept = store.state_dir() / "native-results" / INSTANCE / "telemetry/shared-tree.json"
        self.assertEqual(json.loads(kept.read_text())["shared_tree"], "hit")

    def test_native_cleanup_releases_the_lease_after_the_unit_stops(self):
        self.entry("20261125T010000Z")
        directory = store.state_dir() / "vms" / INSTANCE
        directory.mkdir(parents=True)
        ci_tree.lease(INSTANCE)
        with patch.object(native_runner, "run", side_effect=lambda args, **kw: subprocess.CompletedProcess(args, 0, "active\n", "")):
            with self.assertRaises(FleetError):
                native_runner.cleanup(dict(directory=str(directory), unit="tauceti-fleet-vm-x.service"))
        self.assertEqual(sum(len(ci_tree.leases(e)) for e, _ in ci_tree.entries()), 1)
        with patch.object(native_runner, "run", side_effect=stopped), patch.object(native_runner, "remove_root"):
            native_runner.cleanup(dict(directory=str(directory), unit="tauceti-fleet-vm-x.service"))
        self.assertEqual(sum(len(ci_tree.leases(e)) for e, _ in ci_tree.entries()), 0)

    def test_stage_records_the_lease(self):
        directory = self.root / "instance"
        directory.mkdir()
        with patch.object(native_runner, "image", return_value=dict(sha256="a" * 64)):
            native_runner.stage(directory, "jit", shared_tree=dict(entry="e", path="/p"))
            self.assertEqual(store.read(directory / "native.json")["shared_tree"]["entry"], "e")
            other = self.root / "other"
            other.mkdir()
            native_runner.stage(other, "jit")
            self.assertNotIn("shared_tree", store.read(other / "native.json"))


    def test_refresh_leases_a_newer_entry_and_keeps_the_first(self):
        older = self.entry("20261125T010000Z")
        first = ci_tree.lease(INSTANCE)
        self.assertIsNone(ci_tree.refresh(INSTANCE, first))
        newer = self.entry("20261125T020000Z")
        self.entry("20261125T030000Z")
        third = self.entry("20261125T040000Z")
        value = ci_tree.refresh(INSTANCE, first)
        self.assertEqual(value["entry"], third)
        # The first entry stays bound beneath the new one until cleanup: both leases hold.
        self.assertEqual(ci_tree.leases(older), [INSTANCE])
        self.assertEqual(ci_tree.leases(third), [INSTANCE])
        self.instance(INSTANCE)
        self.assertEqual(ci_tree.collect(), [newer])
        ci_tree.release(INSTANCE)
        self.assertEqual(ci_tree.leases(older) + ci_tree.leases(third), [])

    def guest(self, shared_tree):
        directory = store.state_dir() / "vms" / INSTANCE
        (directory / "control").mkdir(parents=True)
        store.atomic(directory / "native.json", dict(image={}, **({"shared_tree": shared_tree} if shared_tree else {})))
        return directory

    def test_job_start_binds_the_newest_entry_over_the_guests(self):
        self.entry("20261125T010000Z")
        first = ci_tree.lease(INSTANCE)
        directory = self.guest(first)
        newer = self.entry("20261125T020000Z")
        calls = []
        with patch.object(native_runner, "run", side_effect=lambda args, **kw: calls.append([str(a) for a in args])):
            answer = native_runner.refresh_shared_tree(directory, 4242, "ab" * 8, guest_deadline=time.monotonic() + 3600)
        self.assertEqual([c[:6] for c in calls], [[sys.executable, "-m", "tauceti_fleet.native_runner", "inject", "4242",
                                                    str(ci_tree.root() / "entries" / newer)]])
        self.assertEqual((answer["refreshed"], answer["entry"], answer["previous"]), (True, newer, first["entry"]))
        self.assertEqual(store.read(directory / f"control/shared-tree-lease-{'ab' * 8}.json")["request"], "ab" * 8)
        self.assertEqual(os.stat(directory / f"control/shared-tree-lease-{'ab' * 8}.json").st_mode & 0o777, 0o644)
        native = store.read(directory / "native.json")
        self.assertEqual((native["shared_tree"]["entry"], native["shared_tree_at_start"]["entry"]), (newer, first["entry"]))
        self.assertEqual(ci_tree.leases(newer), [INSTANCE])
        self.assertEqual(ci_tree.leases(first["entry"]), [INSTANCE])
        # Asked again with nothing newer: nothing to bind.
        with patch.object(native_runner, "run") as again:
            answer = native_runner.refresh_shared_tree(directory, 4242, "cd" * 8, guest_deadline=time.monotonic() + 3600)
            again.assert_not_called()
        self.assertEqual((answer["refreshed"], answer["reason"], answer["entry"]), (False, "newest", newer))

    def test_job_start_refresh_needs_a_lease_and_survives_a_failed_bind(self):
        self.entry("20261125T010000Z")
        directory = self.guest(None)
        with patch.object(native_runner, "run") as runner:
            self.assertEqual(native_runner.refresh_shared_tree(directory, 1, "ab" * 8, guest_deadline=time.monotonic() + 3600)["reason"], "not-leased")
            runner.assert_not_called()
        (directory / "native.json").unlink()
        shutil.rmtree(directory)
        first = ci_tree.lease(INSTANCE)
        directory = self.guest(first)
        self.entry("20261125T020000Z")
        with patch.object(native_runner, "run", side_effect=FleetError("python3 exited 1")):
            answer = native_runner.refresh_shared_tree(directory, 1, "ab" * 8, guest_deadline=time.monotonic() + 3600)
        self.assertFalse(answer["refreshed"])
        self.assertIn("python3 exited 1", answer["reason"])
        # The guest still uses its first entry, so the record keeps it.
        self.assertEqual(store.read(directory / "native.json")["shared_tree"], first)

    def test_a_late_refresh_leaves_the_guests_entry_alone(self):
        self.entry("20261125T010000Z")
        first = ci_tree.lease(INSTANCE)
        directory = self.guest(first)
        self.entry("20261125T020000Z")
        with patch.object(native_runner, "run") as runner:
            answer = native_runner.refresh_shared_tree(directory, 1, "ab" * 8, deadline=time.monotonic() - 1, guest_deadline=time.monotonic() + 3600)
            runner.assert_not_called()
        self.assertEqual((answer["refreshed"], answer["reason"]), (False, "late"))
        self.assertEqual(store.read(directory / "native.json")["shared_tree"], first)

    def test_stale_policy_defaults_and_overrides(self):
        self.assertEqual(ci_tree.stale_policy({}), (ci_tree.STALE_JOBS, ci_tree.HOLD_SECONDS))
        self.assertEqual(ci_tree.stale_policy(dict(ci_shared_tree_stale_jobs=0, ci_shared_tree_hold_seconds=0)), (0, 0))
        self.assertEqual(ci_tree.stale_policy(dict(ci_shared_tree_stale_jobs=7, ci_shared_tree_hold_seconds=600.5)),
                         (7, 600.5))
        for bad in (-1, True, "4", 2.5, None):
            self.assertEqual(ci_tree.stale_policy(dict(ci_shared_tree_stale_jobs=bad))[0], ci_tree.STALE_JOBS, bad)
        for bad in (-1, 3601, True, "60", float("nan"), float("inf"), 10**400):
            self.assertEqual(ci_tree.stale_policy(dict(ci_shared_tree_hold_seconds=bad))[1], ci_tree.HOLD_SECONDS, bad)

    def test_building_needs_a_recorded_unit_systemd_reports_active(self):
        self.assertIsNone(ci_tree.building())
        store.atomic(ci_tree.root() / "builder.json", dict(unit="u.service", identity="build-a"))
        with patch.object(ci_tree, "run", return_value=subprocess.CompletedProcess([], 0, "active\n", "")):
            self.assertEqual(ci_tree.building(), "build-a")
        # Stopped, or an inconclusive answer: no build to hold jobs for.
        for code in (3, 1):
            with patch.object(ci_tree, "run", return_value=subprocess.CompletedProcess([], code, "", "")):
                self.assertIsNone(ci_tree.building(), code)

    def test_stale_places_count_running_jobs_and_are_released(self):
        entry = self.entry("20261125T010000Z")
        store.atomic(ci_tree.root() / "builder.json", dict(unit="u.service", identity="build-a"))
        for name in (INSTANCE, OTHER):
            self.instance(name)
        self.assertEqual(ci_tree.take_stale(INSTANCE, "build-a", entry, 1), "taken")
        # Taking again is idempotent for the same guest; another guest finds the place full.
        self.assertEqual(ci_tree.take_stale(INSTANCE, "build-a", entry, 1), "taken")
        self.assertEqual(ci_tree.take_stale(OTHER, "build-a", entry, 1), "full")
        self.assertEqual(ci_tree.take_stale(OTHER, "build-b", entry, 1), "ended")
        self.assertEqual(ci_tree.stale_jobs(), [INSTANCE])
        self.assertEqual(ci_tree.status()["stale_jobs"], 1)
        # Without a limit (a job going on unheld) only the build's end refuses the record.
        self.assertEqual(ci_tree.take_stale(OTHER, "build-a", entry), "taken")
        self.assertEqual(ci_tree.take_stale(OTHER, "build-b", entry), "ended")
        ci_tree.release(OTHER)
        self.assertEqual(ci_tree.stale_jobs(), [INSTANCE])
        # A newer entry: the job should take it, not a stale place.
        self.entry("20261125T020000Z")
        self.assertEqual(ci_tree.take_stale(OTHER, "build-a", entry, 5), "newer")
        # A job whose supervisor recorded its end no longer counts, before cleanup releases it.
        (store.state_dir() / "vms" / INSTANCE / "native-result.json").write_text("{}")
        self.assertEqual(ci_tree.stale_jobs(), [])
        # A guest whose directory is gone does not count either, and collection drops its record.
        shutil.rmtree(store.state_dir() / "vms" / INSTANCE)
        self.assertTrue((ci_tree.root() / "stale" / INSTANCE).exists())
        ci_tree.collect()
        self.assertFalse((ci_tree.root() / "stale" / INSTANCE).exists())
        with self.assertRaises(FleetError):
            ci_tree.take_stale("../x", "build-a", entry, 1)

    def test_an_unchanged_build_forgets_its_stale_records_and_takes_no_more(self):
        entry = self.entry("20261125T010000Z")
        for name in (INSTANCE, OTHER):
            self.instance(name)
        store.atomic(ci_tree.root() / "builder.json", dict(unit="u.service", identity="build-b"))
        ci_tree.take_stale(OTHER, "build-b", entry)
        directory = ci_tree.root() / "staging" / "build-a"
        directory.mkdir()
        store.atomic(directory / "build-result.json", dict(outcome="unchanged", commit=COMMIT))
        store.atomic(ci_tree.root() / "builder.json", dict(unit="u.service", identity="build-a", directory=str(directory)))
        ci_tree.take_stale(INSTANCE, "build-a", entry)
        with patch.object(ci_tree, "unit_active", return_value=False):
            self.assertEqual(ci_tree.finish(), "unchanged")
        self.assertEqual(ci_tree.stale_jobs(), [OTHER])
        # A reservation for the finished build that comes late is refused, not recorded, even
        # the unconditional one of a job going on unheld.
        self.assertEqual(ci_tree.take_stale(INSTANCE, "build-a", entry, 5), "ended")
        self.assertEqual(ci_tree.take_stale(INSTANCE, "build-a", entry), "ended")
        self.assertEqual(ci_tree.stale_jobs(), [OTHER])

    def held_guest(self, acknowledge=True):
        self.entry("20261125T010000Z")
        first = ci_tree.lease(INSTANCE)
        directory = self.guest(first)
        store.atomic(ci_tree.root() / "builder.json", dict(unit="u.service", identity="build-a"))
        # Another guest already runs a job on the stale entry: with limit 1, this one must hold.
        self.instance(OTHER)
        ci_tree.take_stale(OTHER, "build-a", first["entry"])
        store.update_host(ci_shared_tree_stale_jobs=1, ci_shared_tree_hold_seconds=600)
        if acknowledge:
            # The guest's hook acknowledges a hold as soon as it reads it, in events.jsonl.
            self.guest_writes(directory, dict(kind="shared_tree_hold_ack", request="ab" * 8))
        return first, directory

    def guest_writes(self, directory, record):
        with (directory / "control/events.jsonl").open("a") as stream:
            stream.write(json.dumps(record) + "\n")

    def answer_file(self, directory, request):
        return store.read(directory / f"control/shared-tree-lease-{request}.json")

    def clock(self, on_sleep=None):
        """A monotonic clock that the patched sleep advances, so bounds are tested without waiting."""
        now = [1000.0]
        sleeps = []

        def sleep(seconds):
            sleeps.append(seconds)
            now[0] += seconds
            if on_sleep:
                on_sleep(len(sleeps))
        patches = (patch.object(native_runner.time, "sleep", side_effect=sleep),
                   patch.object(native_runner.time, "monotonic", side_effect=lambda: now[0]))
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        return sleeps

    def test_job_start_without_a_build_never_holds(self):
        first, directory = self.held_guest()
        sleeps = self.clock()
        with patch.object(ci_tree, "building", return_value=None):
            answer = native_runner.refresh_shared_tree(directory, 1, "ab" * 8, hold=True, guest_deadline=time.monotonic() + 3600)
        self.assertEqual((answer["refreshed"], answer["reason"], sleeps), (False, "newest", []))
        self.assertEqual(ci_tree.stale_jobs(), [OTHER])

    def test_job_start_takes_a_free_stale_place_without_holding(self):
        first, directory = self.held_guest()
        store.update_host(ci_shared_tree_stale_jobs=2)
        sleeps = self.clock()
        with patch.object(ci_tree, "building", return_value="build-a"):
            answer = native_runner.refresh_shared_tree(directory, 1, "ab" * 8, hold=True, guest_deadline=time.monotonic() + 3600)
        self.assertEqual((answer["refreshed"], answer["reason"], sleeps), (False, "stale-place", []))
        self.assertEqual(sorted(ci_tree.stale_jobs()), sorted([INSTANCE, OTHER]))

    def test_a_later_request_is_never_held(self):
        first, directory = self.held_guest()
        sleeps = self.clock()
        with patch.object(ci_tree, "building", return_value="build-a"):
            answer = native_runner.refresh_shared_tree(directory, 1, "ab" * 8, guest_deadline=time.monotonic() + 3600)
        self.assertEqual((answer["reason"], sleeps), ("newest", []))

    def test_a_held_job_binds_the_entry_once_it_publishes(self):
        first, directory = self.held_guest()
        seen = []

        def publish(count):
            seen.append(self.answer_file(directory, "ab" * 8))
            if count == 2:
                self.newer = self.entry("20261125T020000Z")
        self.clock(publish)
        calls = []
        with patch.object(ci_tree, "building", return_value="build-a"), \
                patch.object(native_runner, "run", side_effect=lambda args, **kw: calls.append((args, kw))):
            answer = native_runner.refresh_shared_tree(directory, 4242, "ab" * 8, hold=True, guest_deadline=time.monotonic() + 3600)
        self.assertTrue(seen[0]["hold"])
        self.assertEqual((seen[0]["stale_jobs"], seen[0]["limit"], seen[0]["build"]), (1, 1, "build-a"))
        self.assertEqual(seen[0]["bind_by_monotonic"], 1600)
        self.assertEqual((answer["refreshed"], answer["entry"]), (True, self.newer))
        self.assertFalse(answer.get("hold"))
        # Bound by the hold's monotonic end, not 20 s after the request.
        self.assertEqual(float(calls[0][0][-1]), 1600)
        self.assertEqual(ci_tree.stale_jobs(), [OTHER])

    def test_an_entry_published_while_taking_a_place_is_bound_not_skipped(self):
        first, directory = self.held_guest()
        store.update_host(ci_shared_tree_stale_jobs=5)
        take = ci_tree.take_stale

        def publish_first(*args, **kwargs):
            if not (ci_tree.root() / "published").exists():
                (ci_tree.root() / "published").touch()
                self.newer = self.entry("20261125T020000Z")
            return take(*args, **kwargs)
        self.clock()
        calls = []
        with patch.object(ci_tree, "building", return_value="build-a"), \
                patch.object(ci_tree, "take_stale", side_effect=publish_first), \
                patch.object(native_runner, "run", side_effect=lambda args, **kw: calls.append(args)):
            answer = native_runner.refresh_shared_tree(directory, 4242, "ab" * 8, hold=True, guest_deadline=time.monotonic() + 3600)
        self.assertEqual((answer["refreshed"], answer["entry"]), (True, self.newer))
        self.assertEqual(ci_tree.stale_jobs(), [OTHER])

    def test_a_held_job_goes_on_when_the_build_ends_without_an_entry(self):
        first, directory = self.held_guest()
        builds = iter(["build-a", None])
        self.clock()
        with patch.object(ci_tree, "building", side_effect=lambda: next(builds)), \
                patch.object(native_runner, "run") as runner:
            answer = native_runner.refresh_shared_tree(directory, 1, "ab" * 8, hold=True, guest_deadline=time.monotonic() + 3600)
            runner.assert_not_called()
        self.assertEqual((answer["refreshed"], answer["reason"], answer["entry"]), (False, "build-ended", first["entry"]))
        self.assertEqual(ci_tree.stale_jobs(), [OTHER])

    def test_a_held_job_takes_a_place_another_job_frees(self):
        first, directory = self.held_guest()
        self.clock(lambda count: ci_tree.release(OTHER) if count == 2 else None)
        with patch.object(ci_tree, "building", return_value="build-a"):
            answer = native_runner.refresh_shared_tree(directory, 1, "ab" * 8, hold=True, guest_deadline=time.monotonic() + 3600)
        self.assertEqual(answer["reason"], "stale-place")
        self.assertEqual(ci_tree.stale_jobs(), [INSTANCE])

    def test_a_hold_is_bounded_and_then_goes_on_as_before(self):
        first, directory = self.held_guest()
        sleeps = self.clock()
        with patch.object(ci_tree, "building", return_value="build-a"), patch.object(native_runner, "run") as runner:
            answer = native_runner.refresh_shared_tree(directory, 1, "ab" * 8, hold=True, guest_deadline=time.monotonic() + 3600)
            runner.assert_not_called()
        self.assertEqual(answer["reason"], "hold-expired")
        self.assertAlmostEqual(sum(sleeps), 600, delta=1)
        self.assertLessEqual(max(sleeps), native_runner.SHARED_TREE_HOLD_POLL)
        # It runs on the stale entry now, so it counts against the limit.
        self.assertEqual(sorted(ci_tree.stale_jobs()), sorted([INSTANCE, OTHER]))

    def test_an_unacknowledged_hold_never_binds(self):
        # The guest stopped waiting before the hold came, or its hook predates holds.
        first, directory = self.held_guest(acknowledge=False)
        sleeps = self.clock(lambda count: self.entry("20261125T020000Z") if count == 3 else None)
        with patch.object(ci_tree, "building", return_value="build-a"), patch.object(native_runner, "run") as runner:
            answer = native_runner.refresh_shared_tree(directory, 1, "ab" * 8, hold=True, guest_deadline=time.monotonic() + 3600)
            runner.assert_not_called()
        self.assertEqual((answer["refreshed"], answer["reason"]), (False, "hold-unacknowledged"))
        self.assertAlmostEqual(sum(sleeps), native_runner.SHARED_TREE_ACK_SECONDS, delta=0.5)
        self.assertEqual(sorted(ci_tree.stale_jobs()), sorted([INSTANCE, OTHER]))

    def test_a_late_request_is_not_held(self):
        first, directory = self.held_guest()
        sleeps = self.clock()
        with patch.object(ci_tree, "building", return_value="build-a"):
            answer = native_runner.refresh_shared_tree(directory, 1, "ab" * 8, deadline=time.monotonic() - 1, hold=True, guest_deadline=time.monotonic() + 3600)
        self.assertEqual((answer["reason"], sleeps), ("late", []))
        self.assertFalse(self.answer_file(directory, "ab" * 8).get("hold"))
        self.assertIn(INSTANCE, ci_tree.stale_jobs())

    def test_the_guests_own_deadline_bounds_the_host(self):
        # A request the supervisor dispatched late: its 20 s are left, but the guest's wait is not.
        self.entry("20261125T010000Z")
        first = ci_tree.lease(INSTANCE)
        directory = self.guest(first)
        self.entry("20261125T020000Z")
        with patch.object(native_runner, "run") as runner:
            answer = native_runner.refresh_shared_tree(directory, 1, "ab" * 8, guest_deadline=time.monotonic() + 1)
            runner.assert_not_called()
        self.assertEqual((answer["refreshed"], answer["reason"]), (False, "late"))
        # Without the guest's deadline (a request the supervisor could not parse one from, or a
        # hook from before deadlines) the host cannot know the guest still waits: no bind, no hold.
        with patch.object(native_runner, "run") as runner, patch.object(ci_tree, "building") as building:
            answer = native_runner.refresh_shared_tree(directory, 1, "cd" * 8, hold=True)
            runner.assert_not_called()
            building.assert_not_called()
        self.assertEqual((answer["refreshed"], answer["reason"]), (False, "no-deadline"))
        answer = native_runner.refresh_shared_tree(directory, 1, "ef" * 8, guest_deadline=float("nan"))
        self.assertEqual((answer["refreshed"], answer["reason"]), (False, "no-deadline"))

    def test_a_bind_is_reported_even_if_its_record_fails(self):
        self.entry("20261125T010000Z")
        first = ci_tree.lease(INSTANCE)
        directory = self.guest(first)
        newer = self.entry("20261125T020000Z")
        written = native_runner.atomic

        def fail_native(path, *args, **kwargs):
            if Path(path).name == "native.json":
                raise OSError("disk full")
            return written(path, *args, **kwargs)
        with patch.object(native_runner, "run"), patch.object(native_runner, "atomic", side_effect=fail_native):
            answer = native_runner.refresh_shared_tree(directory, 1, "ab" * 8, guest_deadline=time.monotonic() + 3600)
        self.assertEqual((answer["refreshed"], answer["entry"]), (True, newer))
        self.assertIn("disk full", answer["record_error"])
        self.assertTrue(self.answer_file(directory, "ab" * 8)["refreshed"])

    def test_collection_forgets_an_unchanged_builds_records_finish_left(self):
        entry = self.entry("20261125T010000Z")
        for name in (INSTANCE, OTHER):
            self.instance(name)
        store.atomic(ci_tree.root() / "builder.json", dict(unit="u.service", identity="build-a"))
        ci_tree.take_stale(INSTANCE, "build-a", entry)
        store.atomic(ci_tree.root() / "builder.json", dict(unit="u.service", identity="build-b"))
        ci_tree.take_stale(OTHER, "build-b", entry)
        # finish() recorded the outcome and stopped before forgetting build-a's records.
        store.atomic(ci_tree.root() / "builder.json", dict(unit=None, identity="build-a", last_outcome="unchanged"))
        ci_tree.collect()
        self.assertEqual(ci_tree.stale_jobs(), [OTHER])

    def test_any_failure_still_answers_the_guest(self):
        first, directory = self.held_guest()
        with patch.object(ci_tree, "building", side_effect=TypeError("unexpected")):
            answer = native_runner.refresh_shared_tree(directory, 1, "ab" * 8, hold=True, guest_deadline=time.monotonic() + 3600)
        self.assertEqual(self.answer_file(directory, "ab" * 8)["reason"], answer["reason"])
        self.assertIn("TypeError", answer["reason"])
        self.assertFalse(answer["refreshed"])

    def test_hold_seconds_zero_turns_holding_off(self):
        first, directory = self.held_guest()
        store.update_host(ci_shared_tree_hold_seconds=0)
        sleeps = self.clock()
        with patch.object(ci_tree, "building", return_value="build-a"):
            answer = native_runner.refresh_shared_tree(directory, 1, "ab" * 8, hold=True, guest_deadline=time.monotonic() + 3600)
        self.assertEqual((answer["reason"], sleeps), ("not-held", []))
        self.assertFalse(self.answer_file(directory, "ab" * 8).get("hold"))
        self.assertIn(INSTANCE, ci_tree.stale_jobs())

    def test_inject_refuses_anything_but_a_pool_entry(self):
        with self.assertRaises(FleetError):
            native_runner.inject(1, "/etc")
        with self.assertRaises(FleetError):
            native_runner.inject(1, str(ci_tree.root() / "entries" / "20261125T010000Z-cccccccccccc-00000001"))


class Inventory(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.tree = self.root / "lake"
        (self.tree / "build/lib").mkdir(parents=True)
        (self.tree / "cache/artifacts").mkdir(parents=True)
        (self.tree / "cache/artifacts/0123456789abcdef.olean").write_bytes(b"olean")
        os.chmod(self.tree / "cache/artifacts/0123456789abcdef.olean", 0o444)
        os.link(self.tree / "cache/artifacts/0123456789abcdef.olean", self.tree / "build/lib/A.olean")
        (self.tree / "build/lib/A.trace").write_text("{}")
        os.chmod(self.tree / "build/lib/A.trace", 0o600)
        (self.tree / "build/lib/link").symlink_to("A.olean")
        for name, value in (("RUNNER_UID", os.getuid()), ("RUNNER_GID", os.getgid())):
            owner = patch.object(ci_tree, name, value)
            owner.start()
            self.addCleanup(owner.stop)

    def check(self):
        return ci_tree.inventory(self.tree, self.root / "inventory.jsonl.gz")

    def test_valid_tree_records_every_file(self):
        summary = self.check()
        self.assertEqual(summary["files"], 8)
        records = [json.loads(line) for line in gzip.open(self.root / "inventory.jsonl.gz", "rt")]
        self.assertEqual({r[0] for r in records} >= {"build/lib/A.olean", "cache/artifacts/0123456789abcdef.olean"}, True)
        olean = next(r for r in records if r[0] == "build/lib/A.olean")
        self.assertEqual(olean[2], 0o444)
        self.assertEqual(olean[7], 2)

    def test_forbidden_modes_types_and_links_fail(self):
        cases = []
        def world_writable():
            os.chmod(self.tree / "build/lib/A.trace", 0o666)
        def setuid():
            os.chmod(self.tree / "build/lib/A.trace", 0o4755)
        def escaping_link():
            (self.tree / "build/lib/escape").symlink_to("../../../etc/passwd")
        def absolute_link():
            (self.tree / "build/lib/absolute").symlink_to("/etc/passwd")
        def chained_escape():
            (self.tree / "a").symlink_to(".")
            (self.tree / "b").symlink_to("a/..")
        def dangling():
            (self.tree / "build/lib/dangling").symlink_to("missing")
        def fifo():
            os.mkfifo(self.tree / "build/lib/pipe")
        def shared_inode():
            os.link(self.tree / "build/lib/A.trace", self.root / "outside")
        cases = [world_writable, setuid, escaping_link, absolute_link, chained_escape, dangling, fifo, shared_inode]
        for case in cases:
            with self.subTest(case.__name__):
                self.setUp()
                case()
                with self.assertRaises(FleetError):
                    self.check()

    def test_foreign_owner_fails(self):
        with patch.object(ci_tree, "RUNNER_UID", os.getuid() + 1):
            with self.assertRaises(FleetError):
                self.check()


class Publish(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        environment = patch.dict(os.environ, {"TAUCETI_FLEET_" + key: str(self.root / key)
                                               for key in ("STATE", "CONFIG", "DATA")})
        environment.start()
        self.addCleanup(environment.stop)
        for name in ("entries", "staging", "trash", "leases"):
            (ci_tree.root() / name).mkdir(parents=True)
        self.directory = ci_tree.root() / "staging" / "20261125T010000Z-00000000"
        (self.directory / "tree/build").mkdir(parents=True)
        (self.directory / "tree/build/A.olean").write_bytes(b"x")
        for name, value in (("RUNNER_UID", os.getuid()), ("RUNNER_GID", os.getgid())):
            owner = patch.object(ci_tree, name, value)
            owner.start()
            self.addCleanup(owner.stop)

        def fake_run(args, **kwargs):
            args = [str(a) for a in args]
            if args[:4] == ["unshare", "--user", "--map-auto", "--map-root-user"] \
                    and args[4:-1] == ["sh", "-c", 'test -e "$1" || test -L "$1"', "sh"]:
                return subprocess.CompletedProcess(args, 0 if os.path.lexists(args[-1]) else 1, "", "")
            if "mv" in args:
                os.rename(args[-2], args[-1])
                return subprocess.CompletedProcess(args, 0, "", "")
            if "inventory" in args:
                try:
                    return subprocess.CompletedProcess(args, 0, json.dumps(ci_tree.inventory(args[-2], args[-1])) + "\n", "")
                except FleetError as error:
                    return subprocess.CompletedProcess(args, 1, f"FleetError: {error}\n", "")
            return stopped(args)
        runner = patch.object(ci_tree, "run", side_effect=fake_run)
        runner.start()
        self.addCleanup(runner.stop)

    def test_publish_renames_a_checked_entry_atomically(self):
        report = dict(ok=True, commit=COMMIT, key=dict(schema=1), key_digest="e" * 64, modules=3)
        result = ci_tree.publish(self.directory, report)
        entries = ci_tree.entries()
        self.assertEqual([entry for entry, _ in entries], [result["entry"]])
        ready = entries[0][1]
        self.assertEqual(ready["commit"], COMMIT)
        self.assertEqual(ready["files"], 2)
        self.assertEqual(ready["verifier"]["modules"], 3)
        self.assertTrue((ci_tree.root() / "entries" / result["entry"] / "lake/build/A.olean").is_file())
        self.assertFalse((self.directory / "entry").exists())

    def stage_toolchain(self, name="leanprover--lean4---v4.36.0"):
        toolchain = self.directory / "tree" / ci_tree.TOOLCHAIN_STAGE / name
        (toolchain / "bin").mkdir(parents=True)
        for executable in ("lean", "lake"):
            (toolchain / "bin" / executable).write_text("#!/bin/sh\n")
            os.chmod(toolchain / "bin" / executable, 0o755)
        return toolchain

    def test_publish_ships_the_verified_toolchain_beside_lake(self):
        self.stage_toolchain()
        report = dict(ok=True, commit=COMMIT, key=dict(schema=1, toolchain="leanprover/lean4:v4.36.0"),
                      key_digest="e" * 64)
        record = dict(pin="leanprover/lean4:v4.36.0", name="leanprover--lean4---v4.36.0", digest="f" * 64)
        result = ci_tree.publish(self.directory, report, record)
        self.assertEqual(result["toolchain"], "leanprover--lean4---v4.36.0")
        entry = ci_tree.root() / "entries" / result["entry"]
        ready = store.read(entry / "ready.json")
        self.assertEqual(ready["toolchain"]["pin"], "leanprover/lean4:v4.36.0")
        self.assertEqual(ready["toolchain"]["digest"], "f" * 64)
        self.assertEqual(ready["toolchain"]["files"], 4)
        self.assertTrue((entry / "toolchain/leanprover--lean4---v4.36.0/bin/lean").is_file())
        self.assertTrue((entry / "toolchain-inventory.jsonl.gz").is_file())
        # lake/ is exactly the verified tree: the copy left it before its inventory.
        self.assertFalse((entry / "lake" / ci_tree.TOOLCHAIN_STAGE).exists())
        self.assertEqual(ready["files"], 2)

    def test_publish_finds_the_copy_in_a_tree_this_account_cannot_search(self):
        # On a host the tree is the guest runner's 0700 directory: this account sees nothing in it.
        self.stage_toolchain()
        tree = self.directory / "tree"
        hidden = lambda path: tree in path.parents
        real_exists, real_is_symlink = Path.exists, Path.is_symlink
        report = dict(ok=True, commit=COMMIT, key=dict(schema=1, toolchain="leanprover/lean4:v4.36.0"),
                      key_digest="e" * 64)
        record = dict(pin="leanprover/lean4:v4.36.0", name="leanprover--lean4---v4.36.0", digest="f" * 64)
        with patch.object(Path, "exists", lambda path, **kw: False if hidden(path) else real_exists(path, **kw)), \
                patch.object(Path, "is_symlink", lambda path: False if hidden(path) else real_is_symlink(path)):
            result = ci_tree.publish(self.directory, report, record)
        entry = ci_tree.root() / "entries" / result["entry"]
        self.assertEqual(result["toolchain"], "leanprover--lean4---v4.36.0")
        self.assertTrue((entry / "toolchain/leanprover--lean4---v4.36.0/bin/lean").is_file())
        self.assertFalse((entry / "lake" / ci_tree.TOOLCHAIN_STAGE).exists())

    def test_a_toolchain_that_fails_its_checks_is_dropped_not_published(self):
        cases = (
            ("leanprover--lean4---v4.36.0", dict(pin="leanprover/lean4:v4.35.0", name="leanprover--lean4---v4.35.0", digest="f" * 64)),
            ("leanprover--lean4---v4.36.0", None),
            ("leanprover--lean4---v4.35.0", dict(pin="leanprover/lean4:v4.36.0", name="leanprover--lean4---v4.36.0", digest="f" * 64)),
            ("leanprover--lean4---v4.36.0", "world-writable"),
        )
        for name, record in cases:
            with self.subTest(name=name, record=record):
                for path in ci_tree.root().joinpath("entries").iterdir():
                    shutil.rmtree(path)
                shutil.rmtree(self.directory, ignore_errors=True)
                (self.directory / "tree/build").mkdir(parents=True)
                (self.directory / "tree/build/A.olean").write_bytes(b"x")
                toolchain = self.stage_toolchain(name)
                if record == "world-writable":
                    os.chmod(toolchain / "bin/lean", 0o777)
                    record = dict(pin="leanprover/lean4:v4.36.0", name=name, digest="f" * 64)
                report = dict(ok=True, commit=COMMIT, key=dict(toolchain="leanprover/lean4:v4.36.0"),
                              key_digest="e" * 64)
                result = ci_tree.publish(self.directory, report, record)
                entry = ci_tree.root() / "entries" / result["entry"]
                self.assertIsNone(result["toolchain"])
                self.assertNotIn("toolchain", store.read(entry / "ready.json"))
                self.assertFalse((entry / "toolchain").exists())
                self.assertFalse((entry / "lake" / ci_tree.TOOLCHAIN_STAGE).exists())

    def test_failed_structure_check_publishes_nothing(self):
        os.chmod(self.directory / "tree/build/A.olean", 0o666)
        with self.assertRaises(FleetError):
            ci_tree.publish(self.directory, dict(ok=True, commit=COMMIT, key_digest="e" * 64))
        self.assertEqual(ci_tree.entries(), [])

    def test_report_without_commit_or_key_is_refused(self):
        for report in (dict(ok=True, key_digest="e" * 64), dict(ok=True, commit=COMMIT), dict(ok=True, commit="x", key_digest="e" * 64)):
            with self.assertRaises(FleetError):
                ci_tree.publish(self.directory, report)
        self.assertEqual(ci_tree.entries(), [])

    def test_build_records_failure_without_publishing(self):
        def serve(directory, offline):
            store.atomic(directory / "control/telemetry/ci-tree-report.json", dict(ok=False, error="2 outputs differ"))
            return 1
        (self.directory / "control/telemetry").mkdir(parents=True)
        with patch.object(native_runner, "serve", side_effect=serve):
            self.assertEqual(ci_tree.build(self.directory, self.directory), 1)
        result = store.read(self.directory / "build-result.json")
        self.assertEqual(result["outcome"], "failed")
        self.assertIn("2 outputs differ", result["error"])
        self.assertEqual(ci_tree.entries(), [])

    def test_build_reports_an_unchanged_commit(self):
        def serve(directory, offline):
            store.atomic(directory / "control/telemetry/ci-tree-report.json", dict(ok=False, unchanged=True, commit=COMMIT))
            return 0
        (self.directory / "control/telemetry").mkdir(parents=True)
        with patch.object(native_runner, "serve", side_effect=serve):
            self.assertEqual(ci_tree.build(self.directory, self.directory), 0)
        self.assertEqual(store.read(self.directory / "build-result.json")["outcome"], "unchanged")


HASH = {}


def fake_hash(paths):
    """A stand-in for Lake's hash: the file's bytes are the hash, for test files only."""
    return {path: Path(path).read_text().strip()[:16] for path in paths}


class GuestVerify(unittest.TestCase):
    """A miniature restored tree: two published root modules, one package module."""

    def module(self, build, stem, seed):
        """Write one module's traced outputs under `build`; return (trace outputs, names)."""
        names = [f"{seed + k:016x}" for k in range(4)]
        outputs = dict(o=[names[0] + ".olean", names[1] + ".olean.server", names[2] + ".olean.private"],
                       i=names[3] + ".ilean", m=True)
        lib = build / "lib/lean"
        lib.mkdir(parents=True, exist_ok=True)
        for name, extension in zip(names, ("olean", "olean.server", "olean.private", "ilean")):
            (lib / f"{stem}.{extension}").write_text(name)
        (lib / f"{stem}.olean.hash").write_text(names[0])
        return outputs, names

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.project = Path(temporary.name) / "pr"
        lake = self.project / ".lake"
        self.lake = lake
        self.rows = {}
        artifacts = lake / "cache/artifacts"
        artifacts.mkdir(parents=True)
        mapping = lake / "cache/outputs/TauCeti"
        mapping.mkdir(parents=True)
        for index, module in enumerate(("A", "B")):
            dep = f"{index + 1:016x}"
            outputs, names = self.module(lake / "build", module, 0x100 * (index + 1))
            archive = f"{index + 0x30:016x}"
            self.rows[dep] = archive + ".ltar"
            for name, extension in zip(names + [archive], ("olean", "olean.server", "olean.private", "ilean", "ltar")):
                (artifacts / f"{name}.{extension}").write_text(name)
            (lake / "build/lib/lean" / f"{module}.trace").write_text(
                json.dumps(dict(schemaVersion="2025-09-10", depHash=dep, outputs=outputs)))
            (mapping / f"{dep}.json").write_text(
                json.dumps(dict(schemaVersion="2026-02-25", data=dict(outputs, l=archive + ".ltar"))))
        (mapping / ("9" * 16 + ".json")).write_text(json.dumps(dict(schemaVersion="2026-02-25", data={})))
        (artifacts / ("8" * 16 + ".olean")).write_text("8" * 16)  # unreferenced history
        revisions = lake / "cache/revisions/TauCeti"
        revisions.mkdir(parents=True)
        map_text = '"2026-03-17"\n' + "".join(json.dumps([dep, archive]) + "\n" for dep, archive in self.rows.items())
        (revisions / f"{COMMIT}.jsonl").write_text(map_text)
        (revisions / ("d" * 40 + ".jsonl")).write_text(map_text)
        self.map = Path(temporary.name) / "map.jsonl"
        self.map.write_text(map_text)
        package = lake / "packages/batteries/.lake/build"
        outputs, _ = self.module(package, "Batteries", 0xa00)
        (package / "lib/lean/Batteries.trace").write_text(
            json.dumps(dict(schemaVersion="2025-09-10", depHash="b" * 16, outputs=outputs)))
        (self.project / "lake-manifest.json").write_text(json.dumps(dict(packages=[dict(name="batteries", rev="r" * 40)])))
        (lake / "tmp").mkdir()
        (lake / "tmp/junk").write_text("x")
        self.heads = {str(self.project): COMMIT, str(lake / "packages/batteries"): "r" * 40}

    def git(self, *args):
        if args[2] == "rev-parse":
            return self.heads[args[1]]
        return ""

    def verify(self):
        return ci_tree_guest.verify(self.project, COMMIT, self.map, "CacheHash.lean", None,
                                    hash_function=fake_hash, git=self.git)

    def test_valid_tree_is_pruned_and_reported(self):
        report = self.verify()
        self.assertTrue(report["ok"])
        self.assertEqual(report["modules"], 2)
        self.assertEqual(report["package_outputs"], 4)
        self.assertEqual(report["removed"]["artifacts"], 1)
        self.assertEqual(report["removed"]["root_mappings"], 1)
        self.assertEqual(report["removed"]["revisions"], 1)
        self.assertFalse((self.lake / "tmp/junk").exists())
        self.assertTrue((self.lake / "tmp").is_dir())
        self.assertFalse((self.lake / "cache/artifacts" / ("8" * 16 + ".olean")).exists())

    def expect_invalid(self, text):
        with self.assertRaises(ci_tree_guest.Invalid) as raised:
            self.verify()
        self.assertIn(text, str(raised.exception))

    def test_tampered_output_fails(self):
        (self.lake / "build/lib/lean/A.olean").write_text("f" * 16)
        self.expect_invalid("differ from their recorded hashes")

    def test_tampered_artifact_fails(self):
        (self.lake / "cache/artifacts" / (f"{0x100:016x}.olean")).write_text("f" * 16)
        self.expect_invalid("differ from their recorded hashes")

    def test_wrong_hash_record_fails(self):
        (self.lake / "build/lib/lean/A.olean.hash").write_text("f" * 16)
        self.expect_invalid("differ from their recorded hashes")

    def test_missing_published_module_fails(self):
        (self.lake / "build/lib/lean/B.trace").unlink()
        self.expect_invalid("published modules are not in the tree")

    def test_locally_built_module_outside_map_is_bounded(self):
        with patch.object(ci_tree_guest, "MAX_UNMAPPED_ROOT", 0):
            trace = self.lake / "build/lib/lean/C.trace"
            trace.write_text(json.dumps(dict(schemaVersion="2025-09-10", depHash="c" * 16, outputs={})))
            self.expect_invalid("not in the published map")

    def test_mapping_naming_another_archive_fails(self):
        dep = next(iter(self.rows))
        path = self.lake / "cache/outputs/TauCeti" / f"{dep}.json"
        data = json.loads(path.read_text())
        data["data"]["l"] = "e" * 16 + ".ltar"
        path.write_text(json.dumps(data))
        self.expect_invalid("archive the published map does not name")

    def test_package_at_wrong_revision_fails(self):
        self.heads[str(self.lake / "packages/batteries")] = "s" * 40
        self.expect_invalid("not at its manifest revision")

    def test_missing_package_output_fails(self):
        (self.lake / "packages/batteries/.lake/build/lib/lean/Batteries.olean").unlink()
        self.expect_invalid("lacks its olean")

    def test_unexpected_artifact_name_fails(self):
        (self.lake / "cache/artifacts/evil.sh").write_text("x")
        self.expect_invalid("unexpected artifact")

    def test_stray_package_output_fails(self):
        (self.lake / "packages/batteries/.lake/build/lib/lean/Untraced.olean").write_text("x" * 16)
        self.expect_invalid("output files no trace names")

    def test_module_outside_the_module_system_has_one_olean(self):
        lib = self.lake / "packages/batteries/.lake/build/lib/lean"
        (lib / "runLinter.olean").write_text("c" * 16)
        (lib / "runLinter.ilean").write_text("d" * 16)
        outputs = dict(o=["c" * 16 + ".olean"], i="d" * 16 + ".ilean", m=False)
        (lib / "runLinter.trace").write_text(json.dumps(dict(schemaVersion="2025-09-10", depHash="e" * 16, outputs=outputs)))
        self.assertTrue(self.verify()["ok"])
        outputs["o"] = ["c" * 16 + ".olean"] * 3
        (lib / "runLinter.trace").write_text(json.dumps(dict(schemaVersion="2025-09-10", depHash="e" * 16, outputs=outputs)))
        self.expect_invalid("oleans")

    def test_unbuilt_package_has_no_state(self):
        manifest = json.loads((self.project / "lake-manifest.json").read_text())
        manifest["packages"].append(dict(name="Cli", rev="q" * 40))
        (self.project / "lake-manifest.json").write_text(json.dumps(manifest))
        (self.lake / "packages/Cli").mkdir()
        self.heads[str(self.lake / "packages/Cli")] = "q" * 40
        self.assertTrue(self.verify()["ok"])

    def test_trace_removed_with_outputs_left_fails(self):
        (self.lake / "packages/batteries/.lake/build/lib/lean/Batteries.trace").unlink()
        self.expect_invalid("output files no trace names")

    def test_malformed_descriptors_fail(self):
        trace = self.lake / "packages/batteries/.lake/build/lib/lean/Batteries.trace"
        for outputs in ({}, dict(o=[]), dict(o=["a" * 16 + ".olean"] * 3, i="b" * 16 + ".ilean", m="yes")):
            with self.subTest(outputs=outputs):
                trace.write_text(json.dumps(dict(schemaVersion="2025-09-10", depHash="b" * 16, outputs=outputs)))
                with self.assertRaises(ci_tree_guest.Invalid):
                    self.verify()
        trace.write_text(json.dumps(dict(schemaVersion="1999-01-01", depHash="b" * 16, outputs={})))
        self.expect_invalid("unknown trace")

    def test_hash_record_in_a_package_or_cache_is_checked(self):
        (self.lake / "packages/batteries/.lake/build/lib/lean/Batteries.ilean.hash").write_text("f" * 16)
        self.expect_invalid("differ from their recorded hashes")
        (self.lake / "packages/batteries/.lake/build/lib/lean/Batteries.ilean.hash").unlink()
        (self.lake / "cache/artifacts" / (f"{0x100:016x}.olean.hash")).write_text("f" * 16)
        self.expect_invalid("unexpected artifact")

    def test_missing_root_build_fails(self):
        shutil.rmtree(self.lake / "build")
        self.expect_invalid("has no build")

    def test_map_without_header_fails(self):
        self.map.write_text(self.map.read_text().split("\n", 1)[1])
        self.expect_invalid("header")

    def test_wrong_commit_fails(self):
        self.heads[str(self.project)] = "d" * 40
        self.expect_invalid("not the entry's commit")

    def test_main_writes_a_failure_report(self):
        report = Path(self.project.parent) / "report.json"
        self.heads[str(self.project)] = "d" * 40
        with patch.object(ci_tree_guest, "run", side_effect=lambda args, cwd=None: self.git(*args[1:])):
            code = ci_tree_guest.main(["verify", "--project", str(self.project), "--commit", COMMIT, "--map", str(self.map),
                                       "--hasher", "x", "--watchdog", "w", "--report", str(report)])
        self.assertEqual(code, 1)
        self.assertFalse(json.loads(report.read_text())["ok"])

    def test_newest_published_walks_first_parents_and_caches_scopes(self):
        commits = ["1" * 40, "2" * 40, "3" * 40]
        calls = []
        def fake_run(args, cwd=None):
            if "rev-list" in args:
                return "\n".join(commits)
            if "rev-parse" in args:
                return "blob"
            if "cat-file" in args:
                calls.append("cat")
                return "leanprover/lean4:v4.37.0-rc1"
            raise AssertionError(args)
        def fetcher(url):
            if "/" + commits[1] in url:
                return b'"2026"\n'
            raise ci_tree_guest.urllib.error.HTTPError(url, 404, "missing", None, None)
        out = Path(self.project.parent) / "map"
        with patch.object(ci_tree_guest, "run", side_effect=fake_run):
            self.assertEqual(ci_tree_guest.newest_published("repo", "main", 10, out, fetcher), commits[1])
        self.assertEqual(calls, ["cat"])
        self.assertIn("leanprover--lean4---v4.37.0-rc1", ci_tree_guest.map_url("leanprover--lean4---v4.37.0-rc1", "x"))
        self.assertEqual(out.read_bytes(), b'"2026"\n')

    def test_toolchain_record_names_an_official_release_copy(self):
        root = Path(self.project.parent) / "copy" / "leanprover--lean4---v4.36.0"
        (root / "bin").mkdir(parents=True)
        for executable in ("lean", "lake"):
            (root / "bin" / executable).write_text("#!/bin/sh\n")
            os.chmod(root / "bin" / executable, 0o755)
        record = ci_tree_guest.toolchain_record(root, "leanprover/lean4:v4.36.0")
        self.assertEqual(record, dict(pin="leanprover/lean4:v4.36.0", name="leanprover--lean4---v4.36.0",
                                      digest=ci_tree_guest.tree_digest(root)))
        for pin in ("leanprover/lean4:v4.35.0", "leanprover/lean4:nightly", "evil/lean4:v4.36.0"):
            with self.subTest(pin=pin), self.assertRaises(ci_tree_guest.Invalid):
                ci_tree_guest.toolchain_record(root, pin)
        os.unlink(root / "bin/lake")
        with self.assertRaises(ci_tree_guest.Invalid):
            ci_tree_guest.toolchain_record(root, "leanprover/lean4:v4.36.0")

    def test_tree_digest_names_links_and_content(self):
        directory = Path(self.project.parent) / "watchdog"
        (directory / "bin").mkdir(parents=True)
        (directory / "bin/lean").write_text("#!/bin/sh\n")
        (directory / "bin/lean-real").symlink_to("/real/lean")
        first = ci_tree_guest.tree_digest(directory)
        (directory / "bin/lean-real").unlink()
        (directory / "bin/lean-real").symlink_to("/other/lean")
        self.assertNotEqual(first, ci_tree_guest.tree_digest(directory))


    def test_an_installed_pressure_wrapper_digests_as_the_prepared_watchdog(self):
        from tauceti_fleet import lean_pressure
        wrapper = Path(lean_pressure.__file__)
        directory = Path(self.project.parent) / "watchdog"
        (directory / "bin").mkdir(parents=True)
        (directory / "bin/lean").write_text("#!/bin/sh\nexec lean-real \"$@\"\n")
        (directory / "bin/lean").chmod(0o755)
        (directory / "bin/lean-real").symlink_to("/real/lean")
        (directory / "lib").symlink_to("/real/lib")
        prepared = ci_tree_guest.watchdog_digest(directory, wrapper)
        # The phase 1 digest of a prepared watchdog is unchanged, so published entries still match.
        self.assertEqual(prepared, ci_tree_guest.tree_digest(directory))
        lean_pressure.install_watchdog(directory / "bin/lean-real")
        self.assertTrue((directory / ".tauceti-lean-ready").exists())
        self.assertNotEqual(ci_tree_guest.tree_digest(directory), prepared)
        self.assertEqual(ci_tree_guest.watchdog_digest(directory, wrapper), prepared)
        # The marker selects the executable the wrapper runs: anything but this watchdog fails.
        marker = (directory / ".tauceti-lean.json").read_text()
        for bad in ('{"lean": "/attacker/lean"}', "not json", '{"lean": "%s", "x": 1}' % (directory / "bin/lean-watchdog")):
            (directory / ".tauceti-lean.json").write_text(bad)
            with self.assertRaises(ci_tree_guest.Invalid):
                ci_tree_guest.watchdog_digest(directory, wrapper)
        (directory / ".tauceti-lean.json").unlink()
        with self.assertRaises(ci_tree_guest.Invalid):
            ci_tree_guest.watchdog_digest(directory, wrapper)
        (directory / ".tauceti-lean.json").write_text(marker)
        self.assertEqual(ci_tree_guest.watchdog_digest(directory, wrapper), prepared)
        # A different prepared watchdog still differs once installed.
        (directory / "bin/lean-watchdog").write_text("#!/bin/sh\nother\n")
        self.assertNotEqual(ci_tree_guest.watchdog_digest(directory, wrapper), prepared)
        # Something other than the wrapper at bin/lean fails rather than digesting.
        (directory / "bin/lean").write_text("#!/bin/sh\nnot the wrapper\n")
        with self.assertRaises(ci_tree_guest.Invalid):
            ci_tree_guest.watchdog_digest(directory, wrapper)

    def test_wrapper_state_without_an_installed_wrapper_fails(self):
        from tauceti_fleet import lean_pressure
        directory = Path(self.project.parent) / "watchdog"
        (directory / "bin").mkdir(parents=True)
        (directory / "bin/lean").write_text("#!/bin/sh\n")
        (directory / ".tauceti-lean-ready").touch()
        with self.assertRaises(ci_tree_guest.Invalid):
            ci_tree_guest.watchdog_digest(directory, Path(lean_pressure.__file__))


if __name__ == "__main__":
    unittest.main()
