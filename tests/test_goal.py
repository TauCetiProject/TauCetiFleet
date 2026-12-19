"""Fleet wiring for a goal: a named target list that workers read from the roadmap repository."""

import io
import os
import signal
import subprocess
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

import fleet_test_home  # noqa: F401  # isolates HOME, XDG and systemctl; keep before project imports

from tauceti_fleet import capabilities, focus, goal, host, remote, store, targets
from tauceti_fleet.cli import main
from tauceti_fleet.store import FleetError

SUPPORT = dict(version=1, roadmap_targets=1, targets_inspect=1, goal=1)
LIST = dict(schema="tauceti-target-list/v1", preamble="", areas=["Algebra"], items=[])


class Goals(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        environ = patch.dict(os.environ, {
            "TAUCETI_FLEET_CONFIG": str(self.root / "config"), "TAUCETI_FLEET_STATE": str(self.root / "state"),
            "TAUCETI_FLEET_DATA": str(self.root / "data"),
        })
        environ.start()
        self.addCleanup(environ.stop)
        store.update_host(github_account="operator", ci_allowed=False)
        for target, name, value in ((capabilities, "worker_protocol", SUPPORT), (targets, "running_manager", None),
                                    (targets, "inspect_file", LIST)):
            patcher = patch.object(target, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def specs(self):
        host.worker_config(store.host_config())
        return tomllib.loads((store.config_dir() / "workers.toml").read_text())["workers"]

    def test_set_show_and_clear(self):
        store.update_host(max_workers=2)
        plain = self.specs()
        self.assertIsNone(goal.configure({}, [])["goal"])
        self.assertEqual(goal.configure(dict(name="some-goal"), [])["goal"], dict(name="some-goal", only=False, rounds=[]))
        self.assertEqual([(s["goal"], "goal_only" in s) for s in self.specs()], [("some-goal", False)] * 2)
        self.assertTrue(goal.configure(dict(only=True), [])["goal"]["only"])
        self.assertEqual([(s["goal"], s["goal_only"]) for s in self.specs()], [("some-goal", True)] * 2)
        self.assertEqual(goal.configure({}, [])["goal"]["name"], "some-goal")
        self.assertIsNone(goal.configure(dict(clear=True), [])["goal"])
        self.assertEqual(self.specs(), plain)

    def test_changing_only_the_flag_rewrites_definitions_on_the_controller_pass(self):
        goal.configure(dict(name="some-goal"), [])
        store.update_host(workers_enabled=True, max_workers=2)
        written, calls = [], []

        def config_and_flip(config):
            calls.append(bool(config.get("goal_only")))
            if len(calls) == 1:
                goal.configure(dict(only=True), [])
            return ["a", "b"]

        handlers, ticks = {}, iter(range(10))  # one controller pass sleeps ten times

        def sleep(_):
            if next(ticks, None) is None:
                handlers[signal.SIGTERM]()

        with (
            patch.object(host.signal, "signal", side_effect=handlers.__setitem__),
            patch.object(host.time, "sleep", side_effect=sleep),
            patch.object(host, "cpu_sample", side_effect=[(n, n) for n in range(1, 10)]),
            patch.object(host, "resources", return_value=dict(cpus=8, memory_total=64 * 1024**3, memory_available=64 * 1024**3)),
            patch.object(host, "worker_memory", return_value=None),
            patch.object(host, "start_workers"),
            patch.object(host, "worker_statuses", return_value=[dict(id="a", state="running", roadmap_target="Algebra/x")]),
            patch.object(host, "worker_config", side_effect=config_and_flip),
            patch.object(host, "atomic", side_effect=lambda path, value: written.append((Path(path).name, value))),
        ):
            host.daemon()
        self.assertEqual(calls, [False, True])
        status = [v for name, v in written if name == "status.json"][-1]
        self.assertEqual(status["goal"], dict(name="some-goal", only=True, rounds=[dict(worker="a", item="Algebra/x")]))
        self.assertIsNone(status["roadmap_targets"])

    def test_refused_without_installed_or_live_support(self):
        with patch.object(capabilities, "worker_protocol", return_value=dict(version=1, roadmap_targets=1)):
            with self.assertRaisesRegex(FleetError, "no goal support"):
                goal.configure(dict(name="some-goal"), [])
        self.assertIsNone(store.host_config().get("goal"))
        reply = dict(ok=True, roadmap_targets=1, targets_inspect=1, graceful_restart=1,
                     config=str(store.config_dir() / "workers.toml"))
        with patch.object(targets, "running_manager", return_value="/old/bin/tauceti"), patch.object(host, "manager_ping", return_value=reply):
            with self.assertRaisesRegex(FleetError, "running worker manager lacks goal"):
                goal.configure(dict(name="some-goal"), [])
            reply["goal"] = 1
            goal.configure(dict(name="some-goal"), [])
        goal.configure(dict(name="some-goal"), [])
        with patch.object(targets, "running_manager", return_value="/old/bin/tauceti"), patch.object(host, "manager_ping", return_value={}):
            with self.assertRaises(FleetError):
                host.worker_config(store.host_config())
            with self.assertRaisesRegex(FleetError, "running worker manager"):
                goal.configure(dict(clear=True), [])
        with patch.object(capabilities, "worker_protocol", return_value={}):
            self.assertIsNone(goal.configure(dict(clear=True), [])["goal"])

    def test_worker_policy_changes_need_support_while_a_goal_is_set(self):
        goal.configure(dict(name="some-goal"), [])
        store.update_host(max_workers=2)
        with patch.object(goal, "support", side_effect=FleetError("old manager")):
            with self.assertRaisesRegex(FleetError, "old manager"):
                host.set_worker_policy(dict(maximum=3))
            self.assertEqual(host.set_worker_policy(dict(maximum=1))["max_workers"], 1)

    def test_exclusive_with_a_target_list(self):
        targets.configure(dict(text="<!-- tauceti-targets:v1 -->\n"), [])
        with self.assertRaisesRegex(FleetError, r"targets HOST --clear"):
            goal.configure(dict(name="some-goal"), [])
        targets.configure(dict(clear=True), [])
        goal.configure(dict(name="some-goal"), [])
        with self.assertRaisesRegex(FleetError, r"goal HOST --clear"):
            targets.configure(dict(text="<!-- tauceti-targets:v1 -->\n"), [])
        self.assertIsNone(store.host_config()["roadmap_targets"])

    def test_bad_names_refused(self):
        for name in ("", "a/b", "../x", ".hidden", "-x", "a b", "a.b", 3):
            with self.subTest(name=name), self.assertRaises(FleetError):
                goal.configure(dict(name=name), [])
        with self.assertRaisesRegex(FleetError, "no goal"):
            goal.configure(dict(only=True), [])
        self.assertIsNone(store.host_config().get("goal"))

    def test_focus_is_not_applied_under_a_goal(self):
        store.update_host(roadmap_focus=dict(percent=20, areas=["PDE"]))
        result = goal.configure(dict(name="some-goal"), [])
        self.assertTrue(any("not applied" in note for note in result["notes"]))
        self.assertIn("goal HOST --clear", focus.described(store.host_config()["roadmap_focus"])["note"])

    def test_doctor_blocks_without_goal_support(self):
        config = dict(machine_id="test", ci_allowed=False, ci_memory_gib=64, ci_vcpus=32, ci_disk_gib=100, goal="some-goal")
        for protocol, expected in ((dict(version=1), "blocked"), (dict(version=1, goal=1), "ok")):
            with (
                tempfile.TemporaryDirectory() as tmp,
                patch.object(capabilities, "worker_protocol", return_value=protocol),
                patch.object(capabilities, "resources", return_value=dict(cpus=64, memory_total=128 * 1024**3, memory_available=128 * 1024**3)),
                patch.object(capabilities, "run", side_effect=lambda args, **_: subprocess.CompletedProcess(args, 0, "0")),
                patch.object(capabilities, "executable", return_value="/fake/tool"),
                patch.object(capabilities.os, "open", side_effect=PermissionError),
                patch.object(capabilities, "data_dir", return_value=Path(tmp)),
                patch.object(capabilities, "state_dir", return_value=Path(tmp)),
            ):
                checks = capabilities.doctor(config, probe=False)["checks"]
            self.assertEqual(next(c for c in checks if c["name"] == "goal")["status"], expected)
        self.assertNotIn("goal", [c["name"] for c in capabilities.doctor(dict(config, goal=None), probe=False)["checks"]])

    def test_cli_sends_name_flag_and_clear_and_shows_the_goal(self):
        entry = dict(target="machine", machine_id="one")
        reply = dict(goal=dict(name="some-goal", only=True, rounds=[]), notes=[])
        with (
            patch.object(remote, "inventory", return_value={"test": entry}),
            patch.object(remote, "resolve", return_value=entry),
            patch.object(remote, "call", return_value=reply) as call,
            patch("sys.stdout", new=io.StringIO()) as out,
        ):
            self.assertEqual(main(["goal", "test", "some-goal", "--only"]), 0)
            self.assertEqual(call.call_args.args[1], dict(action="goal", name="some-goal", only=True))
            self.assertIn("Goal: some-goal, only its items", out.getvalue())
            main(["goal", "test", "--no-only"])
            self.assertEqual(call.call_args.args[1], dict(action="goal", only=False))
            main(["goal", "test", "--clear"])
            self.assertEqual(call.call_args.args[1], dict(action="goal", clear=True))
            main(["goal", "test"])
            self.assertEqual(call.call_args.args[1], dict(action="goal"))
        with patch("sys.stderr", new=io.StringIO()), patch.object(remote, "inventory", return_value={"test": entry}), \
                patch.object(remote, "resolve", return_value=entry), patch.object(remote, "call") as call:
            self.assertEqual(main(["goal", "test", "some-goal", "--clear"]), 1)
            call.assert_not_called()

    def test_status_line(self):
        rounds = [dict(worker="w1", item="Algebra/x")]
        self.assertEqual(goal.summary_lines(dict(name="g", only=False, rounds=rounds)),
                         ["Goal: g", "  Rounds in progress: w1 Algebra/x"])
        self.assertIsNone(goal.status(dict(goal=None), rounds))


if __name__ == "__main__":
    unittest.main()
