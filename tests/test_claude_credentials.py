import contextlib
import fcntl
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

import fleet_test_home  # noqa: F401  # isolates HOME, XDG and systemctl; keep before project imports

from tauceti_fleet import capabilities, claude_credentials, cli, host, hostos, remote, store

hostos.MACOS = False

DAY = 86400
TOKEN = "sk-ant-oat01-setup-token"


def login(refresh="refresh-1", **extra):
    return {"claudeAiOauth": dict(accessToken="access-1", refreshToken=refresh, expiresAt=1, subscriptionType="max", **extra)}


class ClaudeCredentials(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        environ = patch.dict(os.environ, {"TAUCETI_FLEET_" + name.upper(): str(self.root / name) for name in ("config", "state", "data")})
        environ.start()
        self.addCleanup(environ.stop)
        service = patch.object(host, "install_service")
        service.start()
        self.addCleanup(service.stop)
        self.saved = time.time() - 100 * DAY
        self.files = {}
        for name, text in (("gh", "gh-secret"), ("token", TOKEN + "\n"), ("usage", json.dumps(login()))):
            self.files[name] = self.root / name
            self.write(name, text)
        os.utime(self.files["token"], (self.saved, self.saved))

    def write(self, name, text):
        self.files[name].write_text(text)
        self.files[name].chmod(0o600)

    def add(self, **changes):
        shape = dict(github_account="operator", github_token_file=str(self.files["gh"]), claude_billing="subscription",
                     claude_token_file=str(self.files["token"]), claude_usage_credentials_file=str(self.files["usage"]))
        store.atomic(store.config_dir() / "profiles.json", {"p": {k: v for k, v in dict(shape, **changes).items() if v is not None}})
        payload = remote.profile("p")
        return payload, host.configure(dict(payload, profile="p", ci_allowed=False))

    def workers(self):
        host.worker_config(store.host_config())
        text = (store.config_dir() / "workers.toml").read_text()
        return text, tomllib.loads(text)["workers"]

    def test_token_and_usage_login_reach_workers_as_private_files(self):
        store.update_host(max_workers=2, forgejo_workers=1, worker_env={"A": "1"})
        payload, result = self.add()
        self.assertEqual(payload["credentials"]["claude_token_file"], TOKEN)
        secrets = store.config_dir() / "secrets"
        stored = json.loads((secrets / "claude/.credentials.json").read_text())["claudeAiOauth"]
        self.assertEqual(stored, dict(accessToken=TOKEN, expiresAt=int((self.files["token"].stat().st_mtime + 365 * DAY) * 1000),
                                      scopes=["user:inference"], subscriptionType="max"))
        self.assertEqual(json.loads((secrets / "claude-usage/.credentials.json").read_text())["claudeAiOauth"], login()["claudeAiOauth"])
        for path in (secrets, secrets / "claude", secrets / "claude-usage", secrets / "claude/.credentials.json",
                     secrets / "claude-usage/.credentials.json", secrets / "claude-usage/transferred.json"):
            self.assertEqual(path.stat().st_mode & 0o077, 0, path)
        text, workers = self.workers()
        self.assertEqual(len(workers), 2)
        shared = {host.SHARED_ATTEMPTS_ENV: str(store.state_dir() / "worker-attempts")}
        for worker in workers:
            self.assertEqual(worker["env"], {**shared, "A": "1", "CLAUDE_CONFIG_DIR": str(secrets / "claude"),
                                             "TAUCETI_CLAUDE_USAGE_CREDENTIALS": str(secrets / "claude-usage/.credentials.json")})
            self.assertIs(worker["auto_refresh"], True)
        self.assertFalse({"github", "forgejo", "new_pr_forge"} & set(workers[0]))
        self.assertEqual((workers[1]["github"], workers[1]["forgejo"], workers[1]["new_pr_forge"]), (False, True, "forgejo"))
        status = dict(claude_credentials=claude_credentials.report(store.host_config()), status={})
        clear = text + (store.config_dir() / "host.json").read_text() + json.dumps([result, status])
        for secret in (TOKEN, "access-1", "refresh-1"):
            self.assertNotIn(secret, clear)

        self.add(claude_usage_credentials_file=None)
        worker = self.workers()[1][0]
        self.assertEqual(worker["env"], {**shared, "A": "1", "CLAUDE_CONFIG_DIR": str(secrets / "claude")})
        self.assertNotIn("auto_refresh", worker)
        self.add(claude_token_file=None, claude_usage_credentials_file=None)
        worker = self.workers()[1][0]
        self.assertEqual(worker["env"], {**shared, "A": "1"})
        self.assertNotIn("auto_refresh", worker)

    def test_slots_that_ran_with_another_credential_directory_refuse_the_token(self):
        store.update_host(max_workers=2)
        self.add(claude_billing=None, claude_token_file=None, claude_usage_credentials_file=None)
        first, second = (w["id"] for w in self.workers()[1])
        ran = store.state_dir() / "workers" / f"{first}.json"
        ran.parent.mkdir(parents=True)
        ran.write_text(json.dumps(dict(id=first)))
        with self.assertRaisesRegex(store.FleetError, f"Worker slots {first} have run") as refused:
            self.add()
        self.assertNotIn(second, str(refused.exception))
        self.assertFalse((store.config_dir() / "secrets/claude").exists())
        self.assertIsNone(store.host_config().get("claude_token_file"))

        ran.unlink()
        self.add()
        self.workers()
        ran.write_text(json.dumps(dict(id=first)))
        self.add()
        # Removing the keys from a subscription host would leave the slot on the transferred login.
        with self.assertRaisesRegex(store.FleetError, f"Worker slots {first} have run.*tauceti-creds-source") as refused:
            self.add(claude_token_file=None, claude_usage_credentials_file=None)
        self.assertNotIn(second, str(refused.exception))
        self.assertTrue(store.host_config().get("claude_token_file"))
        # An API-billed worker authenticates with its key, whatever its slot ran with, and keeps that source:
        # rendered and run under API billing, the slot still refuses a subscription without the keys.
        self.add(claude_billing=None, claude_token_file=None, claude_usage_credentials_file=None)
        self.workers()
        with self.assertRaisesRegex(store.FleetError, f"Worker slots {first} have run") as refused:
            self.add(claude_token_file=None, claude_usage_credentials_file=None)
        self.assertNotIn(second, str(refused.exception))
        self.add()
        # A slot that has not run yet under an API render first runs with the host's own login.
        self.add(claude_billing=None, claude_token_file=None, claude_usage_credentials_file=None)
        self.workers()
        (ran.parent / f"{second}.json").write_text(json.dumps(dict(id=second)))
        with self.assertRaisesRegex(store.FleetError, f"Worker slots {second} have run"):
            self.add()
        (ran.parent / f"{second}.json").unlink()
        self.add()
        ran.unlink()
        self.add(claude_token_file=None, claude_usage_credentials_file=None)
        self.assertIsNone(store.host_config().get("claude_token_file"))
        self.assertNotIn("CLAUDE_CONFIG_DIR", self.workers()[1][0].get("env", {}))

    def test_rewriting_definitions_reads_them_back_only_for_a_slot_the_record_lacks(self):
        store.update_host(max_workers=2)
        self.add()
        first, second = (w["id"] for w in self.workers()[1])
        sources = store.state_dir() / "claude-sources.json"
        self.assertEqual(set(json.loads(sources.read_text())), {first, second})
        store.update_host(max_open_prs=9)
        with patch("tomllib.loads", side_effect=tomllib.loads) as loads:
            host.worker_config(store.host_config())
        self.assertEqual(loads.call_count, 0)
        # A record written before a slot existed falls back to the definitions on disk for it.
        sources.write_text(json.dumps({first: None}))
        store.update_host(max_open_prs=10)
        with patch("tomllib.loads", side_effect=tomllib.loads) as loads:
            host.worker_config(store.host_config())
        self.assertEqual(loads.call_count, 1)
        self.assertEqual(json.loads(sources.read_text()), {first: str(store.config_dir() / "secrets/claude"),
                                                           second: str(store.config_dir() / "secrets/claude")})

    def test_a_slot_the_manager_retired_keeps_its_pin_until_its_own_reset(self):
        self.retired_slot_keeps_its_pin(store.data_dir() / "worker-data/root")

    def test_a_retired_slot_keeps_its_pin_under_the_per_user_data_root(self):
        # Workers that ran before Fleet's root existed: with no explicit root in the definitions, Worker keeps
        # ~/.local/share/tauceti while that holds state and Fleet's root holds none, at the passwd home.
        home = self.root / "login"
        with patch.dict(os.environ, HOME=str(self.root / "elsewhere")), patch.object(capabilities, "login_home", return_value=home):
            os.environ.pop("XDG_DATA_HOME", None)
            (home / ".local/share/tauceti/state").mkdir(parents=True)
            self.retired_slot_keeps_its_pin(home / ".local/share/tauceti")
        self.assertFalse((store.data_dir() / "worker-data/root/state").exists())

    def test_a_retired_slot_keeps_its_pin_under_the_workers_own_xdg_data_home(self):
        # The manager lays the definitions' env over its own environment, so an XDG_DATA_HOME set only in
        # worker_env places the per-user root, whatever the controller's says.
        worker = self.root / "worker-xdg"
        (worker / "tauceti/state").mkdir(parents=True)
        with patch.dict(os.environ, XDG_DATA_HOME=str(self.root / "controller-xdg")), \
                patch.object(capabilities, "login_home", return_value=self.root / "login"):
            self.retired_slot_keeps_its_pin(worker / "tauceti", XDG_DATA_HOME=str(worker))

    def test_a_retired_slot_keeps_its_pin_when_worker_env_empties_xdg_data_home(self):
        # An empty XDG_DATA_HOME in worker_env replaces the one the workers would inherit, and Worker then
        # takes the per-user root at the passwd home.
        login, inherited = self.root / "login", self.root / "controller-xdg"
        for root in (login / ".local/share/tauceti", inherited / "tauceti"):
            (root / "state").mkdir(parents=True)
        with patch.dict(os.environ, XDG_DATA_HOME=str(inherited)), patch.object(capabilities, "login_home", return_value=login):
            self.retired_slot_keeps_its_pin(login / ".local/share/tauceti", XDG_DATA_HOME="")

    def test_the_worker_data_root_is_the_one_worker_selects(self):
        fleet, user, explicit = store.data_dir() / "worker-data/root", self.root / "xdg/tauceti", self.root / "explicit"
        login, worker = self.root / "login", self.root / "worker-xdg"
        with patch.dict(os.environ, XDG_DATA_HOME=str(self.root / "xdg")), patch.object(capabilities, "login_home", return_value=login):
            self.assertEqual(capabilities.worker_data_root({}), fleet)
            (user / "state").mkdir(parents=True)
            self.assertEqual(capabilities.worker_data_root({}), user)
            self.assertEqual(capabilities.worker_data_root(dict(TAUCETI_LEGACY_DATA_ROOT=str(explicit))), explicit)
            # The definitions' XDG_DATA_HOME replaces the inherited one; an empty one selects the passwd home.
            (worker / "tauceti/state").mkdir(parents=True)
            self.assertEqual(capabilities.worker_data_root(dict(XDG_DATA_HOME=str(worker))), worker / "tauceti")
            self.assertEqual(capabilities.worker_data_root(dict(XDG_DATA_HOME="")), fleet)
            (login / ".local/share/tauceti/state").mkdir(parents=True)
            self.assertEqual(capabilities.worker_data_root(dict(XDG_DATA_HOME="")), login / ".local/share/tauceti")
            # Once Fleet's root holds state, Worker selects it.
            (fleet / "state").mkdir(parents=True)
            self.assertEqual(capabilities.worker_data_root({}), fleet)
            self.assertEqual(capabilities.worker_data_root(dict(XDG_DATA_HOME=str(worker))), fleet)
            (fleet / "state").rmdir()
            # Worker ignores a relative XDG_DATA_HOME, and finds the default at the passwd home, not $HOME.
            with patch.dict(os.environ, XDG_DATA_HOME="xdg", HOME=str(self.root)):
                self.assertEqual(capabilities.worker_data_root({}), login / ".local/share/tauceti")
            # On a Mac the default is the login home's Application Support; an absolute XDG_DATA_HOME still replaces it.
            with patch.object(hostos, "MACOS", True):
                mac = login / "Library/Application Support/tauceti/data"
                self.assertEqual(capabilities.worker_data_root(dict(XDG_DATA_HOME="")), fleet)
                (mac / "state").mkdir(parents=True)
                self.assertEqual(capabilities.worker_data_root(dict(XDG_DATA_HOME="")), mac)
                self.assertEqual(host.worker_store_paths(dict(worker_env=dict(XDG_DATA_HOME="")))[0], mac)
                self.assertEqual(capabilities.worker_data_root(dict(XDG_DATA_HOME=str(worker))), worker / "tauceti")
            # A state that is a symbolic link loop counts as none, in either root.
            (fleet / "state").symlink_to("state")
            self.assertEqual(capabilities.worker_data_root({}), user)
            (user / "state").rmdir()
            (user / "state").symlink_to("state")
            self.assertEqual(capabilities.worker_data_root({}), fleet)

    def retired_slot_keeps_its_pin(self, root, **worker_env):
        """Two slots run with the token, keeping their isolated homes under the worker data root `root`, the
        pool shrinks to one and the manager removes slot 2's status file; slot 2 stays pinned until its own reset.
        `worker_env` is the host's, which every definition's env table carries."""
        store.update_host(max_workers=2, **(dict(worker_env=worker_env) if worker_env else {}))
        self.add()
        first, second = (w["id"] for w in self.workers()[1])
        statuses = store.state_dir() / "workers"
        statuses.mkdir(parents=True)

        def run(wid):
            # What a slot's first run leaves: its status file and, in its isolated home, the source marker.
            (statuses / f"{wid}.json").write_text(json.dumps(dict(id=wid)))
            marker = root / "state" / wid / "home/.claude/.tauceti-creds-source"
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text(str(store.config_dir() / "secrets/claude"))
            return marker

        def reset(wid, marker):
            # The README's reset: the copied credential, the marker and the status file.
            marker.unlink()
            (statuses / f"{wid}.json").unlink(missing_ok=True)

        markers = {wid: run(wid) for wid in (first, second)}
        # Drained to one slot: the manager stops the second and removes its status file, not its home.
        store.update_host(max_workers=1)
        self.assertEqual([w["id"] for w in self.workers()[1]], [first])
        (statuses / f"{second}.json").unlink()
        host_login = dict(claude_token_file=None, claude_usage_credentials_file=None)
        with self.assertRaisesRegex(store.FleetError, f"Worker slots {first}, {second} have run") as refused:
            self.add(**host_login)
        self.assertIn(f"{root}/state/<slot>/home/.claude", str(refused.exception))
        reset(first, markers[first])
        with self.assertRaisesRegex(store.FleetError, f"Worker slots {second} have run") as refused:
            self.add(**host_login)
        self.assertNotIn(first, str(refused.exception))
        # Regrown under API billing, the retired slot keeps the source it was seeded from.
        self.add(claude_billing=None, **host_login)
        store.update_host(max_workers=2)
        self.assertEqual(len(self.workers()[1]), 2)
        with self.assertRaisesRegex(store.FleetError, f"Worker slots {second} have run"):
            self.add(**host_login)
        reset(second, markers[second])
        self.add(**host_login)
        self.assertNotIn("CLAUDE_CONFIG_DIR", self.workers()[1][1].get("env", {}))

    def test_repeated_add_keeps_a_login_the_host_has_renewed(self):
        self.add()
        held = store.config_dir() / "secrets/claude-usage/.credentials.json"
        store.atomic(held, login("refresh-2"))
        store.update_host(workers_enabled=True)
        self.add()
        self.assertEqual(json.loads(held.read_text())["claudeAiOauth"], login("refresh-2")["claudeAiOauth"])
        self.write("usage", json.dumps(login("refresh-of-a-new-sign-in")))
        self.write("token", "sk-ant-oat01-next")
        self.add()
        self.assertEqual(json.loads(held.read_text())["claudeAiOauth"], login("refresh-of-a-new-sign-in")["claudeAiOauth"])
        token = json.loads((held.parent.parent / "claude/.credentials.json").read_text())["claudeAiOauth"]
        self.assertEqual((token["accessToken"], token["subscriptionType"]), ("sk-ant-oat01-next", "max"))
        # The same login in other formatting, or with other metadata, is not a new sign-in.
        store.atomic(held, login("refresh-3"))
        self.write("usage", json.dumps(login("refresh-of-a-new-sign-in", rateLimitTier="x"), indent=4))
        self.add()
        self.assertEqual(json.loads(held.read_text())["claudeAiOauth"], login("refresh-3")["claudeAiOauth"])
        self.files["usage"].unlink()
        self.add()
        self.assertTrue(held.is_file())
        with self.assertRaisesRegex(store.FleetError, "Drain"):
            self.add(claude_usage_credentials_file=None)

    def test_replacing_a_login_waits_for_a_renewal_in_progress(self):
        self.add()
        held = store.config_dir() / "secrets/claude-usage/.credentials.json"
        self.write("usage", json.dumps(login("refresh-of-a-new-sign-in")))
        payload = remote.profile("p")
        # The worker's lock name, held as a renewal of the old login holds it across its token exchange.
        with held.with_name(".credentials.json.refresh.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            replacing = threading.Thread(target=host.configure, args=(dict(payload, profile="p", ci_allowed=False),))
            replacing.start()
            time.sleep(0.5)
            store.atomic(held, login("refresh-2"))
            fcntl.flock(lock, fcntl.LOCK_UN)
        replacing.join(10)
        self.assertEqual(json.loads(held.read_text())["claudeAiOauth"], login("refresh-of-a-new-sign-in")["claudeAiOauth"])

    def test_a_sign_in_on_the_host_restarts_the_login_lifetime(self):
        now = time.time()
        os.utime(self.files["usage"], (now - 30 * DAY, now - 30 * DAY))
        self.add()
        held = store.config_dir() / "secrets/claude-usage/.credentials.json"

        def usage():
            entry = next(e for e in claude_credentials.report(store.host_config()) if e["name"] == "claude-usage-login")
            return entry["status"], entry["evidence"]

        self.assertEqual(usage(), ("blocked", "usage login stopped renewing 2 days ago"))
        store.atomic(held, login("refresh-of-a-host-sign-in"))
        os.utime(held, (now + 5, now + 5))
        self.assertEqual(usage(), ("ok", "usage login renews for another 28 days"))
        # A later renewal by a worker writes its success marker after the login.
        store.atomic(held, login("refresh-2"))
        renewed = held.with_name(".credentials.json.refresh.last-success")
        store.atomic(renewed, {"at": now + 10})
        for path in (held, renewed):
            os.utime(path, (now + 10, now + 10))
        self.assertEqual(usage(), ("ok", "usage login renews for another 28 days"))
        self.add()
        self.assertEqual(json.loads(held.read_text())["claudeAiOauth"], login("refresh-2")["claudeAiOauth"])

    def test_a_usage_login_goes_to_one_host(self):
        self.add()
        failing = set()

        def call(target, payload, expected_machine_id=None, **_):
            machine = "machine-" + target
            self.assertIn(expected_machine_id, (None, machine))
            if payload["action"] == "configure" and target in failing:
                # The host may have installed the login before its reply was lost.
                raise store.FleetError("Remote host did not return a fleet response")
            return dict(machine_id=machine, profile="p", ci_enrolled=False)

        def add(target):
            return remote.add(target, profile_name="p")

        with patch.object(remote, "deploy"), patch.object(remote, "call", side_effect=call):
            add("a")
            add("a")
            with self.assertRaisesRegex(store.FleetError, "transferred to a. Sign in once per host"):
                add("b")
            self.write("usage", json.dumps(login(), indent=2, sort_keys=True))
            with self.assertRaisesRegex(store.FleetError, "transferred to a"):
                add("b")
            self.write("usage", json.dumps(login("refresh-of-a-sign-in-for-b")))
            failing.add("c")
            with self.assertRaisesRegex(store.FleetError, "did not return"):
                add("c")
            with self.assertRaisesRegex(store.FleetError, "transferred to machine-c"):
                add("b")
            self.write("usage", json.dumps(login("refresh-of-a-second-sign-in-for-b")))
            add("b")
            with self.assertRaisesRegex(store.FleetError, "transferred to b"):
                add("a")
            self.files["usage"].unlink()
            add("a")

    def test_signing_in_on_the_host_survives_a_renewal_before_any_report(self):
        now = time.time()
        os.utime(self.files["usage"], (now - 30 * DAY, now - 30 * DAY))
        self.add()
        held = store.config_dir() / "secrets/claude-usage/.credentials.json"
        script = "import json, os, sys; open(os.environ['CLAUDE_CONFIG_DIR'] + '/.credentials.json', 'w').write(sys.argv[1])"
        with self.assertRaisesRegex(store.FleetError, "left no login"):
            claude_credentials.sign_in([sys.executable, "-c", "raise SystemExit(1)"])
        self.assertEqual(json.loads(held.read_text())["claudeAiOauth"], login()["claudeAiOauth"])
        claude_credentials.sign_in([sys.executable, "-c", script, json.dumps(login("refresh-of-a-host-sign-in"))])
        self.assertEqual(json.loads(held.read_text())["claudeAiOauth"], login("refresh-of-a-host-sign-in")["claudeAiOauth"])
        self.assertEqual(held.stat().st_mode & 0o077, 0)
        # A worker renews before Fleet reports: the login, then its success marker.
        store.atomic(held, login("refresh-2"))
        store.atomic(held.with_name(".credentials.json.refresh.last-success"), {"at": now})
        entry = next(e for e in claude_credentials.report(store.host_config()) if e["name"] == "claude-usage-login")
        self.assertEqual((entry["status"], entry["evidence"]), ("ok", "usage login renews for another 28 days"))
        self.add()
        self.assertEqual(json.loads(held.read_text())["claudeAiOauth"], login("refresh-2")["claudeAiOauth"])

    def test_status_does_not_wait_for_a_renewal_in_progress(self):
        self.add()
        held = store.config_dir() / "secrets/claude-usage/.credentials.json"
        replies = []
        # Status also looks for usage readings under Worker's per-user data root, at the passwd home.
        with held.with_name(".credentials.json.refresh.lock").open("a") as lock, \
                patch.object(capabilities, "login_home", return_value=self.root / "login"):
            fcntl.flock(lock, fcntl.LOCK_EX)
            reading = threading.Thread(target=lambda: replies.append(host.rpc(dict(action="status"))))
            reading.start()
            reading.join(5)
            self.assertFalse(reading.is_alive())
        entries = {e["name"]: e["status"] for e in replies[0]["claude_credentials"]}
        self.assertEqual(entries, {"claude-setup-token": "ok", "claude-usage-login": "ok"})

    def test_a_retry_after_a_lost_transfer_record_keeps_the_renewed_login(self):
        self.add()
        held = store.config_dir() / "secrets/claude-usage/.credentials.json"
        self.write("usage", json.dumps(login("refresh-of-a-new-sign-in")))
        write = claude_credentials.atomic

        def full(path, value):
            if Path(path).name == "transferred.json":
                raise OSError(28, "No space left on device")
            write(path, value)

        with patch.object(claude_credentials, "atomic", side_effect=full), self.assertRaises(OSError):
            self.add()
        # A worker renews the installed login, keeping the file's other keys.
        renewed = json.loads(held.read_text())
        renewed["claudeAiOauth"]["refreshToken"] = "refresh-2"
        store.atomic(held, renewed)
        self.add()
        self.assertEqual(json.loads(held.read_text())["claudeAiOauth"]["refreshToken"], "refresh-2")
        recorded = json.loads(held.with_name("transferred.json").read_text())
        self.assertEqual(recorded["sha256"], claude_credentials.fingerprint(json.dumps(login("refresh-of-a-new-sign-in"))))

    def test_a_retry_after_a_lost_transfer_record_keeps_a_later_host_sign_in(self):
        self.add()
        held = store.config_dir() / "secrets/claude-usage/.credentials.json"
        now = time.time()
        self.write("usage", json.dumps(login("refresh-of-a-new-sign-in")))
        os.utime(self.files["usage"], (now - 30 * DAY, now - 30 * DAY))
        write = claude_credentials.atomic

        def full(path, value):
            if Path(path).name == "transferred.json":
                raise OSError(28, "No space left on device")
            write(path, value)

        with patch.object(claude_credentials, "atomic", side_effect=full), self.assertRaises(OSError):
            self.add()
        script = "import os, sys; open(os.environ['CLAUDE_CONFIG_DIR'] + '/.credentials.json', 'w').write(sys.argv[1])"
        claude_credentials.sign_in([sys.executable, "-c", script, json.dumps(login("refresh-of-a-host-sign-in"))])
        self.add()
        self.assertEqual(json.loads(held.read_text())["claudeAiOauth"]["refreshToken"], "refresh-of-a-host-sign-in")
        entry = next(e for e in claude_credentials.report(store.host_config()) if e["name"] == "claude-usage-login")
        self.assertEqual((entry["status"], entry["evidence"]), ("ok", "usage login renews for another 28 days"))

    def test_a_worker_environment_that_clashes_with_the_credentials_is_not_saved(self):
        self.add()
        for environment, message in (
            ({"TAUCETI_CLAUDE_USAGE_CREDENTIALS": "/elsewhere"}, "must not set TAUCETI_CLAUDE_USAGE_CREDENTIALS"),
            ({f"A{n}": "x" * 4089 for n in range(4)}, "exceed 16 KB"),
        ):
            with self.assertRaisesRegex(store.FleetError, message):
                host.rpc(dict(action="workers", worker_env=environment))
            self.assertFalse(store.host_config().get("worker_env"))

    def test_the_worker_env_limit_counts_the_credential_paths_and_shared_attempts(self):
        def sized(total):
            # Four variables A0..A3 whose name=value entries take `total` bytes in all.
            values = [(total - 16) // 4 + (n < (total - 16) % 4) for n in range(4)]
            return {f"A{n}": "x" * v for n, v in enumerate(values)}

        secrets = store.config_dir() / "secrets"
        added = {host.SHARED_ATTEMPTS_ENV: str(store.state_dir() / "worker-attempts"),
                 "CLAUDE_CONFIG_DIR": str(secrets / "claude"),
                 "TAUCETI_CLAUDE_USAGE_CREDENTIALS": str(secrets / "claude-usage/.credentials.json")}
        room = 16 * 1024 - sum(len(k) + len(v) + 2 for k, v in added.items())
        with patch.object(host, "shared_attempts_ready", return_value=True):
            # Fits beside the shared attempts entry alone, and is one byte over once the credential paths join it.
            host.set_worker_policy(dict(worker_env=sized(room + 1)))
            with self.assertRaisesRegex(store.FleetError, "variables Fleet adds to it exceed 16 KB"):
                self.add()
            self.assertFalse(secrets.exists())
            self.assertFalse(set(claude_credentials.KINDS) & set(store.host_config()))
            host.set_worker_policy(dict(worker_env=sized(room)))
            self.add()
            env = self.workers()[1][0]["env"]
            self.assertEqual({k: env[k] for k in added}, added)
            self.assertEqual(sum(len(k) + len(v) + 2 for k, v in env.items()), 16 * 1024)
            with self.assertRaisesRegex(store.FleetError, "exceed 16 KB"):
                host.set_worker_policy(dict(worker_env={"B": "x"}))
            self.assertEqual(store.host_config()["worker_env"], sized(room))
            # Each command rechecks under the host.json lock: a `workers --env` or profile saved
            # after the other's early check still refuses the combination.
            real_update = store.update_host
            stored = {k: str(claude_credentials.path(k)) for k in claude_credentials.KINDS}

            def meanwhile(key, **saved):
                def update(**changes):
                    if key in changes:
                        real_update(**saved)
                    return real_update(**changes)
                return update

            real_update(worker_env={}, **dict.fromkeys(claude_credentials.KINDS))
            with patch.object(host, "update_host", side_effect=meanwhile(claude_credentials.TOKEN, worker_env=sized(room + 1))):
                with self.assertRaisesRegex(store.FleetError, "variables Fleet adds to it exceed 16 KB"):
                    self.add()
            self.assertEqual(store.host_config()["worker_env"], sized(room + 1))
            self.assertFalse(any(store.host_config().get(k) for k in claude_credentials.KINDS))
            real_update(worker_env={})
            with patch.object(host, "update_host", side_effect=meanwhile("worker_env", **stored)):
                with self.assertRaisesRegex(store.FleetError, "variables Fleet adds to it exceed 16 KB"):
                    host.set_worker_policy(dict(worker_env=sized(room + 1)))
            self.assertEqual(store.host_config()["worker_env"], {})

    def test_rejected_profiles_store_nothing(self):
        store.host_config()
        cases = [
            (dict(claude_billing=None), "require claude_billing subscription"),
            (dict(claude_token_file=None), "requires claude_token_file"),
        ]
        for changes, message in cases:
            with self.assertRaisesRegex(store.FleetError, message, msg=changes):
                self.add(**changes)
        for environment, message in (
            ({"TAUCETI_CLAUDE_USAGE_CREDENTIALS": "/elsewhere"}, "worker_env must not set TAUCETI_CLAUDE_USAGE_CREDENTIALS"),
            ({f"A{n}": "x" * 4089 for n in range(4)}, "variables Fleet adds to it exceed 16 KB"),
        ):
            store.update_host(worker_env=environment)
            with self.assertRaisesRegex(store.FleetError, message, msg=environment):
                self.add()
        store.update_host(worker_env=None)
        for name, text, message in (("token", "sk-ant-api03-key", "setup-token"), ("token", TOKEN + " x", "setup-token"),
                                    ("usage", TOKEN, "claude auth login"), ("usage", json.dumps(login(refresh=None)), "claude auth login")):
            self.write(name, text)
            with self.assertRaisesRegex(store.FleetError, message, msg=text):
                self.add()
            self.write(name, TOKEN if name == "token" else json.dumps(login()))
        with self.assertRaisesRegex(store.FleetError, "never as a path"):
            host.configure(dict(claude_billing="subscription", claude_token_file="/operator/path"))
        self.files["token"].chmod(0o644)
        with self.assertRaisesRegex(store.FleetError, "chmod 600"):
            self.add()
        self.assertFalse((store.config_dir() / "secrets").exists())
        self.assertFalse(set(claude_credentials.KINDS) & set(store.host_config()))

    def test_doctor_and_status_count_days_and_name_the_sign_in_when_due(self):
        self.assertEqual(claude_credentials.report(store.host_config()), [])
        self.add()
        config = store.host_config()
        directory = store.config_dir() / "secrets/claude-usage"
        signed_in = json.loads((directory / "transferred.json").read_text())["signed_in"]

        def report(days, since=self.saved):
            return {e["name"]: e for e in claude_credentials.report(config, now=since + days * DAY)}

        fresh = report(0)
        self.assertEqual((fresh["claude-setup-token"]["status"], fresh["claude-setup-token"]["evidence"]), ("ok", "setup-token expires in 365 days"))
        self.assertEqual(fresh["claude-setup-token"]["remedy"], "")
        due = report(340)["claude-setup-token"]
        self.assertEqual((due["status"], due["evidence"]), ("warning", "setup-token expires in 25 days"))
        self.assertIn("claude setup-token", due["remedy"])
        self.assertEqual(report(367)["claude-setup-token"]["evidence"], "setup-token expired 2 days ago")
        self.assertEqual(report(367)["claude-setup-token"]["status"], "blocked")

        usage = report(20, signed_in)["claude-usage-login"]
        self.assertEqual((usage["status"], usage["evidence"], usage["remedy"]), ("ok", "usage login renews for another 8 days", ""))
        usage = report(25, signed_in)["claude-usage-login"]
        self.assertEqual((usage["status"], usage["evidence"]), ("warning", "usage login renews for another 3 days"))
        self.assertIn("tauceti-fleet claude-usage-login", usage["remedy"])
        self.assertEqual(report(30, signed_in)["claude-usage-login"]["status"], "blocked")
        store.atomic(directory / ".credentials.json", login(refreshTokenExpiresAt=int((signed_in + 40 * DAY) * 1000)))
        self.assertEqual(report(30, signed_in)["claude-usage-login"]["evidence"], "usage login renews for another 10 days")
        (directory / ".credentials.json").unlink()
        self.assertEqual(report(0, signed_in)["claude-usage-login"]["status"], "blocked")
        self.assertEqual(report(0, signed_in)["claude-setup-token"]["status"], "ok")
        alone = claude_credentials.report(dict(config, claude_usage_credentials_file=None))
        self.assertEqual([(e["name"], e["status"]) for e in alone], [("claude-setup-token", "ok"), ("claude-usage-login", "warning")])

        with (
            patch.object(capabilities, "resources", return_value=dict(cpus=8, memory_total=64 * 1024**3, memory_available=64 * 1024**3)),
            patch.object(capabilities, "run", return_value=subprocess.CompletedProcess([], 0, stdout="0")),
            patch.object(capabilities, "executable", return_value=None),
            patch.object(capabilities.os, "open", side_effect=PermissionError),
        ):
            checks = {c["name"]: c for c in capabilities.doctor(config, probe=False)["checks"]}
        self.assertEqual((checks["claude-setup-token"]["status"], checks["claude-setup-token"]["roles"]), ("ok", ["workers"]))
        self.assertEqual(checks["claude-usage-login"]["status"], "blocked")

        out = io.StringIO()
        value = dict(machine_id=config["machine_id"], status={}, claude_credentials=list(report(340).values()))
        with patch.object(remote, "inventory", return_value={"h": dict(target="h", machine_id=config["machine_id"])}), contextlib.redirect_stdout(out):
            cli.main(["status", "h"], _status_results={"h": value})
        self.assertIn("Claude credentials: setup-token expires in 25 days; usage login missing", out.getvalue())
        self.assertIn("  Next step: Run claude setup-token", out.getvalue())


if __name__ == "__main__":
    unittest.main()
