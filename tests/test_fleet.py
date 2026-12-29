import io
import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import fleet_test_home  # noqa: F401  # isolates HOME, XDG and systemctl; keep before project imports

from tauceti_fleet import activity, capabilities, host, hostos, pool_activity, remote, report, store, update, vm
from tauceti_fleet import cli
from tauceti_fleet.cli import main

hostos.MACOS = False


class Isolated(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.environ = patch.dict(
            os.environ,
            {
                "TAUCETI_FLEET_CONFIG": str(self.root / "config"),
                "TAUCETI_FLEET_STATE": str(self.root / "state"),
                "TAUCETI_FLEET_DATA": str(self.root / "data"),
            },
        )
        self.environ.start()
        public_activity = patch.object(pool_activity, "refresh", return_value={})
        public_activity.start()
        self.addCleanup(public_activity.stop)

    def tearDown(self):
        self.environ.stop()
        self.temporary.cleanup()

    def test_self_tested_setting_reaches_worker_specs_without_changing_admission(self):
        import tomllib
        original = store.update_host(max_workers=2, workers_enabled=True, ci_enabled=True)
        lease = store.state_dir() / "worker-admission-lease.json"
        store.atomic(lease, dict(expires_at=100))
        for enabled in (True, False):
            with patch.object(host, "require_self_tested_support"):
                result = host.rpc(dict(action="workers", self_tested=enabled))
            actual = store.host_config()
            self.assertEqual(actual, {**original, "self_tested": enabled})
            self.assertEqual(result["self_tested"], enabled)
            self.assertTrue(lease.exists())
            specs = tomllib.loads((store.config_dir() / "workers.toml").read_text())["workers"]
            self.assertEqual(len(specs), 2)
            self.assertTrue(all(spec.get("self_tested", False) == enabled for spec in specs))
        with self.assertRaises(store.FleetError):
            host.rpc(dict(action="workers", self_tested="yes", maximum=0))
        self.assertEqual(store.host_config()["max_workers"], 2)

    def test_unsupported_running_manager_does_not_change_policy_or_admissions(self):
        original = store.update_host(max_workers=2, workers_enabled=True)
        with patch.object(host, "require_self_tested_support", side_effect=store.FleetError("old manager")):
            with self.assertRaisesRegex(store.FleetError, "old manager"):
                host.set_worker_policy(dict(self_tested=True, maximum=0))
        self.assertEqual(store.host_config(), original)

    def test_self_tested_support_checks_the_running_manager(self):
        import socket
        import threading
        from types import SimpleNamespace

        path = store.state_dir() / "worker-runtime/manager.sock"
        path.parent.mkdir(parents=True, exist_ok=True)
        for reply, supported in ((dict(ok=True), False), (dict(ok=True, self_tested=1), True)):
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
                server.bind(str(path))
                server.listen(1)
                def serve(reply=reply):
                    connection, _ = server.accept()
                    with connection:
                        connection.recv(4096)
                        connection.sendall(json.dumps(reply).encode() + b"\n")
                thread = threading.Thread(target=serve)
                thread.start()
                with patch.object(host, "executable", return_value="tauceti"), patch.object(
                    host, "run", return_value=SimpleNamespace(stdout='{"self_tested":1}')
                ):
                    if supported:
                        host.require_self_tested_support()
                    else:
                        with self.assertRaisesRegex(store.FleetError, "running worker manager"):
                            host.require_self_tested_support()
                thread.join(5)
            path.unlink()

    def test_controller_rewrite_keeps_newer_self_tested_policy(self):
        import tomllib
        before = store.update_host(max_workers=2, workers_enabled=True, self_tested=False)
        store.update_host(self_tested=True)
        host.worker_config(before)
        specs = tomllib.loads((store.config_dir() / "workers.toml").read_text())["workers"]
        self.assertTrue(all(s["self_tested"] for s in specs))

    def test_worker_cli_passes_only_explicit_policy_changes(self):
        with (patch.object(remote, "inventory", return_value={"test": dict(target="target", machine_id="m")}),
              patch.object(remote, "resolve", return_value=dict(target="target", machine_id="m")),
              patch.object(remote, "call", return_value={}) as call,
              patch("sys.stdout", new=io.StringIO())):
            for flag, enabled in (("--self-tested", True), ("--no-self-tested", False)):
                self.assertEqual(main(["workers", "test", flag, "--json"]), 0)
                self.assertEqual(call.call_args.args[1], dict(action="workers", self_tested=enabled))
            self.assertEqual(main(["workers", "test", "--max", "4", "--json"]), 0)
            self.assertEqual(call.call_args.args[1], dict(action="workers", maximum=4))
            self.assertEqual(main(["workers", "test", "--swap-gib", "12", "--json"]), 0)
            self.assertEqual(call.call_args.args[1], dict(action="workers", swap_gib=12))

    def test_gradual_forgejo_routing_preserves_admissions_and_other_slots(self):
        import tomllib
        original = store.update_host(max_workers=6, workers_enabled=True, ci_enabled=True)
        lease = store.state_dir() / "admission.json"
        store.atomic(lease, dict(expires_at=12345, workers=["already-admitted"]))
        for count in (1, 3, 6, 0):
            with patch.object(host, "require_source_selection_support"), patch.object(host, "require_forgejo_credential"):
                value = host.set_worker_policy(dict(forgejo_workers=count))
            self.assertEqual(value["forgejo_workers"], count)
            self.assertEqual(store.host_config(), {**original, "forgejo_workers": count})
            self.assertEqual(store.read(lease), dict(expires_at=12345, workers=["already-admitted"]))
            specs = tomllib.loads((store.config_dir() / "workers.toml").read_text())["workers"]
            self.assertEqual(len(specs), 6)
            for index, spec in enumerate(specs):
                if index >= 6 - count:
                    self.assertEqual((spec["github"], spec["forgejo"], spec["new_pr_forge"]),
                                     (False, True, "forgejo"))
                else:
                    self.assertFalse({"github", "forgejo", "new_pr_forge"} & spec.keys())
        with patch.object(host, "require_source_selection_support", side_effect=store.FleetError("old manager")):
            with self.assertRaisesRegex(store.FleetError, "old manager"):
                host.set_worker_policy(dict(forgejo_workers=1, maximum=3))
        self.assertEqual(store.host_config(), {**original, "forgejo_workers": 0})

    def test_maintenance_slots_tend_both_forges_without_authoring(self):
        import tomllib
        original = store.update_host(max_workers=6, workers_enabled=True, ci_enabled=True)
        with patch.object(host, "require_source_selection_support"), patch.object(host, "require_forgejo_credential"):
            host.set_worker_policy(dict(forgejo_workers=6))
            value = host.set_worker_policy(dict(maintenance_workers=2))
        self.assertEqual(value["maintenance_workers"], 2)
        self.assertEqual(store.host_config(), {**original, "forgejo_workers": 6, "maintenance_workers": 2})
        # A controller rewrite from an older snapshot keeps the maintenance slots.
        host.worker_config(original)
        specs = tomllib.loads((store.config_dir() / "workers.toml").read_text())["workers"]
        self.assertEqual(len(specs), 6)
        for spec in specs[:2]:
            self.assertEqual((spec["github"], spec["forgejo"], spec["new_pr_forge"]), (True, True, "forgejo"))
            self.assertEqual(spec["only"], list(host.MAINTENANCE_STAGES))
            self.assertFalse({"roadmap", "overlap-fix", "overlap-scan"} & set(spec["only"]))
            self.assertIn("progress", spec["only"])
        for spec in specs[2:]:
            self.assertEqual((spec["github"], spec["forgejo"], spec["new_pr_forge"]), (False, True, "forgejo"))
            self.assertNotIn("only", spec)
        for count in (True, -1, 4097, "1", 7):
            with self.assertRaises(store.FleetError):
                host.set_worker_policy(dict(maintenance_workers=count))
        with self.assertRaisesRegex(store.FleetError, "Maintenance"):
            host.set_worker_policy(dict(maximum=1, forgejo_workers=1))
        with patch.object(host, "require_source_selection_support"), patch.object(host, "require_forgejo_credential"):
            host.set_worker_policy(dict(maintenance_workers=0))
        specs = tomllib.loads((store.config_dir() / "workers.toml").read_text())["workers"]
        self.assertFalse(any("only" in spec or spec["github"] for spec in specs))

    def test_github_first_slots_are_the_lowest_maintenance_slots(self):
        import tomllib
        original = store.update_host(max_workers=6, workers_enabled=True, ci_enabled=True)
        with (patch.object(host, "require_source_selection_support"), patch.object(host, "require_forgejo_credential"),
              patch.object(host, "require_worker_support") as support):
            host.set_worker_policy(dict(maintenance_workers=4))
            with self.assertRaisesRegex(store.FleetError, "exceeds the maintenance"):
                host.set_worker_policy(dict(github_first_workers=5))
            value = host.set_worker_policy(dict(github_first_workers=2))
            support.assert_called_with("prefer_forge", "--github-first-workers")
            # Lowering maintenance below the GitHub-first slots would leave a preference on a
            # GitHub-only roadmap slot; the operator lowers both together.
            with self.assertRaisesRegex(store.FleetError, "exceeds the maintenance"):
                host.set_worker_policy(dict(maintenance_workers=1))
        self.assertEqual(value["github_first_workers"], 2)
        # The commit rechecks under the host.json lock: a maintenance count lowered by a concurrent
        # command after the early check still refuses the preference.
        real_update = store.update_host
        def lowered_meanwhile(**changes):
            real_update(maintenance_workers=1)
            return real_update(**changes)
        with (patch.object(host, "require_worker_support"),
              patch.object(host, "update_host", side_effect=lowered_meanwhile)):
            with self.assertRaisesRegex(store.FleetError, "exceeds the maintenance"):
                host.set_worker_policy(dict(github_first_workers=3))
        self.assertEqual(store.host_config()["github_first_workers"], 2)
        real_update(maintenance_workers=4)
        # A controller rewrite from an older snapshot keeps the preference.
        host.worker_config(original)
        specs = tomllib.loads((store.config_dir() / "workers.toml").read_text())["workers"]
        self.assertEqual([spec.get("prefer_forge") for spec in specs], ["github", "github", None, None, None, None])
        self.assertTrue(all(spec["github"] and spec["forgejo"] for spec in specs[:4]))
        for count in (True, -1, 4097, "1"):
            with self.assertRaises(store.FleetError):
                host.set_worker_policy(dict(github_first_workers=count))
        host.set_worker_policy(dict(github_first_workers=0))
        specs = tomllib.loads((store.config_dir() / "workers.toml").read_text())["workers"]
        self.assertFalse(any("prefer_forge" in spec for spec in specs))
        with (patch.object(remote, "inventory", return_value={}),
              patch.object(remote, "resolve", return_value=dict(target="target", machine_id="m")),
              patch.object(remote, "call", return_value={}) as call,
              patch("sys.stdout", new=io.StringIO())):
            self.assertEqual(main(["workers", "test", "--github-first-workers", "15", "--json"]), 0)
            self.assertEqual(call.call_args.args[1], dict(action="workers", github_first_workers=15))

    def test_review_first_slots_follow_the_github_first_slots(self):
        import tomllib
        original = store.update_host(max_workers=7, workers_enabled=True, ci_enabled=True)
        with (patch.object(host, "require_source_selection_support"), patch.object(host, "require_forgejo_credential"),
              patch.object(host, "require_worker_support") as support):
            host.set_worker_policy(dict(maintenance_workers=5))
            host.set_worker_policy(dict(github_first_workers=2))
            with self.assertRaisesRegex(store.FleetError, "together exceed the maintenance"):
                host.set_worker_policy(dict(review_first_workers=4))
            value = host.set_worker_policy(dict(review_first_workers=2))
            support.assert_called_with("review_first", "--review-first-workers")
            with self.assertRaisesRegex(store.FleetError, "together exceed the maintenance"):
                host.set_worker_policy(dict(maintenance_workers=3))
            with self.assertRaisesRegex(store.FleetError, "together exceed the maintenance"):
                host.set_worker_policy(dict(github_first_workers=4))
        self.assertEqual(value["review_first_workers"], 2)
        # The commit rechecks under the host.json lock.
        real_update = store.update_host
        def lowered_meanwhile(**changes):
            real_update(maintenance_workers=4)
            return real_update(**changes)
        with (patch.object(host, "require_worker_support"),
              patch.object(host, "update_host", side_effect=lowered_meanwhile)):
            with self.assertRaisesRegex(store.FleetError, "together exceed the maintenance"):
                host.set_worker_policy(dict(review_first_workers=3))
        self.assertEqual(store.host_config()["review_first_workers"], 2)
        real_update(maintenance_workers=5)
        # A controller rewrite from an older snapshot keeps the reserve.
        host.worker_config(original)
        specs = tomllib.loads((store.config_dir() / "workers.toml").read_text())["workers"]
        self.assertEqual([spec.get("prefer_forge") for spec in specs], ["github", "github"] + [None] * 5)
        self.assertEqual([spec.get("review_first", False) for spec in specs],
                         [False, False, True, True, False, False, False])
        self.assertTrue(all(spec["github"] and spec["forgejo"] for spec in specs[:5]))
        for count in (True, -1, 4097, "1"):
            with self.assertRaises(store.FleetError):
                host.set_worker_policy(dict(review_first_workers=count))
        host.set_worker_policy(dict(review_first_workers=0))
        specs = tomllib.loads((store.config_dir() / "workers.toml").read_text())["workers"]
        self.assertFalse(any("review_first" in spec for spec in specs))
        with (patch.object(remote, "inventory", return_value={}),
              patch.object(remote, "resolve", return_value=dict(target="target", machine_id="m")),
              patch.object(remote, "call", return_value={}) as call,
              patch("sys.stdout", new=io.StringIO())):
            self.assertEqual(main(["workers", "test", "--review-first-workers", "5", "--json"]), 0)
            self.assertEqual(call.call_args.args[1], dict(action="workers", review_first_workers=5))

    def test_forgejo_first_slots_follow_the_review_first_slots(self):
        import tomllib
        original = store.update_host(max_workers=8, workers_enabled=True, ci_enabled=True)
        with (patch.object(host, "require_source_selection_support"), patch.object(host, "require_forgejo_credential"),
              patch.object(host, "require_worker_support") as support):
            host.set_worker_policy(dict(maintenance_workers=2, both_forge_workers=4))
            host.set_worker_policy(dict(github_first_workers=2, review_first_workers=1))
            with self.assertRaisesRegex(store.FleetError, "Forgejo-first worker counts together exceed the maintenance"):
                host.set_worker_policy(dict(forgejo_first_workers=4))
            value = host.set_worker_policy(dict(forgejo_first_workers=3))
            support.assert_called_with("prefer_forge", "--forgejo-first-workers")
            # Lowering the both-forge count or raising another preference would make the slots overlap.
            for changes in (dict(both_forge_workers=3), dict(github_first_workers=3), dict(review_first_workers=2)):
                with self.assertRaisesRegex(store.FleetError, "together exceed the maintenance"):
                    host.set_worker_policy(changes)
        self.assertEqual(value["forgejo_first_workers"], 3)
        # The commit rechecks under the host.json lock: a both-forge count lowered by a concurrent
        # command after the early check still refuses the preference.
        real_update = store.update_host
        def lowered_meanwhile(**changes):
            real_update(both_forge_workers=3)
            return real_update(**changes)
        with (patch.object(host, "require_worker_support"),
              patch.object(host, "update_host", side_effect=lowered_meanwhile)):
            with self.assertRaisesRegex(store.FleetError, "Forgejo-first worker counts together exceed"):
                host.set_worker_policy(dict(forgejo_first_workers=3))
        self.assertEqual(store.host_config()["forgejo_first_workers"], 3)
        real_update(both_forge_workers=4)
        # A controller rewrite from an older snapshot keeps the preferences, in disjoint slots.
        host.worker_config(original)
        specs = tomllib.loads((store.config_dir() / "workers.toml").read_text())["workers"]
        self.assertEqual([spec.get("prefer_forge") for spec in specs],
                         ["github", "github", None, "forgejo", "forgejo", "forgejo", None, None])
        self.assertEqual([spec.get("review_first", False) for spec in specs], [False, False, True] + [False] * 5)
        self.assertTrue(all(spec["github"] and spec["forgejo"] for spec in specs[:6]))
        for count in (True, -1, 4097, "1"):
            with self.assertRaises(store.FleetError):
                host.set_worker_policy(dict(forgejo_first_workers=count))
        host.set_worker_policy(dict(forgejo_first_workers=0))
        specs = tomllib.loads((store.config_dir() / "workers.toml").read_text())["workers"]
        self.assertEqual([spec.get("prefer_forge") for spec in specs], ["github", "github"] + [None] * 6)
        with (patch.object(remote, "inventory", return_value={}),
              patch.object(remote, "resolve", return_value=dict(target="target", machine_id="m")),
              patch.object(remote, "call", return_value={}) as call,
              patch("sys.stdout", new=io.StringIO())):
            self.assertEqual(main(["workers", "test", "--forgejo-first-workers", "20", "--json"]), 0)
            self.assertEqual(call.call_args.args[1], dict(action="workers", forgejo_first_workers=20))

    def test_both_forge_slots_author_on_forgejo_after_the_maintenance_slots(self):
        import tomllib
        original = store.update_host(max_workers=8, workers_enabled=True, ci_enabled=True)
        with (patch.object(host, "require_source_selection_support") as sources,
              patch.object(host, "require_forgejo_credential") as credential,
              patch.object(host, "require_worker_support")):
            value = host.set_worker_policy(dict(both_forge_workers=3))
            sources.assert_called_once()
            credential.assert_called_once()
            host.set_worker_policy(dict(maintenance_workers=2, forgejo_workers=2))
            # The preferences cover the maintenance slots, then the both-forge slots after them.
            host.set_worker_policy(dict(github_first_workers=3, review_first_workers=1))
            with self.assertRaisesRegex(store.FleetError, "together exceed the maintenance and both-forge"):
                host.set_worker_policy(dict(review_first_workers=3))
            with self.assertRaisesRegex(store.FleetError, "together exceed the maintenance and both-forge"):
                host.set_worker_policy(dict(both_forge_workers=1))
            with self.assertRaisesRegex(store.FleetError, "together exceed the worker maximum"):
                host.set_worker_policy(dict(both_forge_workers=7))
            with self.assertRaisesRegex(store.FleetError, "together exceed the worker maximum"):
                host.set_worker_policy(dict(maximum=4))
        self.assertEqual(value["both_forge_workers"], 3)
        self.assertEqual(store.host_config(), {**original, "both_forge_workers": 3, "maintenance_workers": 2,
                                               "forgejo_workers": 2, "github_first_workers": 3,
                                               "review_first_workers": 1})
        # A controller rewrite from an older snapshot keeps the layout.
        host.worker_config(original)
        specs = tomllib.loads((store.config_dir() / "workers.toml").read_text())["workers"]
        self.assertEqual(len(specs), 8)
        self.assertEqual([(s.get("github"), s.get("forgejo"), s.get("new_pr_forge")) for s in specs],
                         [(True, True, "forgejo")] * 5 + [(None, None, None)] + [(False, True, "forgejo")] * 2)
        self.assertEqual([s.get("only") for s in specs[:5]], [list(host.MAINTENANCE_STAGES)] * 2 + [None] * 3)
        self.assertEqual([s.get("prefer_forge") for s in specs], ["github"] * 3 + [None] * 5)
        self.assertEqual([s.get("review_first", False) for s in specs], [False] * 3 + [True] + [False] * 4)
        # The ceiling is rechecked under the host.json lock: a maximum lowered by a concurrent
        # command after the early check still refuses more both-forge slots.
        real_update = store.update_host
        def lowered_meanwhile(**changes):
            real_update(max_workers=5)
            return real_update(**changes)
        with (patch.object(host, "require_source_selection_support"), patch.object(host, "require_forgejo_credential"),
              patch.object(host, "update_host", side_effect=lowered_meanwhile)):
            with self.assertRaisesRegex(store.FleetError, "together exceed the worker maximum"):
                host.set_worker_policy(dict(both_forge_workers=4))
        self.assertEqual(store.host_config()["both_forge_workers"], 3)
        # A lowered maximum is also rechecked under the lock: both-forge slots raised by a
        # concurrent command after the early check refuse it.
        real_update(max_workers=8)
        lease = store.state_dir() / "worker-admission-lease.json"
        store.atomic(lease, dict(expires_at=12345))
        def raised_meanwhile(**changes):
            real_update(both_forge_workers=4)
            return real_update(**changes)
        with patch.object(host, "update_host", side_effect=raised_meanwhile):
            with self.assertRaisesRegex(store.FleetError, "together exceed the worker maximum"):
                host.set_worker_policy(dict(maximum=5))
        self.assertEqual(store.host_config()["max_workers"], 8)
        self.assertEqual(store.read(lease), dict(expires_at=12345), "a refused maximum keeps the lease")
        real_update(both_forge_workers=3)
        # A pause lowers the maximum elsewhere; unrelated policy changes still apply.
        real_update(max_workers=0)
        host.set_worker_policy(dict(self_tested=False))
        with patch.object(host, "require_source_selection_support"), patch.object(host, "require_forgejo_credential"):
            host.set_worker_policy(dict(forgejo_workers=0))
            with self.assertRaisesRegex(store.FleetError, "Forgejo worker count exceeds"):
                host.set_worker_policy(dict(forgejo_workers=1))
            real_update(max_workers=8)
            host.set_worker_policy(dict(forgejo_workers=2))
        for count in (True, -1, 4097, "1"):
            with self.assertRaises(store.FleetError):
                host.set_worker_policy(dict(both_forge_workers=count))
        with patch.object(host, "require_worker_support"):
            host.set_worker_policy(dict(github_first_workers=0, review_first_workers=0))
        host.set_worker_policy(dict(both_forge_workers=0))
        specs = tomllib.loads((store.config_dir() / "workers.toml").read_text())["workers"]
        self.assertEqual([s.get("github") for s in specs], [True, True] + [None] * 4 + [False, False])
        # One command moves every maintenance slot to both-forge authoring, preferences included.
        with (patch.object(host, "require_source_selection_support"), patch.object(host, "require_forgejo_credential"),
              patch.object(host, "require_worker_support")):
            host.set_worker_policy(dict(github_first_workers=1, review_first_workers=1))
            host.set_worker_policy(dict(maintenance_workers=0, both_forge_workers=2))
        specs = tomllib.loads((store.config_dir() / "workers.toml").read_text())["workers"]
        self.assertEqual([s.get("forgejo") for s in specs[:3]], [True, True, None])
        self.assertFalse(any("only" in s for s in specs))
        self.assertEqual([s.get("prefer_forge") for s in specs[:2]], ["github", None])
        self.assertTrue(specs[1]["review_first"])
        with (patch.object(remote, "inventory", return_value={}),
              patch.object(remote, "resolve", return_value=dict(target="target", machine_id="m")),
              patch.object(remote, "call", return_value={}) as call,
              patch("sys.stdout", new=io.StringIO())):
            for count in (40, 0):
                self.assertEqual(main(["workers", "test", "--both-forge-workers", str(count), "--json"]), 0)
                self.assertEqual(call.call_args.args[1], dict(action="workers", both_forge_workers=count))

    def test_stale_controller_snapshot_keeps_raised_maintenance_slots(self):
        import tomllib
        stale = store.update_host(max_workers=2, workers_enabled=True)
        host.worker_config(stale)
        with patch.object(host, "require_source_selection_support"), patch.object(host, "require_forgejo_credential"):
            host.set_worker_policy(dict(maximum=4, maintenance_workers=4))
        host.worker_config(stale)
        specs = tomllib.loads((store.config_dir() / "workers.toml").read_text())["workers"]
        self.assertEqual(len(specs), 4)
        self.assertTrue(all(spec["github"] and spec["forgejo"] and "only" in spec for spec in specs))

    def test_maintenance_count_cli_preserves_explicit_zero(self):
        with (patch.object(remote, "inventory", return_value={}),
              patch.object(remote, "resolve", return_value=dict(target="target", machine_id="m")),
              patch.object(remote, "call", return_value={}) as call,
              patch("sys.stdout", new=io.StringIO())):
            for count in (10, 0):
                self.assertEqual(main(["workers", "test", "--maintenance-workers", str(count), "--json"]), 0)
                self.assertEqual(call.call_args.args[1], dict(action="workers", maintenance_workers=count))

    def test_worker_env_survives_controller_rewrites(self):
        import tomllib
        original = store.update_host(max_workers=3, workers_enabled=True)
        value = host.set_worker_policy(dict(worker_env={"TAUCETI_ROUND_WORKTREES": "1", "OTHER": 'a "b"'}))
        self.assertEqual(value["worker_env"], {"TAUCETI_ROUND_WORKTREES": "1", "OTHER": 'a "b"'})
        # A controller rewrite from an older snapshot keeps the newer environment.
        host.worker_config(original)
        specs = tomllib.loads((store.config_dir() / "workers.toml").read_text())["workers"]
        self.assertEqual(len(specs), 3)
        shared = {"TAUCETI_SHARED_ATTEMPTS_DIR": str(store.state_dir() / "worker-attempts")}
        self.assertTrue(all(s["env"] == {"OTHER": 'a "b"', "TAUCETI_ROUND_WORKTREES": "1", **shared} for s in specs))
        host.set_worker_policy(dict(worker_env={"OTHER": None}))
        specs = tomllib.loads((store.config_dir() / "workers.toml").read_text())["workers"]
        self.assertTrue(all(s["env"] == {"TAUCETI_ROUND_WORKTREES": "1", **shared} for s in specs))
        host.set_worker_policy(dict(worker_env={"TAUCETI_ROUND_WORKTREES": None}))
        specs = tomllib.loads((store.config_dir() / "workers.toml").read_text())["workers"]
        self.assertTrue(all(s["env"] == shared for s in specs))

    def test_worker_env_rejects_unsafe_names_and_values(self):
        original = store.update_host(max_workers=2, workers_enabled=True)
        reserved = sorted(host.WORKER_OWNED_ENV | host.FLEET_OWNED_ENV | host.CREDENTIAL_SOURCE_ENV) + [
            "TAUCETI_BUDGET_DIR", "TAUCETI_ACTIVITY_DIR", "CODEX_HOME", "TAUCETI_FLEET_ADMISSION_FILE"]
        for env in ({}, [], {"lower": "1"}, {"A B": "1"}, {"X": 1}, {"X": "line\nbreak"}, {"X": "x" * 4097},
                    *({name: "/elsewhere"} for name in reserved)):
            with self.assertRaises(store.FleetError):
                host.set_worker_policy(dict(worker_env=env))
            self.assertEqual(store.host_config(), original)

    def test_worker_cli_passes_env_changes(self):
        with (patch.object(remote, "inventory", return_value={"test": dict(target="target", machine_id="m")}),
              patch.object(remote, "resolve", return_value=dict(target="target", machine_id="m")),
              patch.object(remote, "call", return_value={}) as call,
              patch("sys.stdout", new=io.StringIO())):
            out = io.StringIO()
            with patch("sys.stdout", new=out):
                self.assertEqual(main(["workers", "test", "--env", "A=1=2", "--unset-env", "B", "--json"]), 0)
            self.assertEqual(call.call_args.args[1], dict(action="workers", worker_env={"A": "1=2", "B": None}))
            self.assertEqual(list(json.loads(out.getvalue())), ["test"])
            call.reset_mock()
            with patch("sys.stderr", new=io.StringIO()):
                self.assertNotEqual(main(["workers", "test", "--env", "NOEQUALS", "--json"]), 0)
            call.assert_not_called()

    def test_forgejo_routing_validates_before_any_capacity_change(self):
        original = store.update_host(max_workers=6, workers_enabled=True)
        for count in (True, -1, 4097, "1", 7):
            with self.assertRaises(store.FleetError):
                host.set_worker_policy(dict(forgejo_workers=count, maximum=6))
            self.assertEqual(store.host_config(), original)
        with patch.object(host, "require_source_selection_support"), patch.object(host, "require_forgejo_credential"):
            host.set_worker_policy(dict(forgejo_workers=3))
        with self.assertRaises(store.FleetError):
            host.set_worker_policy(dict(maximum=2))
        host.worker_config(original)
        import tomllib
        specs = tomllib.loads((store.config_dir() / "workers.toml").read_text())["workers"]
        self.assertEqual(sum(s.get("forgejo", False) for s in specs), 3)

    def test_forgejo_credentials_are_checked_without_publishing_or_changing_policy(self):
        original = store.update_host(max_workers=6, workers_enabled=True)
        with patch.object(Path, "home", return_value=self.root):
            token = self.root / ".config/tauceti-forgejo/worker-token"
            with patch.object(host, "require_source_selection_support"):
                with self.assertRaisesRegex(store.FleetError, "credential"):
                    host.set_worker_policy(dict(forgejo_workers=1))
            self.assertEqual(store.host_config(), original)
            token.parent.mkdir(parents=True)
            token.write_text("test-token\n")
            token.chmod(0o644)
            with self.assertRaises(store.FleetError):
                host.require_forgejo_credential()
            token.chmod(0o600)
            host.require_forgejo_credential()
            token.unlink()
            token.symlink_to("missing-token")
            with self.assertRaises(store.FleetError):
                host.require_forgejo_credential()
            token.unlink()
            token.write_text("test-token\n")
            token.chmod(0o600)
            # A token path moved by a concurrent command after the early check is checked under the lock.
            real_update = store.update_host
            def moved_meanwhile(**changes):
                real_update(worker_env={"TAUCETI_FORGEJO_TOKEN_FILE": str(self.root / "moved-token")})
                return real_update(**changes)
            with (patch.object(host, "require_source_selection_support"),
                  patch.object(host, "update_host", side_effect=moved_meanwhile)):
                with self.assertRaisesRegex(store.FleetError, "moved-token"):
                    host.set_worker_policy(dict(forgejo_workers=1))
            self.assertEqual(store.host_config().get("forgejo_workers", 0), 0)

    def test_forgejo_slots_refuse_the_environment_the_worker_refuses(self):
        store.update_host(max_workers=6, workers_enabled=True)
        default = Path.home() / ".config/tauceti-forgejo/worker-token"
        with (patch.object(host, "require_source_selection_support"),
              patch.object(host, "require_forgejo_credential") as credential):
            host.set_worker_policy(dict(worker_env={"TAUCETI_PR": "12"}))
            for count in (dict(both_forge_workers=2), dict(maintenance_workers=1)):
                with self.assertRaisesRegex(store.FleetError, "TAUCETI_PR"):
                    host.set_worker_policy(count)
            # Forgejo-only slots select one forge, so a numeric PR target is theirs to use.
            host.set_worker_policy(dict(forgejo_workers=2))
            credential.assert_called_with(default)
            for changes, message in (
                ({"TAUCETI_REPO": "Other/Repo"}, "TAUCETI_FORGEJO_ORIGIN in the worker environment"),
                ({"TAUCETI_REPO": "Other/Repo", "TAUCETI_FORGEJO_ORIGIN": "https://forge.example/git"}, "HTTPS origin"),
                ({"TAUCETI_FORGEJO_ORIGIN": "http://forge.example"}, "HTTPS origin"),
                ({"TAUCETI_FORGEJO_ORIGIN": "https://forge.example"}, "REPOSITORY_ID"),
                ({"TAUCETI_FORGEJO_REPO": "Other/Repo"}, "REPOSITORY_ID"),
                ({"TAUCETI_FORGEJO_ORIGIN": "https://forge.example", "TAUCETI_FORGEJO_REPOSITORY_ID": "0"}, "REPOSITORY_ID"),
                ({"TAUCETI_FORGEJO_ORIGIN": "https://forge.example", "TAUCETI_FORGEJO_REPOSITORY_ID": "7"}, "TOKEN_FILE"),
                ({"TAUCETI_FORGEJO_REPO": "Owner/.."}, "OWNER/NAME"),
                ({"TAUCETI_FORGEJO_TOKEN_FILE": "worker-token"}, "absolute"),
                # The worker resolves the default file under each slot's own home for these spellings.
                ({"TAUCETI_FORGEJO_ORIGIN": "https://GIT.taucetiproject.org/"}, "TOKEN_FILE"),
                ({"TAUCETI_FORGEJO_ORIGIN": "https://git.taucetiproject.org:443"}, "TOKEN_FILE"),
                ({"TAUCETI_FORGEJO_ORIGIN": ""}, "TOKEN_FILE"),
            ):
                with self.assertRaisesRegex(store.FleetError, message):
                    host.set_worker_policy(dict(worker_env=changes))
            self.assertEqual(store.host_config()["worker_env"], {"TAUCETI_PR": "12"})
            host.set_worker_policy(dict(worker_env={
                "TAUCETI_REPO": "Other/Repo", "TAUCETI_FORGEJO_ORIGIN": "https://Forge.example:443/",
                "TAUCETI_FORGEJO_REPOSITORY_ID": "7", "TAUCETI_FORGEJO_TOKEN_FILE": "/srv/forgejo-token"}))
            credential.assert_called_with(Path("/srv/forgejo-token"))
            # TauCeti's own Forgejo, however its origin is spelled, needs no repository ID.
            host.set_worker_policy(dict(worker_env={
                "TAUCETI_REPO": None, "TAUCETI_FORGEJO_REPOSITORY_ID": None,
                "TAUCETI_FORGEJO_ORIGIN": "https://GIT.taucetiproject.org/"}))
            credential.assert_called_with(Path("/srv/forgejo-token"))
            host.set_worker_policy(dict(worker_env={
                "TAUCETI_FORGEJO_TOKEN_FILE": None, "TAUCETI_FORGEJO_ORIGIN": "https://git.taucetiproject.org"}))
            credential.assert_called_with(default)
            # Leaving Forgejo is never refused, however wrong the stored environment is.
            store.update_host(maintenance_workers=1, worker_env={"TAUCETI_PR": "12", "TAUCETI_REPO": "Other/Repo"})
            host.set_worker_policy(dict(maintenance_workers=0, forgejo_workers=0))
            store.update_host(worker_env={})
            # The environment is rechecked under the host.json lock, against a concurrent command's change.
            real_update = store.update_host
            def targeted_meanwhile(**changes):
                real_update(worker_env={"TAUCETI_PR": "12"})
                return real_update(**changes)
            with patch.object(host, "update_host", side_effect=targeted_meanwhile):
                with self.assertRaisesRegex(store.FleetError, "TAUCETI_PR"):
                    host.set_worker_policy(dict(both_forge_workers=2))
        self.assertEqual(store.host_config().get("both_forge_workers", 0), 0)

    def test_doctor_blocks_forgejo_slots_the_worker_would_refuse(self):
        token = self.root / ".config/tauceti-forgejo/worker-token"
        real_open = os.open

        def kvm_denied(path, *args, **kwargs):
            if path == "/dev/kvm":
                raise PermissionError(path)
            return real_open(path, *args, **kwargs)

        def checks(protocol, **config):
            with (
                patch.object(Path, "home", return_value=self.root),
                patch.object(capabilities, "worker_protocol", return_value=protocol),
                patch.object(capabilities, "resources", return_value=dict(cpus=8, memory_total=64 * 1024**3, memory_available=64 * 1024**3)),
                patch.object(capabilities, "run", return_value=subprocess.CompletedProcess([], 0, stdout="0")),
                patch.object(capabilities, "executable", return_value=None),
                patch.object(capabilities.os, "open", side_effect=kvm_denied),
            ):
                found = capabilities.doctor(dict(store.host_config(), **config), probe=False)["checks"]
            return {c["name"]: c for c in found if c["name"] in ("worker-forgejo-slots", "forgejo-token")}

        selecting = dict(version=1, source_selection=1)
        self.assertEqual(checks(selecting), {})
        found = checks(selecting, forgejo_workers=1)
        self.assertEqual({name: (c["status"], c["roles"]) for name, c in found.items()},
                         {"worker-forgejo-slots": ("ok", ["workers"]), "forgejo-token": ("blocked", ["workers"])})
        token.parent.mkdir(parents=True)
        token.write_text("test-token\n")
        token.chmod(0o600)
        self.assertEqual(checks(selecting, forgejo_workers=1)["forgejo-token"]["status"], "ok")
        self.assertEqual(checks(dict(version=1), forgejo_workers=1)["worker-forgejo-slots"]["status"], "blocked")
        found = checks(selecting, both_forge_workers=1, worker_env={"TAUCETI_PR": "12"})
        self.assertEqual(list(found), ["worker-forgejo-slots"])
        self.assertEqual(found["worker-forgejo-slots"]["status"], "blocked")
        self.assertIn("TAUCETI_PR", found["worker-forgejo-slots"]["evidence"])

    def test_budget_set_grant_reaches_the_worker_ledger(self):
        with (patch.object(remote, "inventory", return_value={}),
              patch.object(remote, "resolve", return_value=dict(target="target", machine_id="m")),
              patch.object(remote, "call", return_value={}) as call,
              patch("sys.stdout", new=io.StringIO())):
            self.assertEqual(main(["budget", "test", "--set-grant", "0", "--json"]), 0)
        self.assertEqual(call.call_args.args[1], dict(action="budget", grant=None, set_grant="0", grant_rate=None))
        completed = subprocess.CompletedProcess([], 0, stdout="{}")
        with patch.object(host, "executable", return_value="/bin/tauceti"), patch.object(host, "run", return_value=completed) as run:
            host.budget(dict(set_grant="0"))
        self.assertEqual(run.call_args.args[0], ["/bin/tauceti", "budget", "--json", "--set-grant=0"])

    def test_forgejo_count_cli_preserves_explicit_zero(self):
        with (patch.object(remote, "inventory", return_value={}),
              patch.object(remote, "resolve", return_value=dict(target="target", machine_id="m")),
              patch.object(remote, "call", return_value={}) as call,
              patch("sys.stdout", new=io.StringIO())):
            for count in (1, 3, 0):
                self.assertEqual(main(["workers", "test", "--forgejo-workers", str(count), "--json"]), 0)
                self.assertEqual(call.call_args.args[1], dict(action="workers", forgejo_workers=count))

    def test_identity_and_private_configuration_survive_reinstallation(self):
        one = store.host_config()
        store.update_host(workers_enabled=True)
        two = store.host_config()
        self.assertEqual(one["machine_id"], two["machine_id"])
        self.assertTrue(two["workers_enabled"])
        self.assertEqual((store.config_dir() / "host.json").stat().st_mode & 0o077, 0)

    def test_configure_does_not_activate_or_reset_grants_and_transfers_only_named_secrets(self):
        store.host_config()
        with patch.object(host, "install_service"):
            result = host.configure(
                dict(profile="test", ci_allowed=False, credentials={"anthropic_api_key_file": "test-secret"})
            )
        self.assertFalse(result["ci_enabled"])
        self.assertFalse(result["workers_enabled"])
        value = store.host_config()
        secret = Path(value["anthropic_api_key_file"])
        self.assertEqual(secret.read_text(), "test-secret\n")
        self.assertNotIn("test-secret", json.dumps(result))
        self.assertEqual(secret.stat().st_mode & 0o077, 0)
        self.assertFalse((self.root / "state/budget/events.jsonl").exists())

    def test_data_directory_named_at_add_is_recorded_for_callers_without_the_variable(self):
        store.host_config()
        elsewhere = self.root / "scratch/fleet"
        with patch.dict(os.environ, TAUCETI_FLEET_DATA=str(elsewhere)), patch.object(host, "install_service"):
            host.configure(dict(profile="test"))
        self.assertEqual(store.data_dir(), self.root / "data")  # the variable still wins where it is set
        environment = {k: v for k, v in os.environ.items() if k != "TAUCETI_FLEET_DATA"}
        with patch.dict(os.environ, environment, clear=True):
            self.assertEqual(store.data_dir(), elsewhere)
            with patch.object(host, "install_service"):
                host.configure(dict(profile="test"))
            self.assertEqual(store.data_dir(), elsewhere)
        # The deployment scripts run before a release is importable and resolve the directory themselves.
        environment["HOME"] = str(self.root / "home")
        deployed = subprocess.run([sys.executable, "-c", remote.BOOTSTRAP], input=remote.archive(),
                                  capture_output=True, env=environment)
        self.assertEqual(deployed.returncode, 0, deployed.stderr)
        release = json.loads(deployed.stdout)["release"]
        self.assertEqual((elsewhere / "current").resolve(), (elsewhere / "releases" / release).resolve())
        self.assertFalse((self.root / "home/.local/share/tauceti-fleet").exists())
        store.atomic(elsewhere / "release.json", dict(revision="d" * 40))
        revision = subprocess.run([sys.executable, "-c", remote.INSTALLED_REVISION], capture_output=True, env=environment)
        self.assertEqual(json.loads(revision.stdout), "d" * 40)

    def test_active_host_refuses_a_different_data_directory_and_records_the_one_in_use(self):
        used = self.root / "data"
        (used / "images").mkdir(parents=True)
        without = {k: v for k, v in os.environ.items() if k != "TAUCETI_FLEET_DATA"}
        store.update_host(ci_enabled=True)

        def configure(directory):
            with patch.dict(os.environ, TAUCETI_FLEET_DATA=str(directory)), patch.object(host, "install_service"), \
                    patch.object(vm, "outstanding", return_value=True):
                return host.configure({})

        # An installation from before data directories were recorded: only its controller unit names the one in use.
        (host.units() / "tauceti-fleet.service").write_text(
            "[Service]\nExecStart=\"/bin/true\"\nEnvironment=" + host.unit_argument("PATH=/usr/bin")
            + "\nEnvironment=" + host.unit_argument(f"TAUCETI_FLEET_DATA={used}/") + "\n")
        self.addCleanup((host.units() / "tauceti-fleet.service").unlink)
        # The unit's directory, not the default no unit of this host ever used, is the one in use.
        for other in (self.root / "elsewhere", Path.home() / ".local/share/tauceti-fleet"):
            with self.assertRaisesRegex(store.FleetError, "Drain active roles before moving the data directory from " + re.escape(str(used)) + " "):
                configure(other)
        self.assertNotIn("data_dir", store.host_config())
        configure(used)  # the unit spells the same directory with a trailing slash
        self.assertEqual(store.host_config()["data_dir"], str(used))
        with self.assertRaisesRegex(store.FleetError, "Drain active roles before moving the data directory"):
            configure(self.root / "elsewhere")
        with patch.dict(os.environ, without, clear=True):
            self.assertEqual(store.data_dir(), used)
        # The moved directory reached through a symlink at the recorded path is the same directory.
        moved = self.root / "moved"
        used.rename(moved)
        used.symlink_to(moved, target_is_directory=True)
        configure(moved)
        self.assertEqual(store.host_config()["data_dir"], str(moved))
        self.assertTrue(store.host_config()["ci_enabled"])
        store.update_host(ci_enabled=False)
        with patch.dict(os.environ, TAUCETI_FLEET_DATA=str(self.root / "elsewhere")), patch.object(host, "install_service"):
            host.configure({})
        self.assertEqual(store.host_config()["data_dir"], str(self.root / "elsewhere"))

    def test_add_refuses_an_active_hosts_move_before_switching_the_launcher_or_release(self):
        used, other = store.data_dir(), self.root / "scratch/fleet"
        launcher = Path.home() / ".local/bin/tauceti-fleet"
        release = remote.deploy("local")["release"]
        before = launcher.read_text()
        self.assertIn(str(used / "current"), before)
        store.update_host(data_dir=str(used), workers_enabled=True)
        with patch.dict(os.environ, TAUCETI_FLEET_DATA=str(other)), \
                patch.object(remote, "call", side_effect=AssertionError("configure reached")):
            with self.assertRaisesRegex(store.FleetError, "Drain active roles before moving the data directory from "
                                        + re.escape(f"{used} to {other}")):
                remote.add("local", preserve_profile=True)
        self.assertEqual(launcher.read_text(), before)
        self.assertEqual((used / "current").resolve(), (used / "releases" / release).resolve())
        self.assertFalse((other / "current").exists())
        self.assertFalse((other / "release.json").exists())
        self.assertEqual(store.host_config()["data_dir"], str(used))
        # Drained, the same add moves it.
        store.update_host(workers_enabled=False)
        with patch.dict(os.environ, TAUCETI_FLEET_DATA=str(other)):
            remote.deploy("local")
        self.assertIn(str(other / "current"), launcher.read_text())

    def test_moved_data_directory_keeps_a_prepared_worker_runtime_through_a_symlink_and_rebuilds_it_without(self):
        import venv
        revision = "e" * 40
        old, new = self.root / "data", self.root / "scratch/fleet"

        def install(args, **kwargs):
            # Stands in for uv: a real virtualenv whose entry point names its interpreter by absolute path.
            if args[1] == "venv":
                venv.EnvBuilder(symlinks=True).create(args[2])
            elif args[1] == "pip":
                entry = Path(args[4]).with_name("tauceti")
                entry.write_text(f"#!{args[4]}\nprint('worker runs')\n")
                entry.chmod(0o755)

        def prepared():
            with patch.object(update, "executable", return_value="uv"), patch.object(update, "run", side_effect=install) as built:
                runtime = update.stage_worker(revision)
            update.symlink(store.data_dir() / "bin/tauceti", runtime / "bin/tauceti")
            ran = subprocess.run([store.data_dir() / "bin/tauceti"], capture_output=True, text=True)
            return runtime, built.called, ran.stdout

        self.assertEqual(prepared(), (old / "worker-runtimes" / revision, True, "worker runs\n"))
        new.parent.mkdir()
        old.rename(new)
        old.symlink_to(new, target_is_directory=True)
        with patch.dict(os.environ, TAUCETI_FLEET_DATA=str(new)), patch.object(host, "install_service"):
            host.configure({})
        without = {k: v for k, v in os.environ.items() if k != "TAUCETI_FLEET_DATA"}
        with patch.dict(os.environ, without, clear=True):
            self.assertEqual(store.data_dir(), new)
            self.assertEqual(prepared(), (new / "worker-runtimes" / revision, False, "worker runs\n"))
            old.unlink()
            with self.assertRaises(FileNotFoundError):  # its interpreter path went with the symlink
                subprocess.run([new / "worker-runtimes" / revision / "bin/tauceti"], capture_output=True)
            runtime, built, output = prepared()
            self.assertEqual((runtime.parent, built, output), (new / "worker-runtimes", True, "worker runs\n"))
            self.assertNotEqual(runtime.name, revision)

    def test_data_directory_defaults_under_home_without_a_recorded_one(self):
        store.host_config()
        with patch.dict(os.environ, {k: v for k, v in os.environ.items() if k != "TAUCETI_FLEET_DATA"}, clear=True):
            self.assertEqual(store.data_dir(), Path.home() / ".local/share/tauceti-fleet")

    def test_doctor_blocks_workers_whose_build_cache_cannot_hard_link_into_worker_data(self):
        cache = self.root / "other-disk/builds"
        fixed = store.data_dir() / "worker-data/root"
        passwd = self.root / "passwd-home"  # the worker's default pool follows the password database, not $HOME
        self.assertEqual(capabilities.filesystem(cache / "pool/not-created-yet"), self.root.stat().st_dev)

        def check(config, other_disk=()):
            # Device 2 for anything that really is under one of `other_disk`, through symbolic links too.
            disks = [os.path.realpath(p) for p in other_disk]
            devices = lambda path: 2 if any(Path(os.path.realpath(path)).is_relative_to(p) for p in disks) else 1  # noqa: E731
            with (
                patch.object(capabilities, "resources", return_value=dict(cpus=8, memory_total=64 * 1024**3, memory_available=64 * 1024**3)),
                patch.object(capabilities, "run", return_value=subprocess.CompletedProcess([], 0, stdout="0")),
                patch.object(capabilities, "executable", return_value=None),
                patch.object(capabilities, "filesystem", side_effect=devices),
                patch.object(capabilities, "login_home", return_value=passwd),
            ):
                return next(c for c in capabilities.doctor(config, probe=False)["checks"] if c["name"] == "worker-build-cache")

        config = store.host_config()
        self.assertEqual(check(config)["status"], "ok")
        self.assertEqual(check(config, other_disk=[Path.home()])["status"], "ok")
        default = check(config, other_disk=[passwd / ".cache/tauceti/builds"])
        self.assertIn(f"build cache {passwd / '.cache/tauceti/builds'}", default["evidence"])
        # host.enable refuses a role with any blocked check that names it.
        self.assertEqual((default["status"], default["roles"]), ("blocked", ["workers"]))
        self.assertIn(f"worker checkouts {fixed / 'checkouts'}", default["evidence"])
        self.assertIn(f"workers local --env TAUCETI_BUILD_CACHE_ROOT={store.data_dir() / 'worker-build-cache'},", default["remedy"])
        moved = dict(config, worker_env=dict(TAUCETI_BUILD_CACHE_ROOT=str(cache)))
        self.assertEqual(check(moved, other_disk=[passwd])["status"], "ok")
        self.assertEqual(check(moved, other_disk=[cache])["status"], "blocked")
        # Worker's preparation() skips the filesystem check under the operator opt-out.
        unshared = dict(moved, worker_env=dict(moved["worker_env"], TAUCETI_SHARED_ARTIFACTS="0"))
        self.assertEqual(check(unshared, other_disk=[cache])["status"], "ok")
        # The same layout under both sandboxes: a Bubble round prepares no host build cache.
        self.assertEqual(check(dict(moved, sandbox="host"), other_disk=[cache])["status"], "blocked")
        bubble = check(dict(moved, sandbox="bubble"), other_disk=[cache])
        self.assertEqual((bubble["status"], bubble["roles"]), ("ok", ["workers"]))
        self.assertIn("Bubble", bubble["evidence"])
        lake = self.root / "lake-disk/lake"
        private = check(dict(moved, worker_env=dict(moved["worker_env"], LAKE_CACHE_DIR=str(lake))), other_disk=[lake])
        self.assertEqual(private["status"], "blocked")
        self.assertIn(f"Lake cache {lake}", private["evidence"])
        self.assertIn("Lake cache not on the filesystem of the worker checkouts", private["evidence"])
        self.assertIn("--unset-env LAKE_CACHE_DIR", private["remedy"])
        # Unset, each worker's Lake cache defaults to its home under state/; set empty, the worker
        # prepares no shared build outputs at all.
        apart = check(config, other_disk=[fixed / "state"])
        self.assertEqual(apart["status"], "blocked")
        self.assertIn("worker state not on the filesystem of the worker checkouts", apart["evidence"])
        empty = check(dict(config, worker_env=dict(LAKE_CACHE_DIR="")), other_disk=[fixed / "state"])
        self.assertEqual(empty["status"], "ok")
        self.assertIn("LAKE_CACHE_DIR empty", empty["evidence"])
        # The worker's data root, not Fleet's nominal worker-data, is what the pool links into.
        scratch = self.root / "scratch"
        legacy = dict(TAUCETI_LEGACY_DATA_ROOT=str(scratch / "worker"))
        both = dict(config, worker_env=dict(legacy, TAUCETI_BUILD_CACHE_ROOT=str(scratch / "builds")))
        self.assertEqual(check(both, other_disk=[scratch])["status"], "ok")
        pool_behind = check(dict(config, worker_env=legacy), other_disk=[scratch])
        self.assertEqual(pool_behind["status"], "blocked")
        self.assertIn(f"worker checkouts {scratch / 'worker/checkouts'}", pool_behind["evidence"])
        self.assertIn(f"TAUCETI_BUILD_CACHE_ROOT={Path(os.path.realpath(scratch)) / 'tauceti-build-cache'},", pool_behind["remedy"])
        # A per-user root that already holds worker state stays in use until the fixed root has state.
        xdg = self.root / "xdg"
        established = dict(config, worker_env=dict(XDG_DATA_HOME=str(xdg)))
        (xdg / "tauceti/state").mkdir(parents=True)
        kept = check(established, other_disk=[xdg])
        self.assertEqual(kept["status"], "blocked")
        self.assertIn(f"worker checkouts {xdg / 'tauceti/checkouts'}", kept["evidence"])
        # The manager lays worker_env over its own environment: an empty value there hides an inherited
        # directory and the worker falls back to the passwd home, which holds no state here.
        with patch.dict(os.environ, XDG_DATA_HOME=str(xdg)):
            self.assertEqual(check(config, other_disk=[xdg])["status"], "blocked")
            self.assertEqual(check(dict(config, worker_env=dict(XDG_DATA_HOME="")), other_disk=[xdg])["status"], "ok")
        (fixed / "state").mkdir(parents=True)
        self.assertEqual(check(established, other_disk=[xdg])["status"], "ok")

    def test_doctor_compares_the_disks_that_symlinked_worker_data_parts_are_really_on(self):
        root, disk, passwd = self.root / "worker", self.root / "disk-b", self.root / "passwd-home"
        (disk / "parts/state").mkdir(parents=True)
        (disk / "parts/checkouts").mkdir()
        root.mkdir()
        (root / "state").symlink_to(disk / "parts/state", target_is_directory=True)
        (root / "checkouts").symlink_to(disk / "parts/checkouts", target_is_directory=True)
        real_disk = os.path.realpath(disk)

        def check(mount=disk, **worker_env):
            def device(path):
                return 2 if Path(os.path.realpath(path)).is_relative_to(os.path.realpath(mount)) else 1
            with patch.object(capabilities, "filesystem", side_effect=device), patch.object(capabilities, "login_home", return_value=passwd):
                return capabilities.worker_build_cache(dict(worker_env, TAUCETI_LEGACY_DATA_ROOT=str(root)))

        self.assertEqual(check(TAUCETI_BUILD_CACHE_ROOT=str(disk / "builds"))[0], "ok")
        beside_root = check(TAUCETI_BUILD_CACHE_ROOT=str(self.root / "builds"))
        self.assertEqual(beside_root[0], "blocked")
        self.assertIn("build cache not on the filesystem of the worker checkouts", beside_root[1])
        # The named directory is one the same probe places with the checkouts, not a neighbour of the root.
        self.assertIn(f"TAUCETI_BUILD_CACHE_ROOT={real_disk}/parts/tauceti-build-cache,", check()[2])
        # A mount holding only the checkouts: nothing beside them is on it, so no directory is named.
        status, evidence, remedy = check(mount=disk / "parts/checkouts")
        self.assertEqual(status, "blocked")
        self.assertIn("build cache and worker state not on the filesystem of the worker checkouts", evidence)
        self.assertIn(f"Keep {root / 'state'} and {root / 'checkouts'} on one filesystem; then run", remedy)
        self.assertIn(f"TAUCETI_BUILD_CACHE_ROOT=PATH, with PATH a directory on the filesystem holding {real_disk}/parts/checkouts", remedy)

    @unittest.skipIf(os.geteuid() == 0, "root searches any directory")
    def test_unsearchable_build_cache_parent_blocks_workers_without_interrupting_doctor_or_ci_activation(self):
        closed = self.root / "closed"
        closed.mkdir()
        closed.chmod(0)  # TemporaryDirectory.cleanup() removes it whatever its mode
        pool = dict(TAUCETI_BUILD_CACHE_ROOT=str(closed / "parent/builds"))
        candidate = dict(XDG_DATA_HOME=str(closed / "xdg"))  # where the worker looks for established state
        probes = (
            patch.object(capabilities, "resources", return_value=dict(cpus=8, memory_total=64 * 1024**3, memory_available=64 * 1024**3)),
            patch.object(capabilities, "run", return_value=subprocess.CompletedProcess([], 0, stdout="0")),
            patch.object(capabilities, "executable", return_value=None),
        )

        def doctor(config):
            # The real doctor with this worker_env; only its verdict on the test machine's CI prerequisites is replaced.
            value = capabilities.doctor(config, probe=False)
            return dict(value, readiness=dict(value["readiness"], ci="ready"))

        with probes[0], probes[1], probes[2]:
            for worker_env in (pool, candidate):
                config = store.update_host(worker_env=worker_env)
                report = capabilities.doctor(config, probe=False)
                check = next(c for c in report["checks"] if c["name"] == "worker-build-cache")
                self.assertEqual((check["status"], check["roles"]), ("blocked", ["workers"]))
                self.assertIn(f"cannot inspect {closed}", check["evidence"])
                self.assertEqual(report["readiness"]["workers"], "blocked")
                unshared = capabilities.doctor(dict(config, worker_env=dict(worker_env, TAUCETI_SHARED_ARTIFACTS="0")), probe=False)
                self.assertEqual(next(c for c in unshared["checks"] if c["name"] == "worker-build-cache")["status"], "ok")
            store.atomic(store.data_dir() / "images/prepared.json", {"sha256": "a" * 64})
            from tauceti_fleet import github
            with (patch.object(host, "doctor", side_effect=doctor), patch.object(host, "write_slices"),
                  patch.object(github, "capacity_policy", return_value=dict(max_jobs=1, kinds=["pr"])),
                  patch.object(host, "resources", return_value={}), patch.object(host, "worker_config"),
                  patch.object(vm, "start", return_value={}), patch.object(host, "install_service"),
                  patch.object(host.native_runner, "prepare_for_ci", return_value=None)):
                self.assertTrue(host.enable(ci="pr")["ci_enabled"])

    def test_a_worker_path_under_an_unknown_accounts_home_blocks_workers_and_still_reports_ci(self):
        with (
            patch.object(capabilities, "resources", return_value=dict(cpus=8, memory_total=64 * 1024**3, memory_available=64 * 1024**3)),
            patch.object(capabilities, "run", return_value=subprocess.CompletedProcess([], 0, stdout="0")),
            patch.object(capabilities, "executable", return_value=None),
        ):
            for name, value in (("XDG_DATA_HOME", "~missing_fleet_account_91/cache"),
                                ("TAUCETI_LEGACY_DATA_ROOT", "~missing_fleet_account_91/root")):
                with self.subTest(name):
                    host.set_worker_policy(dict(worker_env={name: value}))
                    report = capabilities.doctor(store.host_config(), probe=False)
                    check = next(c for c in report["checks"] if c["name"] == "worker-build-cache")
                    self.assertEqual((check["status"], check["roles"]), ("blocked", ["workers"]))
                    self.assertIn(f"cannot inspect {value}: the home directory it starts with cannot be found", check["evidence"])
                    self.assertEqual(report["readiness"]["workers"], "blocked")
                    self.assertIn("ci", report["readiness"])
                    self.assertTrue(any("ci" in c["roles"] for c in report["checks"]))
                    host.set_worker_policy(dict(worker_env={name: None}))

    def test_funding_requires_explicit_host(self):
        with patch("sys.stderr", new=io.StringIO()), patch.object(remote, "inventory", return_value={}):
            self.assertEqual(main(["budget", "--grant", "10"]), 1)

    def test_reconfiguration_requires_drain_and_invalid_credentials_do_not_partially_install(self):
        store.update_host(workers_enabled=True)
        with self.assertRaisesRegex(store.FleetError, "Drain"):
            host.configure(dict(profile="different"))
        with self.assertRaisesRegex(store.FleetError, "JSON object"):
            host.configure(dict(credentials=[]))

    def secrets(self):
        for name in ("key", "token"):
            (self.root / name).write_text(name + "-secret")
            (self.root / name).chmod(0o600)
        return dict(github_account="operator", anthropic_api_key_file=str(self.root / "key"),
                    github_token_file=str(self.root / "token"))

    def test_api_profile_worker_definitions_keep_their_exact_text(self):
        store.atomic(store.config_dir() / "profiles.json", {"api": dict(self.secrets(), author_model="model")})
        payload = remote.profile("api")
        self.assertEqual(payload["credentials"], {"anthropic_api_key_file": "key-secret", "github_token_file": "token-secret"})
        store.update_host(max_workers=1)
        with patch.object(host, "install_service"):
            host.configure(dict(payload, profile="api", ci_allowed=False))
        (wid,) = host.worker_config(store.host_config())
        self.assertEqual(
            (store.config_dir() / "workers.toml").read_text(),
            f'version = 1\n\n[[workers]]\nid = "{wid}"\nagent = "claude"\nmax_open_prs = 8\nclaude_billing = "api"\n'
            f'budget = true\ngithub_account = "operator"\nanthropic_api_key_file = "{store.config_dir() / "secrets/anthropic_api_key_file"}"\n'
            'author_model = "model"\n'
            f'env = {{ "TAUCETI_SHARED_ATTEMPTS_DIR" = "{store.state_dir() / "worker-attempts"}" }}\n',
        )

    def test_subscription_profile_transfers_no_api_key_and_writes_no_budget(self):
        import tomllib

        shape = dict(claude_billing="subscription", agent="auto", sandbox="bubble", pace="0:10,50:70")
        store.atomic(store.config_dir() / "profiles.json", {"subscription": dict(shape, **self.secrets())})
        payload = remote.profile("subscription")
        self.assertEqual(payload["credentials"], {"github_token_file": "token-secret"})
        store.update_host(max_workers=2, forgejo_workers=1, anthropic_api_key_file="/private/earlier-api-key")
        with patch.object(host, "install_service"):
            host.configure(dict(payload, profile="subscription", ci_allowed=False))
        host.worker_config(store.host_config())
        workers = tomllib.loads((store.config_dir() / "workers.toml").read_text())["workers"]
        self.assertEqual(len(workers), 2)
        for worker in workers:
            self.assertEqual({k: worker[k] for k in shape}, shape)
            self.assertFalse({"budget", "anthropic_api_key_file"} & set(worker))
        self.assertFalse({"github", "forgejo", "new_pr_forge"} & set(workers[0]))
        self.assertEqual((workers[1]["github"], workers[1]["forgejo"], workers[1]["new_pr_forge"]), (False, True, "forgejo"))
        with (
            patch.object(capabilities, "resources", return_value=dict(cpus=8, memory_total=64 * 1024**3, memory_available=64 * 1024**3)),
            patch.object(capabilities, "run", return_value=subprocess.CompletedProcess([], 0, stdout="0")),
            patch.object(capabilities, "executable", return_value=None),
            patch.object(capabilities.os, "open", side_effect=PermissionError),
        ):
            checks = {c["name"]: c for c in capabilities.doctor(store.host_config(), probe=False)["checks"]}
            defaults = {c["name"] for c in capabilities.doctor(dict(store.host_config(), agent=None, claude_billing=None, sandbox=None), probe=False)["checks"]}
        for tool in ("claude", "codex", "bubble", "incus"):
            self.assertEqual(checks["worker-tool-" + tool]["status"], "blocked")
            self.assertEqual(checks["worker-tool-" + tool]["roles"], ["workers"])
        self.assertNotIn("anthropic_api_key_file", checks)
        self.assertIn("anthropic_api_key_file", defaults)
        self.assertFalse({"worker-tool-codex", "worker-tool-bubble", "worker-tool-incus", "worker-sandbox-bubble"} & defaults)
        bubble = checks["worker-sandbox-bubble"]
        self.assertEqual((bubble["status"], bubble["roles"]), ("warning", ["workers"]))
        self.assertIn("outside tauceti-fleet-workers.slice", bubble["evidence"])

    def test_profile_rejects_what_the_worker_rejects_and_changes_only_while_drained(self):
        store.host_config()
        rejected = [
            dict(agent="codex"),
            dict(agent="auto"),
            dict(agent="kiro", claude_billing="subscription"),
            dict(claude_billing="oauth"),
            dict(pace="0:10"),
            dict(claude_billing="subscription", pace="50"),
            dict(claude_billing="subscription", pace="0:10,0:20"),
            dict(claude_billing="subscription", pace="120:10"),
            dict(claude_billing="subscription", agent="auto", author_model="model"),
            dict(claude_billing="subscription", agent="auto", author_effort="high"),
            dict(sandbox="vm"),
        ]
        with patch.object(host, "install_service"):
            for shape in rejected:
                with self.assertRaises(store.FleetError, msg=shape):
                    host.configure(shape)
            self.assertFalse({"agent", "claude_billing", "sandbox", "pace"} & set(store.host_config()))
            host.configure(dict(claude_billing="subscription", agent="codex", author_model="model"))
            store.update_host(workers_enabled=True)
            host.configure(dict(claude_billing="subscription", agent="codex"))
            for shape in (dict(agent="claude"), dict(claude_billing=None, agent=None), dict(sandbox="bubble")):
                with self.assertRaisesRegex(store.FleetError, "Drain", msg=shape):
                    host.configure(shape)
            store.update_host(workers_enabled=False)
            host.configure(dict(claude_billing=None, agent=None))
        fields = host.worker_fields(store.host_config())
        self.assertEqual((fields["agent"], fields["claude_billing"], fields["budget"]), ("claude", "api", True))

    def test_profile_without_model_overrides_clears_the_saved_ones(self):
        store.atomic(store.config_dir() / "profiles.json", {
            "api": dict(self.secrets(), author_model="model", author_effort="high"),
            "auto": dict(github_account="operator", claude_billing="subscription", agent="auto"),
        })
        with patch.object(host, "install_service"):
            host.configure(dict(remote.profile("api"), profile="api", ci_allowed=False))
            host.configure(dict(remote.profile("auto"), profile="auto"))
        fields = host.worker_fields(store.host_config())
        self.assertEqual(fields["agent"], "auto")
        self.assertFalse({"author_model", "author_effort"} & set(fields))

    def test_worker_definition_settings_apply_live_between_rounds(self):
        store.update_host(workers_enabled=True, max_workers=2, data_dir=str(store.data_dir()))
        with patch.object(host, "install_service"), patch.object(host, "worker_config") as definitions:
            host.configure(dict(github_state_url="https://state.example", max_open_prs=1024,
                                credentials={"github_state_token_file": "state-secret"}))
        value = store.host_config()
        self.assertEqual(value["github_state_url"], "https://state.example")
        self.assertEqual(value["max_open_prs"], 1024)
        self.assertTrue(value["workers_enabled"])
        self.assertEqual(definitions.call_args.args[0]["github_state_url"], "https://state.example")
        with self.assertRaisesRegex(store.FleetError, "Drain"):
            host.configure(dict(github_state_url="https://other.example", max_workers=3))

    def test_unsupported_user_services_still_allow_actionable_doctor_reporting(self):
        with patch.object(host, "install_service", side_effect=store.FleetError("user manager unavailable")):
            result = host.configure(dict(ci_allowed=False))
        self.assertIn("user manager", result["service_error"])
        self.assertFalse(result["workers_enabled"])
        self.assertFalse(result["ci_enabled"])

    def test_hard_memory_limit_blocks_admissions_using_working_set(self):
        caps = dict(memory_available=40 * 1024**3, memory_total=128 * 1024**3)
        memory = dict(working_set=96, high=80, maximum=100, stall_some=0, stall_full=0)
        with (
            patch.object(host, "worker_memory", return_value=memory),
            patch.object(host, "resources", return_value=caps),
        ):
            self.assertTrue(host.worker_pool_pressure())
            memory["working_set"] = 89
            self.assertFalse(host.worker_pool_pressure())

    def test_all_slots_available_even_when_ci_is_busy_and_cpu_full(self):
        scaler = host.Scaler()
        args = dict(enabled=True, available=20, reserve=10, idle=0, maximum=12)
        self.assertEqual(scaler.step(now=100, ci_busy=False, **args)[0], 12)
        self.assertEqual(scaler.step(now=101, ci_busy=True, **args)[0], 12)
        self.assertEqual(scaler.decision["policy"], "opportunistic")
        self.assertEqual(scaler.decision["cpu_idle_required"], 0)
        self.assertIsNone(scaler.decision["next_increase_at"])
        args["maximum"] = 6
        self.assertEqual(scaler.step(now=102, ci_busy=True, **args)[0], 6)

    def test_slices_share_ram_keep_os_reserve_and_prioritize_ci(self):
        gib = 1024**3
        with (
            patch.object(host, "units", return_value=self.root),
            patch.object(host, "run", return_value=subprocess.CompletedProcess([], 0, stdout="0")),
        ):
            worker = host.write_slices(
                dict(ci_allowed=True, ci_memory_gib=64),
                dict(memory_total=128 * gib, memory_available=128 * gib),
            )
        self.assertLessEqual(worker + gib + int(128 * gib * 0.1), 128 * gib)
        workers = (self.root / "tauceti-fleet-workers.slice").read_text()
        ci = (self.root / "tauceti-fleet-ci.slice").read_text()
        self.assertIn("CPUWeight=10\n", workers)
        self.assertIn("CPUWeight=1000\n", ci)
        self.assertIn(f"TasksMax={host.CI_TASKS_MAX}\n", ci)
        self.assertIn(f"TasksMax={host.WORKER_TASKS_MAX}\n", workers)
        self.assertIn(f"MemorySwapMax={gib}\n", workers)
        self.assertIn(f"MemoryMax={int(worker)}\n", workers)
        self.assertIn(f"MemoryHigh={int(worker * 0.95)}\n", workers)

    def test_workers_swap_is_a_host_setting_applied_live(self):
        gib = 1024**3
        caps = dict(memory_total=128 * gib, memory_available=128 * gib)
        with (
            patch.object(host, "units", return_value=self.root),
            patch.object(host, "run", return_value=subprocess.CompletedProcess([], 0, stdout="0")) as run,
        ):
            host.write_slices(dict(ci_allowed=True, ci_memory_gib=64, workers_swap_gib=12), caps)
            path = self.root / "tauceti-fleet-workers.slice"
            self.assertIn(f"MemorySwapMax={12 * gib}\n", path.read_text())
            before = path.read_text()
            host.apply_workers_swap(dict(workers_swap_gib=3))
            after = path.read_text()
            run.assert_called_with(["systemctl", "--user", "daemon-reload"])
        # Only the swap line changes, and it stays inside [Slice].
        self.assertEqual(after.replace(f"MemorySwapMax={3 * gib}", f"MemorySwapMax={12 * gib}"), before)
        self.assertEqual(after.count("MemorySwapMax="), 1)
        for value in (-1, 1025, "12", True):
            with self.assertRaises(store.FleetError):
                host.workers_swap_bytes(dict(workers_swap_gib=value))

    def test_low_memory_or_disable_blocks_new_work_and_recovers(self):
        gib = 1024**3
        scaler = host.Scaler()
        args = dict(enabled=True, available=40 * gib, reserve=30 * gib, idle=0, maximum=12, ci_busy=True)
        self.assertEqual(scaler.step(now=100, **args)[0], 12)
        # A shortfall of 29 GiB at 2 GiB a worker cuts every worker.
        self.assertEqual(scaler.step(now=101, **{**args, "available": gib})[0], 0)
        self.assertEqual(scaler.decision["state"], "paused")
        self.assertIn("host memory headroom below reserve", scaler.decision["reason"])
        # Recovery waits one interval after the cut, then grows by at most ceil(12 / 6).
        self.assertEqual(scaler.step(now=102, **args)[0], 0)
        self.assertEqual(scaler.step(now=131, **args)[0], 2)
        self.assertEqual(scaler.decision["state"], "reduced")
        for step in range(1, 6):
            limit = scaler.step(now=131 + step * host.RAMP_INTERVAL, **args)[0]
        self.assertEqual(limit, 12)
        reason = "worker working set near hard memory limit"
        self.assertEqual(scaler.step(now=300, **{**args, "enabled": False, "pause_reason": reason})[0], 0)
        self.assertEqual(scaler.decision["reason"], reason)
        # Other pauses (disable, drain, schedule, lease) restore every worker at once.
        self.assertEqual(scaler.step(now=301, **args)[0], 12)
        self.assertEqual(scaler.step(now=105, **{**args, "maximum": 0})[0], 0)
        self.assertIn("ceiling is zero", scaler.decision["reason"])
        scaler.step(now=106, **{**args, "maximum": 0, "pause_reason": "worker admission lease expired"})
        self.assertEqual(scaler.decision["reason"], "worker admission lease expired")

    def test_memory_pause_restores_admission_in_steps(self):
        gib = 1024**3
        scaler = host.Scaler()
        args = dict(enabled=True, available=60 * gib, reserve=20 * gib, idle=0, maximum=60, ci_busy=True)
        self.assertEqual(scaler.step(now=0, **args)[0], 60)
        # The workers' own hard limit still pauses every worker.
        pause = dict(args, enabled=False, pause_reason="worker working set near hard memory limit", memory_pause=True)
        self.assertEqual(scaler.step(now=1, **pause)[0], 0)
        limits = [scaler.step(now=t, **args)[0] for t in (2, 10, 31, 33, 61, 91, 121, 151, 181)]
        self.assertEqual(limits, [0, 0, 10, 10, 20, 30, 40, 50, 60])
        self.assertEqual(scaler.decision["state"], "at_ceiling")
        # A pause during the recovery starts it again from 0.
        scaler.step(now=200, **pause)
        self.assertEqual(scaler.step(now=230, **args)[0], 10)
        self.assertEqual(scaler.decision["next_worker_limit"], 20)
        self.assertEqual(scaler.decision["next_increase_at"], 230 + host.RAMP_INTERVAL)
        # A lower ceiling during the recovery caps it.
        self.assertEqual(scaler.step(now=240, **{**args, "maximum": 8})[0], 8)
        self.assertEqual(scaler.decision["state"], "at_ceiling")

    def test_memory_recovery_survives_a_zero_ceiling_and_a_controller_restart(self):
        gib = 1024**3
        args = dict(enabled=True, available=60 * gib, reserve=20 * gib, idle=0, maximum=60, ci_busy=True)
        scaler = host.Scaler()
        scaler.step(now=0, **dict(args, enabled=False, pause_reason="host memory headroom low", memory_pause=True))
        self.assertEqual(scaler.step(now=1, **{**args, "maximum": 0})[0], 0)
        self.assertEqual(scaler.step(now=30, **args)[0], 10)
        for previous in (
            # A controller from before proportional admission, part way through its ramp.
            dict(worker_admission=dict(state="ramping"), memory_pressure=[], active_worker_limit=0),
            dict(worker_admission=dict(state="paused"), memory_pressure=["host memory headroom low"]),
        ):
            self.assertEqual(host.Scaler(previous).step(now=3, **args)[0], 10)
        # A reduced allowance resumes from what was published, on its own schedule.
        previous = dict(worker_admission=dict(state="reduced", changed_at=2), active_worker_limit=37)
        self.assertEqual(host.Scaler(previous).step(now=3, **args)[0], 37)
        self.assertEqual(host.Scaler(previous).step(now=32, **args)[0], 47)
        previous = dict(worker_admission=dict(state="ramping"), active_worker_limit=30)
        self.assertEqual(host.Scaler(previous).step(now=3, **args)[0], 40)
        for previous in (None, {}, dict(worker_admission=dict(state="paused"), memory_pressure=[]),
                         dict(error="controller error")):
            self.assertEqual(host.Scaler(previous).step(now=3, **args)[0], 60)

    def test_drain_changes_admission_not_desired_worker_configuration(self):
        store.host_config()
        store.update_host(ci_enabled=True, workers_enabled=True)
        host.drain()
        policy = store.read(store.state_dir() / "admission.json")
        self.assertEqual(policy["workers"], [])
        self.assertFalse(store.host_config()["ci_enabled"])
        self.assertFalse(store.host_config()["workers_enabled"])

    def test_no_ci_cannot_be_enabled_by_accident(self):
        store.update_host(ci_allowed=False)
        with self.assertRaisesRegex(store.FleetError, "--no-ci"):
            host.enable(ci=True)

    def test_update_refuses_active_round_and_stops_the_complete_worker_slice(self):
        store.host_config()
        with patch.object(host, "worker_statuses", return_value=[dict(alive=True, state="authoring")]):
            with self.assertRaisesRegex(store.FleetError, "draining"):
                host.rpc(dict(action="prepare_update"))
        with (
            patch.object(host, "worker_statuses", return_value=[dict(alive=True, state="waiting-capacity")]),
            patch.object(host, "run") as run,
        ):
            self.assertTrue(host.rpc(dict(action="prepare_update"))["quiescent"])
            self.assertEqual(run.call_args.args[0][-1], "tauceti-fleet-workers.slice")

    def test_worker_launcher_uses_only_the_selected_credential_without_saved_gh_selection(self):
        secret = self.root / "token"
        secret.write_text("fake-selected-token")
        store.update_host(github_token_file=str(secret), github_state_url="https://state.example",
                          github_state_token_file=str(self.root / "state-client-token"))
        with patch.object(host, "executable", return_value="/fake/tauceti"), patch.object(host.os, "execv") as launch:
            host.run_workers()
            self.assertEqual(os.environ["GH_TOKEN"], "fake-selected-token")
            self.assertEqual(Path(os.environ["GH_CONFIG_DIR"]), store.state_dir() / "gh")
            self.assertNotIn("fake-selected-token", str(launch.call_args))
            self.assertEqual(os.environ["TAUCETI_WORKER_SLICE"], "tauceti-fleet-workers.slice")
            self.assertEqual(os.environ["TAUCETI_WORKER_OOM_SCORE_ADJ"], "500")
            self.assertEqual(os.environ["TAUCETI_GITHUB_STATE_URL"], "https://state.example")
            self.assertEqual(os.environ["TAUCETI_GITHUB_STATE_TOKEN_FILE"], str(self.root / "state-client-token"))
        self.assertEqual(store.read(store.state_dir() / "worker-manager.json"),
                         dict(binary=launch.call_args.args[0], github_token_sha256=host.token_digest("fake-selected-token")))

    FORGEJO_HALT = dict(halt_reason="forgejo:invalid-credentials",
                        failure_reason="Forgejo https://git.example.org rejected the credential for user 3 (HTTP 401)")

    def write_workers(self, forgejo=(), unreported=(), **states):
        # A halt without `forgejo` uses the unqualified reason of a worker release before Forgejo checks.
        # A halted runner reports its record and configuration unless it is in `unreported`.
        definitions = store.config_dir() / "workers.toml"
        for name, state in states.items():
            row = dict(id=name, state=state, alive=state != "halted", detail="authoring", halt_reason=None)
            if state == "halted":
                row.update(halt_reason="account-halt", failure_reason="GitHub reports the account suspended", detail="rc=84")
                if name in forgejo:
                    row.update(self.FORGEJO_HALT)
                if name not in unreported:
                    row.update(halt_file=str(self.root / "data/state" / name / "halt.json"),
                               workers_config=str(definitions.resolve()))
            store.atomic(store.state_dir() / "workers" / f"{name}.json", row)
        definitions.parent.mkdir(parents=True, exist_ok=True)
        definitions.write_text("version = 1\n" + "".join(f'\n[[workers]]\nid = "{w}"\n' for w in ("w1", "w2", "w3")))

    def test_status_shows_a_halted_worker_with_its_reason_and_the_command_that_clears_it(self):
        self.write_workers(w1="running")
        unhalted = host.worker_statuses()
        self.assertNotIn("halt_reason", unhalted[0])
        self.write_workers(w2="halted", w3="halted", forgejo=("w3",))
        workers = sorted(host.worker_statuses(), key=lambda w: w["id"])
        self.assertEqual((workers[1]["halt_reason"], workers[1]["halt_forge"], workers[1]["failure_reason"]),
                         ("account-halt", "github", "GitHub reports the account suspended"))
        self.assertEqual((workers[2]["halt_reason"], workers[2]["halt_forge"]), ("forgejo:invalid-credentials", "forgejo"))
        self.assertEqual(workers[0], unhalted[0])
        entry = dict(machine_id="a", target="big")

        def status(workers, *flags):
            output = io.StringIO()
            value = dict(machine_id="a", status=dict(workers=workers))
            with (
                patch.object(remote, "inventory", return_value={"big": entry}),
                patch.object(remote, "call", return_value=value),
                patch("sys.stdout", output),
            ):
                self.assertEqual(main(["status", *flags]), 0)
            return output.getvalue()

        text = status(workers)
        self.assertIn("  w2: halted (GitHub account-halt) — GitHub reports the account suspended\n"
                      "    Have GitHub lift the suspension or lock on the worker's account, then clear the halt: "
                      "tauceti-fleet clear-halt big w2\n", text)
        self.assertIn("  w3: halted (Forgejo invalid-credentials) — " + self.FORGEJO_HALT["failure_reason"] + "\n"
                      "    Issue a new Forgejo token for the worker's user and write it to the file "
                      "TAUCETI_FORGEJO_TOKEN_FILE names on the host, then clear the halt: tauceti-fleet clear-halt big w3\n",
                      text)
        self.assertNotIn("halt", status(unhalted))
        self.assertEqual(json.loads(status(workers, "--json"))["big"]["status"]["workers"][1]["halt_reason"], "account-halt")

    def test_clear_halt_clears_and_restarts_halted_workers_through_the_running_managers_runtime(self):
        self.write_workers(w1="halted", w2="running", w3="halted")
        store.atomic(store.state_dir() / "worker-manager.json", dict(binary="/runtime/old/bin/tauceti"))
        calls, active = [], 0

        def fake(args, **kwargs):
            calls.append([str(a) for a in args])
            if args[0] == "systemctl":
                return subprocess.CompletedProcess(args, active)
            self.assertEqual(kwargs["env"]["TAUCETI_WORKERS_STATE_DIR"], str(store.state_dir() / "workers"))
            self.assertEqual(kwargs["env"]["TAUCETI_RUNTIME_DIR"], str(store.state_dir() / "worker-runtime"))
            return subprocess.CompletedProcess(args, 0)

        def commands(*workers):
            config = str(store.config_dir() / "workers.toml")
            return [
                ["/runtime/old/bin/tauceti", "workers", "--config", config, command, w]
                for w in workers
                for command in ("clear-halt", "restart")
            ]

        with (
            patch.object(host, "run", side_effect=fake),
            patch.object(host, "executable", return_value="/runtime/new/bin/tauceti"),
            patch.object(host, "manager_process", return_value=None),
        ):
            with self.assertRaisesRegex(store.FleetError, "w2 is not halted"):
                host.rpc(dict(action="clear-halt", worker="w2"))
            self.assertEqual(calls, [])
            self.assertEqual(host.rpc(dict(action="clear-halt", worker="w3"))["cleared"], ["w3"])
            self.assertEqual(calls[2:], commands("w3"))
            del calls[:]
            self.assertEqual(sorted(host.rpc(dict(action="clear-halt"))["cleared"]), ["w1", "w3"])
            self.assertEqual(sorted(calls[2:]), sorted(commands("w1", "w3")))
            del calls[:]
            active = 3
            with self.assertRaisesRegex(store.FleetError, "manager is not running"):
                host.rpc(dict(action="clear-halt"))
            self.assertEqual([c[0] for c in calls], ["systemctl"])
            self.write_workers(w1="running", w3="running")
            self.assertEqual(host.rpc(dict(action="clear-halt"))["cleared"], [])
            self.assertEqual(len(calls), 1)
        entry = dict(machine_id="a", target="big")
        with (
            patch.object(remote, "inventory", return_value={"big": entry}),
            patch.object(remote, "resolve", return_value=entry),
            patch.object(remote, "call", return_value=dict(cleared=["w3"])) as call,
            patch("sys.stdout", io.StringIO()),
        ):
            self.assertEqual(main(["clear-halt", "big", "w3"]), 0)
        self.assertEqual(call.call_args.args[1], dict(action="clear-halt", worker="w3"))

    def test_clear_halt_without_the_workers_own_clear_runs_in_the_workers_definition_environment(self):
        legacy = str(self.root / "legacy-data")
        store.update_host(max_workers=1, worker_env={"TAUCETI_LEGACY_DATA_ROOT": legacy})
        with patch.object(host, "shared_attempts_ready", return_value=False):
            [wid] = host.worker_config(store.host_config())
        store.atomic(store.state_dir() / "workers" / f"{wid}.json",
                     dict(id=wid, state="halted", alive=False, halt_reason="forgejo:account-halt"))
        argv = ["/runtime/old/bin/python", "/runtime/old/bin/tauceti", "workers", "--config", "w.toml", "manager"]
        manager = dict(TAUCETI_DATA_HOME="/manager/data", TAUCETI_LEGACY_DATA_ROOT="/manager/legacy")
        envs = {}

        def fake(args, **kwargs):
            envs[tuple(str(a) for a in args[1:])] = kwargs.get("env")
            return subprocess.CompletedProcess(args, 2 if args[-1] == "--help" else 0)

        with (
            patch.dict(os.environ, TAUCETI_LEGACY_DATA_ROOT="/fleet/legacy"),
            patch.object(host, "run", side_effect=fake),
            patch.object(host, "manager_process", return_value=(argv, manager)),
        ):
            self.assertEqual(host.rpc(dict(action="clear-halt"))["cleared"], [wid])
        clear = envs[("work", "--worker-id", wid, "--clear-halt")]
        self.assertEqual((clear["TAUCETI_LEGACY_DATA_ROOT"], clear["TAUCETI_DATA_HOME"]), (legacy, "/manager/data"))
        # Without a definition there is no environment to clear the halt in.
        (store.config_dir() / "workers.toml").write_text("version = 1\n")
        envs.clear()
        with patch.object(host, "run", side_effect=fake), patch.object(host, "manager_process", return_value=(argv, manager)):
            with self.assertRaisesRegex(store.FleetError, f"{wid} has no definition"):
                host.rpc(dict(action="clear-halt"))
        self.assertNotIn(("work", "--worker-id", wid, "--clear-halt"), envs)

    def test_clear_halt_without_the_workers_own_clear_ignores_a_data_root_set_only_for_fleet(self):
        # The Fleet process answering the RPC has its own data roots; the manager and the definition have none.
        self.write_workers(w1="halted")
        argv = ["/runtime/old/bin/python", "/runtime/old/bin/tauceti", "workers", "--config", "w.toml", "manager"]
        manager = dict(TAUCETI_DATA_HOME="/manager/data", PATH="/manager/bin")
        calls = {}

        def fake(args, **kwargs):
            calls[tuple(str(a) for a in args[1:])] = kwargs.get("env")
            return subprocess.CompletedProcess(args, 2 if args[-1] == "--help" else 0)

        with (
            patch.dict(os.environ, TAUCETI_LEGACY_DATA_ROOT="/fleet/legacy", XDG_DATA_HOME="/fleet/xdg"),
            patch.object(host, "run", side_effect=fake),
        ):
            with patch.object(host, "manager_process", return_value=(argv, manager)):
                self.assertEqual(host.rpc(dict(action="clear-halt"))["cleared"], ["w1"])
            clear = calls[("work", "--worker-id", "w1", "--clear-halt")]
            self.assertNotIn("TAUCETI_LEGACY_DATA_ROOT", clear)
            self.assertNotIn("XDG_DATA_HOME", clear)
            self.assertEqual((clear["TAUCETI_DATA_HOME"], clear["PATH"]), ("/manager/data", "/manager/bin"))
            # Without the manager's environment, from its process or (never) its record, the
            # fallback refuses before it clears or restarts anything.
            store.atomic(store.state_dir() / "worker-manager.json", dict(binary="/runtime/old/bin/tauceti"))
            for process in ((argv, None), None):
                calls.clear()
                with patch.object(host, "manager_process", return_value=process):
                    with self.assertRaisesRegex(store.FleetError, "Cannot read the running manager's environment.*for w1$"):
                        host.rpc(dict(action="clear-halt"))
                self.assertEqual(list(calls), [("--user", "is-active", "--quiet", "tauceti-fleet-workers.service"),
                                               ("workers", "clear-halt", "--help")])

    def test_clear_halt_uses_the_workers_own_clear_when_the_worker_offers_it(self):
        self.write_workers(w1="halted")
        store.atomic(store.state_dir() / "worker-manager.json", dict(binary="/runtime/old/bin/tauceti"))
        calls = []

        def fake(args, **kwargs):
            calls.append([str(a) for a in args])
            return subprocess.CompletedProcess(args, 0)

        with patch.object(host, "run", side_effect=fake), patch.object(host, "manager_process", return_value=None):
            host.rpc(dict(action="clear-halt"))
        config = str(store.config_dir() / "workers.toml")
        self.assertEqual(calls[1:], [
            ["/runtime/old/bin/tauceti", "workers", "clear-halt", "--help"],
            ["/runtime/old/bin/tauceti", "workers", "--config", config, "clear-halt", "w1"],
            ["/runtime/old/bin/tauceti", "workers", "--config", config, "restart", "w1"],
        ])

    def test_clear_halt_without_the_managers_environment_clears_only_records_the_runner_reported(self):
        # `workers clear-halt` falls back to `work --clear-halt` in its caller's environment for a
        # runner that reported no record, or reported it under another configuration; this
        # process's data root is not the manager's.
        self.write_workers(w1="halted", w2="halted", w3="halted", unreported=("w2",))
        w3 = store.state_dir() / "workers/w3.json"
        store.atomic(w3, dict(store.read(w3), workers_config=str(self.root / "other/workers.toml")))
        store.atomic(store.state_dir() / "worker-manager.json", dict(binary="/runtime/old/bin/tauceti"))
        config = str(store.config_dir() / "workers.toml")
        calls = []

        def fake(args, **kwargs):
            calls.append([str(a) for a in args])
            return subprocess.CompletedProcess(args, 0)

        with (
            patch.dict(os.environ, TAUCETI_LEGACY_DATA_ROOT="/fleet/legacy"),
            patch.object(host, "run", side_effect=fake),
        ):
            for process in (None, (["/runtime/old/bin/tauceti", "workers"], None)):
                for worker, refused in ((None, "w2, w3"), ("w2", "w2"), ("w3", "w3")):
                    del calls[:]
                    with patch.object(host, "manager_process", return_value=process):
                        with self.assertRaisesRegex(store.FleetError, f"Cannot read the running manager's environment.*for {refused}$"):
                            host.rpc(dict(action="clear-halt", worker=worker))
                    self.assertEqual(calls[1:], [["/runtime/old/bin/tauceti", "workers", "clear-halt", "--help"]])
                del calls[:]
                with patch.object(host, "manager_process", return_value=process):
                    self.assertEqual(host.rpc(dict(action="clear-halt", worker="w1"))["cleared"], ["w1"])
                self.assertEqual(calls[2:], [["/runtime/old/bin/tauceti", "workers", "--config", config, command, "w1"]
                                             for command in ("clear-halt", "restart")])
            # With the manager's environment the worker's own clear runs in it, reported record or not.
            del calls[:]
            with patch.object(host, "manager_process", return_value=(["/runtime/old/bin/tauceti", "workers"], {})):
                self.assertEqual(host.rpc(dict(action="clear-halt", worker="w2"))["cleared"], ["w2"])
            self.assertIn(["/runtime/old/bin/tauceti", "workers", "--config", config, "clear-halt", "w2"], calls)

    def test_clear_halt_without_a_record_uses_the_runtime_the_manager_process_runs(self):
        # The manager started before Fleet recorded its runtime, and a live update has since moved
        # the installed link to another runtime.
        self.write_workers(w1="halted")
        secret = self.root / "token"
        secret.write_text("token-a\n")
        store.update_host(github_token_file=str(secret))
        calls = []

        def fake(args, **kwargs):
            calls.append([str(a) for a in args])
            return subprocess.CompletedProcess(args, 2 if args[-1] == "--help" else 0)

        argv = ["/runtime/old/bin/python", "/runtime/old/bin/tauceti", "workers", "--config", "w.toml", "manager"]
        with (
            patch.object(host, "run", side_effect=fake),
            patch.object(host, "executable", return_value="/runtime/new/bin/tauceti"),
            patch.object(host, "manager_process", return_value=(argv, dict(GH_TOKEN="token-a"))),
        ):
            host.rpc(dict(action="clear-halt"))
        self.assertEqual({c[0] for c in calls[1:]}, {"/runtime/old/bin/tauceti"})
        self.assertIn(["/runtime/old/bin/tauceti", "work", "--worker-id", "w1", "--clear-halt"], calls)
        del calls[:]
        # The live process outranks a record left by an earlier manager.
        store.atomic(store.state_dir() / "worker-manager.json",
                     dict(binary="/runtime/stale/bin/tauceti", github_token_sha256=host.token_digest("token-z")))
        with (
            patch.object(host, "run", side_effect=fake),
            patch.object(host, "manager_process", return_value=(argv, dict(GH_TOKEN="token-a"))),
        ):
            host.rpc(dict(action="clear-halt"))
        self.assertEqual({c[0] for c in calls[1:]}, {"/runtime/old/bin/tauceti"})
        (store.state_dir() / "worker-manager.json").unlink()
        del calls[:]
        with (
            patch.object(host, "run", side_effect=fake),
            patch.object(host, "executable", return_value="/runtime/new/bin/tauceti"),
            patch.object(host, "manager_process", return_value=None),
        ):
            with self.assertRaisesRegex(store.FleetError, "Cannot tell which worker runtime.*systemctl --user restart tauceti-fleet-workers.service"):
                host.rpc(dict(action="clear-halt"))
        self.assertEqual([c[0] for c in calls], ["systemctl"])

    @unittest.skipUnless(Path("/proc/self/cmdline").exists(), "needs /proc")
    def test_manager_process_reads_the_services_main_process(self):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", "workers"],
                                 env=dict(os.environ, GH_TOKEN="token-a"))
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        # A spawned child can still show its parent's command line for a moment after Popen returns.
        deadline = time.monotonic() + 10
        while b"time.sleep(30)" not in Path(f"/proc/{child.pid}/cmdline").read_bytes() and time.monotonic() < deadline:
            time.sleep(0.01)
        shown = subprocess.CompletedProcess([], 0, f"{child.pid}\n")
        with patch.object(host, "run", return_value=shown):
            argv, environ = host.manager_process()
        self.assertEqual(argv[1:], ["-c", "import time; time.sleep(30)", "workers"])
        self.assertEqual(environ["GH_TOKEN"], "token-a")
        read_bytes = Path.read_bytes

        def hidden_environ(path):
            if path.name == "environ":
                raise PermissionError(path)
            return read_bytes(path)

        with patch.object(host, "run", return_value=shown), patch.object(Path, "read_bytes", hidden_environ):
            self.assertEqual(host.manager_process(), (argv, None))
        with patch.object(host, "run", return_value=subprocess.CompletedProcess([], 0, "0\n")):
            self.assertIsNone(host.manager_process())

    def test_clear_halt_refuses_until_the_manager_has_read_a_replaced_token(self):
        self.write_workers(w1="halted")
        secret = self.root / "token"
        secret.write_text("token-a")
        store.update_host(github_token_file=str(secret))
        with patch.object(host, "executable", return_value="/runtime/old/bin/tauceti"), patch.object(host.os, "execv"):
            host.run_workers()
        secret.write_text("token-b")
        calls = []

        def fake(args, **kwargs):
            calls.append([str(a) for a in args])
            return subprocess.CompletedProcess(args, 0)

        with patch.object(host, "run", side_effect=fake), patch.object(host, "manager_process", return_value=None):
            with self.assertRaisesRegex(store.FleetError, "differs from the token the worker manager started with.*"
                                        "systemctl --user restart.*Workers in their own scopes keep running"):
                host.rpc(dict(action="clear-halt"))
            self.assertEqual([c[0] for c in calls], ["systemctl"])
            with patch.object(host, "executable", return_value="/runtime/old/bin/tauceti"), patch.object(host.os, "execv"):
                host.run_workers()
                self.assertEqual(os.environ["GH_TOKEN"], "token-b")
            self.assertEqual(host.rpc(dict(action="clear-halt"))["cleared"], ["w1"])

    def test_clear_halt_of_a_forgejo_halt_needs_no_manager_restart_for_a_replaced_github_token(self):
        self.write_workers(w1="halted", w2="halted", forgejo=("w2",))
        secret = self.root / "token"
        secret.write_text("token-a")
        store.update_host(github_token_file=str(secret))
        with patch.object(host, "executable", return_value="/runtime/old/bin/tauceti"), patch.object(host.os, "execv"):
            host.run_workers()
        secret.write_text("token-b")
        with (
            patch.object(host, "run", return_value=subprocess.CompletedProcess([], 0)),
            patch.object(host, "manager_process", return_value=None),
        ):
            with self.assertRaisesRegex(store.FleetError, "which w1 would restart with"):
                host.rpc(dict(action="clear-halt"))
            self.assertEqual(host.rpc(dict(action="clear-halt", worker="w2"))["cleared"], ["w2"])

    def test_worker_definitions_carry_the_shared_attempt_budget_and_its_overrides(self):
        import tomllib

        def generated():
            return tomllib.loads((store.config_dir() / "workers.toml").read_text())["workers"]

        name = "TAUCETI_SHARED_ATTEMPTS_DIR"
        attempts = store.state_dir() / "worker-attempts"
        store.update_host(max_workers=2, workers_enabled=True, worker_env={"OTHER": "1"})
        # The Worker manager replaces a surviving worker only when its definition changes, so the
        # default must change the definitions written before it, which held only worker_env.
        with patch.object(host, "worker_statuses", return_value=[]):
            host.set_worker_policy(dict(worker_env={name: ""}))
            self.assertEqual([s["env"] for s in generated()], [{name: "", "OTHER": "1"}] * 2)
            self.assertFalse(attempts.exists())
            host.set_worker_policy(dict(worker_env={name: "/elsewhere"}))
            self.assertEqual([s["env"][name] for s in generated()], ["/elsewhere"] * 2)
            self.assertFalse(attempts.exists())
            host.set_worker_policy(dict(worker_env={name: None}))
            specs = generated()
        self.assertEqual([s["env"] for s in specs], [{name: str(attempts), "OTHER": "1"}] * 2)
        self.assertEqual(attempts.stat().st_mode & 0o777, 0o700)

    def test_shared_attempt_default_waits_for_a_manager_with_graceful_restarts(self):
        import socket
        import threading
        import time
        from types import SimpleNamespace

        name = "TAUCETI_SHARED_ATTEMPTS_DIR"
        definitions = store.config_dir() / "workers.toml"
        path = store.state_dir() / "worker-runtime/manager.sock"
        path.parent.mkdir(parents=True, exist_ok=True)
        config = store.update_host(max_workers=2, workers_enabled=True)

        def generate(reply):
            # None: a socket file nobody answers on. "silent": a manager that never replies.
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
                server.bind(str(path))
                thread = None
                if reply is not None:
                    server.listen(1)
                if isinstance(reply, dict):

                    def serve():
                        connection, _ = server.accept()
                        with connection:
                            connection.recv(4096)
                            connection.sendall(json.dumps(reply).encode() + b"\n")

                    thread = threading.Thread(target=serve, daemon=True)
                    thread.start()
                with patch.object(host, "worker_statuses", return_value=[dict(alive=True)]):
                    host.worker_config(config)
                if thread:
                    thread.join(5)
            path.unlink()
            return definitions.read_text()

        # Definitions written before the default, which an older manager is running.
        definitions.parent.mkdir(parents=True, exist_ok=True)
        definitions.write_text('version = 1\n\n[[workers]]\nid = "fleet-legacy-1"\nagent = "claude"\n')
        for reply in (dict(ok=True), None):
            generated = generate(reply)
            self.assertNotIn("env", generated)
            self.assertEqual(generate(reply), generated)
            self.assertFalse((store.state_dir() / "worker-attempts").exists())
        self.assertIn(name, generate(dict(ok=True, graceful_restart=1)))
        # Once written, the default stays without asking the manager again.
        started = time.monotonic()
        self.assertIn(name, generate("silent"))
        self.assertLess(time.monotonic() - started, 4)
        # With no manager running, the installed runtime's manager meets any surviving worker.
        legacy = 'version = 1\n\n[[workers]]\nid = "fleet-legacy-1"\nagent = "claude"\n'
        for alive, protocol, written in (
            ([], "{}", True),
            ([dict(alive=True)], "{}", False),
            ([dict(alive=True)], '{"graceful_restart":1}', True),
        ):
            definitions.write_text(legacy)
            with (
                patch.object(host, "worker_statuses", return_value=alive),
                patch.object(host, "executable", return_value="tauceti"),
                patch.object(host, "run", return_value=SimpleNamespace(stdout=protocol)),
            ):
                host.worker_config(config)
            self.assertEqual(name in definitions.read_text(), written)

    def test_status_with_unreachable_uncached_host_does_not_invent_totals(self):
        entry = dict(machine_id="a", target="unreachable", profile="test")
        output = io.StringIO()
        with (
            patch.object(remote, "inventory", return_value={"missing": entry}),
            patch.object(remote, "call", side_effect=store.FleetError("offline")),
            patch("sys.stdout", output),
        ):
            self.assertEqual(main(["status", "--json"]), 1)
        result = json.loads(output.getvalue())
        self.assertEqual(result["missing"]["error"], "offline")
        self.assertNotIn("activity", result["missing"])

    def test_status_keeps_a_small_cache_for_unreachable_hosts(self):
        entry = dict(machine_id="a", target="host", profile="test")
        value = dict(machine_id="a", status=dict(active_worker_limit=2), activity=dict(available=False))
        with (
            patch.object(remote, "inventory", return_value={"host": entry}),
            patch.object(remote, "call", return_value=value),
            patch("sys.stdout", io.StringIO()),
        ):
            self.assertEqual(main(["status", "--json"]), 0)
        output = io.StringIO()
        with (
            patch.object(remote, "inventory", return_value={"host": entry}),
            patch.object(remote, "call", side_effect=store.FleetError("offline")),
            patch("sys.stdout", output),
        ):
            self.assertEqual(main(["status", "--json"]), 1)
        cached = json.loads(output.getvalue())["host"]
        self.assertTrue(cached["offline"])
        self.assertEqual(cached["status"]["active_worker_limit"], 2)

    def test_status_aggregates_prepared_summaries_and_deduplicates_host_aliases(self):
        entries = {
            name: dict(machine_id=identity, target=name)
            for name, identity in (("a", "one"), ("alias-a", "one"), ("b", "two"))
        }

        def prepared(target, payload, **kwargs):
            self.assertEqual(payload, dict(action="status"))
            self.assertEqual(kwargs["timeout"], 3)
            return dict(
                machine_id=entries[target]["machine_id"],
                activity=dict(available=True, summary=dict(source_id=entries[target]["machine_id"])),
            )

        output = io.StringIO()
        with (
            patch.object(remote, "inventory", return_value=entries),
            patch.object(remote, "call", side_effect=prepared),
            patch.object(activity, "combine_status", return_value=dict(available=False)) as combine,
            patch("sys.stdout", output),
        ):
            self.assertEqual(main(["status", "--json"]), 0)
        summaries = combine.call_args.args[0]
        self.assertEqual([v["summary"]["source_id"] for v in summaries], ["one", "two"])
        self.assertIn("_fleet", json.loads(output.getvalue()))

    def test_fleet_totals_skip_hosts_that_run_no_workers(self):
        entries = {name: dict(machine_id=name + "-id", target=name) for name in ("a", "b", "ci", "down")}
        values = dict(
            a=dict(workers_enabled=True, activity=dict(available=True, summary=dict(source_id="a"))),
            b=dict(workers_enabled=True, activity=dict(available=True, summary=dict(source_id="b"))),
            ci=dict(workers_enabled=False, activity=dict(available=False), status=dict(workers=[])),
            down=dict(workers_enabled=False, activity=dict(available=False), status=dict(workers=[dict(id="w")])),
        )

        def prepared(target, payload, **kwargs):
            return dict(values[target], machine_id=target + "-id")

        with (
            patch.object(remote, "inventory", return_value=entries),
            patch.object(remote, "call", side_effect=prepared),
            patch.object(activity, "combine_status", return_value=dict(available=False)) as combine,
            patch("sys.stdout", io.StringIO()),
        ):
            main(["status", "--json"])
        # The CI host is left out; a worker host without a summary stays a gap.
        self.assertEqual(
            [v.get("summary", {}).get("source_id") for v in combine.call_args.args[0]], ["a", "b", None]
        )
        self.assertFalse(cli.reports_activity(values["ci"]))
        self.assertTrue(cli.reports_activity(dict(error="unreachable")))

    def test_named_hosts_are_fetched_in_parallel_and_shown_side_by_side(self):
        entries = {name: dict(machine_id=name + "-id", target=name, aliases=[name * 2]) for name in ("a", "b", "c")}
        both_waiting = threading.Barrier(2, timeout=5)
        workers = dict(a=["running", "idle"], b=["verifying"])

        def prepared(target, payload, **kwargs):
            both_waiting.wait()  # Each host's reply waits for the other's request.
            if target == "b":
                raise store.FleetError("offline")
            states = workers[target]
            return dict(machine_id=target + "-id", max_workers=len(states), activity=dict(available=False),
                        status=dict(active_worker_limit=len(states), cpu_idle_fraction=0.5, error="controller failed",
                                    workers=[dict(id=str(i), state=s, alive=True) for i, s in enumerate(states)]))

        output = io.StringIO()
        with (
            patch.object(remote, "inventory", return_value=entries),
            patch.object(remote, "call", side_effect=prepared),
            patch("sys.stdout", output),
        ):
            self.assertEqual(main(["status", "a", "bb", "b"]), 1)  # bb is b's alias; b adds no column.
        text = output.getvalue()
        self.assertIn("Workers: 2 alive, 1 working, 1 idle or waiting; 1 of 2 hosts live", text)
        self.assertRegex(text, r"\n +a +bb\nReport +live +unreachable\nWorkers alive +2 +—\n")
        self.assertIn("bb: offline", text)
        self.assertIn("a: controller failed", text)
        self.assertIn("Fleet totals:", text)
        self.assertNotIn("Worker rounds:", text)  # No full per-host sections.

    def test_one_named_host_keeps_its_full_section(self):
        entry = dict(machine_id="a-id", target="a")
        value = dict(machine_id="a-id", activity=dict(available=False), status=dict(workers=[]))
        output = io.StringIO()
        with (
            patch.object(remote, "inventory", return_value=dict(a=entry, b=dict(entry, machine_id="b-id"))),
            patch.object(remote, "call", return_value=value) as call,
            patch("sys.stdout", output),
        ):
            self.assertEqual(main(["status", "a"]), 0)
        call.assert_called_once()
        self.assertIn("a:\nWorker rounds:", output.getvalue())
        self.assertNotIn("Fleet totals:", output.getvalue())
        self.assertNotIn("hosts live", output.getvalue())

    def test_ssh_target_cannot_inject_shell_options_or_commands(self):
        for target in ["-oProxyCommand=bad", "host;bad", "host$(bad)", "user@host/path", "host\ncommand"]:
            with self.assertRaises(store.FleetError):
                remote.validate_target(target)
        self.assertEqual(remote.validate_target("kim@ci-host"), "kim@ci-host")

    def test_atomic_worker_event_import_and_partial_tail(self):
        store.host_config()
        p = store.state_dir() / "worker-events.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        event = dict(
            version=1, machine_id="a", id="1", kind="pr_created", repository="TauCetiProject/TauCeti", pr=1, at=1
        )
        p.write_text(json.dumps(event) + "\n" + '{"partial":')
        self.assertEqual(len(store.export_events()), 1)
        self.assertEqual(len(store.export_events()), 1)
        p.write_text(json.dumps(event) + "\n" + json.dumps(dict(event, id="2", pr=2)) + "\n")
        self.assertEqual(len(store.export_events()), 2)

    def test_budget_reading_restates_settlements_and_rejects_corruption(self):
        path = self.root / "budget.jsonl"
        records = [
            dict(version=1, seq=1, timestamp=1, events=[dict(type="admit", id="a", worker="w", model="m")]),
            dict(version=1, seq=2, timestamp=2, events=[dict(type="settle", id="a", cost="4")]),
            dict(version=1, seq=3, timestamp=3, events=[dict(type="correction", id="a", cost="3")]),
        ]
        path.write_text("".join(json.dumps(r) + "\n" for r in records))
        self.assertEqual(report.settled_costs(path)[0], dict(id="a", worker="w", model="m", at=2, usd="3"))
        with path.open("a") as out:
            out.write("partial")
        with self.assertRaises(store.FleetError):
            report.settled_costs(path)
        for amount in ("NaN", "Infinity", "-1", "broken"):
            records[-1]["events"][0]["cost"] = amount
            path.write_text("".join(json.dumps(r) + "\n" for r in records))
            with self.assertRaises(store.FleetError):
                report.settled_costs(path)

    def test_empty_or_incomplete_reports_do_not_invent_zero_spending(self):
        empty = report.summarize([], now=1000)["reports"][-1]
        self.assertIsNone(empty["windows"]["3h"]["settled_api_usd"])
        self.assertIsNone(empty["current"]["pending_estimates_usd"])
        snap = dict(
            machine_id="a",
            observed_at=1000,
            instrumentation_started_at=900,
            events=[dict(id="x", kind="pr_created", at=950, repository="a/b", pr=1)],
            prs=[],
            costs=[],
            coverage_errors=[],
            spending_complete=False,
        )
        value = report.summarize([snap], now=1000)["reports"][0]
        self.assertEqual(value["pr_metadata_unknown"], 1)
        self.assertEqual(value["windows"]["3h"]["prs_originated"], 1)
        self.assertFalse(value["windows"]["3h"]["attribution_covers_window"])
        self.assertIsNone(value["windows"]["3h"]["settled_api_usd"])

    def test_release_archive_contains_only_code_and_manifest(self):
        import zipfile

        revision = "a" * 40
        with patch.object(remote, "source_revision", return_value=revision), \
                zipfile.ZipFile(io.BytesIO(remote.archive())) as zipped:
            self.assertIn("release.json", zipped.namelist())
            self.assertTrue(all(n.startswith("tauceti_fleet/") or n == "release.json" for n in zipped.namelist()))
            manifest = json.loads(zipped.read("release.json"))
            self.assertEqual(manifest, {"version": 1, "revision": revision})

    def test_duplicate_hosts_cannot_double_count_reports(self):
        pr = dict(
            repository="TauCetiProject/TauCeti",
            pr=1,
            state="closed",
            landed_at=900,
            observed_at=1000,
            lean_loc=dict(added=10, deleted=4, net=6),
            head_sha="a" * 40,
        )
        authored = dict(id="created", at=100, kind="pr_created", repository=pr["repository"], pr=1)
        assisted = dict(id="assisted", at=800, kind="pr_activity", repository=pr["repository"], pr=1)
        a = dict(
            machine_id="a",
            observed_at=1000,
            events=[authored],
            prs=[pr],
            costs=[dict(id="x", at=900, usd="2")],
            coverage_errors=[],
        )
        b = dict(machine_id="b", observed_at=1000, events=[assisted], prs=[pr], costs=[], coverage_errors=[])
        result = report.summarize([a, a, b], now=1000, windows={"3h": 10800})
        fleet = result["reports"][-1]["windows"]["3h"]
        self.assertEqual(fleet["prs_landed"], 1)
        self.assertEqual(fleet["prs_assisted"], 1)
        self.assertEqual(fleet["settled_api_usd"], "2")
        self.assertEqual(fleet["lean_loc"]["net"], 6)

    def test_closed_pr_without_landing_is_not_credited(self):
        snap = dict(
            machine_id="a",
            observed_at=1000,
            events=[dict(id="x", kind="pr_created", at=1, repository="a/b", pr=1)],
            prs=[dict(repository="a/b", pr=1, state="closed", landed_at=None)],
            costs=[],
            coverage_errors=[],
        )
        self.assertEqual(report.summarize([snap], now=1000)["reports"][-1]["windows"]["3h"]["prs_landed"], 0)

    def test_bors_requires_landed_head_and_matching_member(self):
        dbpath = self.root / "ci.sqlite"
        with closing(sqlite3.connect(dbpath)) as db, db:
            db.execute("CREATE TABLE merge_builds(repo,head_sha,members_json,landed)")
            db.execute("CREATE TABLE main_landings(repo,head_sha,landed_at)")
            db.execute(
                "INSERT INTO merge_builds VALUES (?,?,?,1)",
                ("TauCeti", "a" * 40, json.dumps([dict(pr=42, head_sha="b" * 40)])),
            )
            self.assertEqual(report.bors_landings(dbpath), {})
            db.execute("INSERT INTO main_landings VALUES (?,?,?)", ("TauCeti", "a" * 40, "2026-10-15T00:00:00Z"))
        known = report.bors_landings(dbpath)
        self.assertIn(("TauCetiProject/TauCeti", 42, "b" * 40), known)

    def test_base_refresh_reports_busy_image_owner_without_waiting(self):
        with (
            store.locked(store.data_dir() / "images/prepare.lock"),
            patch.object(vm, "prepare_tools"),
            self.assertRaisesRegex(store.FleetError, "already in progress"),
        ):
            vm.prepare_image(store.host_config())

    def test_download_does_not_replace_good_file_with_wrong_image(self):
        target = self.root / "disk"
        target.write_bytes(b"original")
        with patch("urllib.request.urlopen", return_value=io.BytesIO(b"wrong")):
            with self.assertRaisesRegex(store.FleetError, "checksum"):
                vm.download("https://example.invalid/image", target, "a" * 64)
        self.assertEqual(target.read_bytes(), b"original")

    def test_cloud_seed_is_data_not_shell_or_yaml_interpolation(self):
        directory = self.root / "seed"
        with patch.object(vm, "run", side_effect=lambda args, **_: Path(args[1]).touch()):
            vm.cloud_seed(directory, ["echo 'quoted'"], name="test")
        user = json.loads((directory / "user-data").read_text().split("\n", 1)[1])
        self.assertEqual(user["runcmd"], [["bash", "-euc", "echo 'quoted'"]])
        self.assertEqual((directory / "seed.iso").stat().st_mode & 0o077, 0)

    def test_controller_restart_adopts_existing_guest_without_second_registration(self):
        store.atomic(store.data_dir() / "images/prepared.json", dict(sha256="a" * 64))
        value = dict(unit="existing.service", instance="existing")
        store.atomic(store.state_dir() / "vm.json", value)
        with (
            patch.object(vm, "run", return_value=subprocess.CompletedProcess([], 0)),
            patch.object(vm.github, "jit_config") as jit,
        ):
            self.assertEqual(vm.start(store.host_config()), value)
            jit.assert_not_called()

    def test_generated_hooks_run_with_actions_shell_and_emit_json_lines(self):
        store.atomic(store.data_dir() / "images/prepared.json", dict(sha256="a" * 64))
        with (
            patch.object(vm, "run", return_value=subprocess.CompletedProcess([], 0)),
            patch.object(vm, "executable", side_effect=lambda name: name),
            patch.object(vm.github, "jit_config", return_value=(12, "test-jit")),
            patch.object(vm, "cloud_seed", return_value=self.root / "seed.iso") as seed,
        ):
            vm.start(store.host_config())
        commands = seed.call_args.args[1]
        hooks = [c for c in commands if c.startswith("printf %s ") and "/opt/hook-" in c]
        env_command = next(c for c in commands if "ACTIONS_RUNNER_HOOK_JOB_STARTED=" in c)
        for command, kind in zip(hooks, ("ci_started", "ci_completed"), strict=True):
            words = shlex.split(command)
            script, path = words[2], words[4].removesuffix(";")
            self.assertTrue(path.endswith(".sh"), path)
            self.assertIn(path, env_command)
            output = self.root / (kind + ".jsonl")
            hook = self.root / Path(path).name
            hook.write_text(
                script.replace("/dev/virtio-ports/org.tauceti.events", str(output)).replace(
                    "/usr/bin/python3", shlex.quote(sys.executable)
                )
            )
            subprocess.run(["bash", "-e", str(hook)], env={**os.environ, "GITHUB_RUN_ID": "42"}, check=True)
            raw = output.read_bytes()
            self.assertTrue(raw.endswith(b"\n"))
            self.assertEqual(len(raw.splitlines()), 1)
            notice = json.loads(raw)
            self.assertEqual(notice["kind"], kind)
            self.assertEqual(notice["run_id"], "42")

    def test_failed_ci_job_sets_persistent_cooldown(self):
        store.atomic(store.state_dir() / "pending-ci.json", [dict(run_id=42, runner_id=12)])
        job = dict(
            id=7,
            runner_id=12,
            status="completed",
            conclusion="failure",
            started_at="2026-10-15T00:00:00Z",
            completed_at="2026-10-15T00:01:00Z",
            steps=[dict(name="Resolve PR head", conclusion="failure")],
        )
        with (
            patch.object(host.github, "request", return_value=dict(jobs=[job])),
            patch.object(host.time, "time", return_value=1000),
        ):
            host.collect_ci_results(store.host_config())
        self.assertEqual(
            store.read(store.state_dir() / "ci-slot-backoff.json")["until"], report.timestamp(job["completed_at"]) + 900
        )
        self.assertEqual(store.read(store.state_dir() / "pending-ci.json"), [])

    def test_candidate_failure_does_not_withdraw_healthy_ci_capacity(self):
        self.assertFalse(
            host.ci_infrastructure_failure(
                dict(
                    conclusion="failure",
                    steps=[
                        dict(
                            name="Build exact candidate under bwrap with workflow-pinned audits, offline",
                            conclusion="failure",
                        )
                    ],
                )
            )
        )

    def test_cloud_init_prerequisite_failure_prevents_success_marker(self):
        directory = self.root / "seed"
        marker = self.root / "should-not-exist"
        with patch.object(vm, "run", side_effect=lambda args, **_: Path(args[1]).touch()):
            vm.cloud_seed(directory, ["false", "touch " + str(marker)], name="test")
        user = json.loads((directory / "user-data").read_text().split("\n", 1)[1])
        for command in user["runcmd"]:
            subprocess.run(command, check=False)
        self.assertFalse(marker.exists())

    def test_resource_probe_verifies_kernel_not_just_systemd_exit(self):
        fake = subprocess.CompletedProcess([], 0, stdout='{"cpu.weight":"100"}', stderr="")
        with patch.object(capabilities, "run", return_value=fake):
            with self.assertRaisesRegex(store.FleetError, "not enforced"):
                capabilities.resource_probe()


if __name__ == "__main__":
    unittest.main()
