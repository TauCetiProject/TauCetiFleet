import contextlib
import hashlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import fleet_test_home  # noqa: F401  # isolates HOME, XDG and systemctl; keep before project imports

from tauceti_fleet import capabilities, claude_credentials, cli, host, hostos, remote, slot_groups, store, subscription_usage

hostos.MACOS = False

NOW = 1_800_000_000.0
SUBSCRIPTION = dict(claude_billing="subscription", agent="auto")


def iso(at):
    return datetime.fromtimestamp(at, UTC).isoformat().replace("+00:00", "Z")


def flat(session, weekly):
    return dict(five_hour=session, seven_day=weekly)


class SubscriptionUsage(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        environ = patch.dict(os.environ, {
            "HOME": str(self.root / "home"),
            "TAUCETI_FLEET_CONFIG": str(self.root / "config"),
            "TAUCETI_FLEET_STATE": str(self.root / "state"),
            "TAUCETI_FLEET_DATA": str(self.root / "data"),
        })
        environ.start()
        self.addCleanup(environ.stop)
        # Worker's per-user data root is under XDG_DATA_HOME, or else the passwd home, whatever HOME says.
        os.environ.pop("XDG_DATA_HOME", None)
        passwd_home = patch.object(capabilities, "login_home", return_value=self.root / "login")
        passwd_home.start()
        self.addCleanup(passwd_home.stop)
        self.login = self.root / "home/.claude/.tauceti-quota/usage"

    def runtime(self, revision):
        return store.data_dir() / "worker-runtimes" / revision / "lib/python3.12/site-packages/tauceti_worker"

    def cache(self, path, payload, age, **extra):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(dict(fetched_at=NOW - age, payload=payload, **dict(dict(fp="account"), **extra))))

    def codex(self, path, age, *windows, **extra):
        records = [dict(used_percent=used, limit_window_seconds=seconds, reset_after_seconds=after)
                   for used, seconds, after in windows]
        self.cache(path, dict(rate_limit=dict(zip(("primary_window", "secondary_window"), records, strict=False))), age, **extra)

    def test_profile_selects_the_providers_and_api_billing_adds_nothing_to_status(self):
        for config, expected in (
            ({}, []),
            (dict(claude_billing="api", agent="claude"), []),
            (dict(claude_billing="subscription"), ["claude"]),
            (dict(claude_billing="subscription", agent="codex"), ["codex"]),
            (SUBSCRIPTION, ["claude", "codex"]),
        ):
            self.assertEqual(subscription_usage.providers(config), expected, config)
        self.cache(self.login / "quota-claude-0123456789abcdef.json", flat(None, None), 60)
        self.assertEqual(subscription_usage.readings(store.host_config(), NOW), {})
        self.assertNotIn("subscription_usage", host.rpc(dict(action="status")))

    def test_without_slot_groups_the_profile_agent_alone_selects_the_providers(self):
        def profile_agent(config):
            agent = config.get("agent") or "claude"
            return [name for name, follows in (
                ("claude", agent != "codex" and config.get("claude_billing") == "subscription"),
                ("codex", agent != "claude"),
            ) if follows]

        for agent in (None, "claude", "codex", "auto"):
            for billing in (None, "api", "subscription"):
                for slots in ({}, dict(slots=None), dict(slots=[])):
                    config = dict(dict(agent=agent, claude_billing=billing), **slots)
                    self.assertEqual(subscription_usage.providers(config), profile_agent(config), config)

    def test_slot_groups_select_the_providers_of_the_agents_their_workers_run(self):
        claude, codex = dict(count=1, agent="claude"), dict(count=1, agent="codex")
        for profile, groups, expected in (
            (dict(agent="claude"), [claude, codex], ["claude", "codex"]),
            (dict(agent="codex"), [claude, codex], ["claude", "codex"]),
            # A group without an agent runs the profile's, and the profile's default is claude.
            (dict(agent="codex"), [dict(count=1), claude], ["claude", "codex"]),
            (dict(agent="claude"), [dict(count=2)], ["claude"]),
            ({}, [dict(count=1), codex], ["claude", "codex"]),
            # An auto worker reads both providers' usage each round.
            (dict(agent="claude"), [dict(count=1, agent="auto")], ["claude", "codex"]),
            # No group runs the profile's agent, so its usage is not followed.
            (dict(agent="claude"), [dict(count=2, agent="codex")], ["codex"]),
            (dict(agent="codex"), [claude], ["claude"]),
        ):
            config = dict(profile, claude_billing="subscription", slots=slot_groups.validate(groups))
            host.loadable_workers(config)
            self.assertEqual(subscription_usage.providers(config), expected, config)
            # The same agents the definitions are written with.
            written = {fields["agent"] for fields, _ in slot_groups.layout(config, [], host.worker_fields)}
            self.assertEqual(written, set(slot_groups.agents(config)), config)
        # Claude's billing is the account's: API billing admits only Claude groups, which then read no usage.
        api = dict(agent="claude", claude_billing="api")
        self.assertEqual(subscription_usage.providers(dict(api, slots=[dict(count=2), claude])), [])
        with self.assertRaisesRegex(store.FleetError, "claude_billing api"):
            host.loadable_workers(dict(api, slots=[claude, codex]))

    def test_each_slot_groups_usage_reaches_status_beside_the_profile_agents(self):
        hour = 3600
        root = store.worker_data_home() / "root"
        self.cache(self.login / "quota-claude-0123456789abcdef.json", flat(dict(utilization=30, resets_at=iso(NOW + hour)), None), 60)
        self.codex(root / "state/fleet-2/cache/quota-codex.json", 30, (25, 5 * hour, hour))
        mixed = [dict(count=1, agent="claude"), dict(count=1, agent="codex")]
        output = io.StringIO()
        for agent in ("claude", "codex"):
            store.update_host(validate=host.loadable_workers, agent=agent, claude_billing="subscription", slots=mixed)
            with patch.object(subscription_usage.time, "time", return_value=NOW):
                usage = host.rpc(dict(action="status"))["subscription_usage"]
                self.assertEqual({provider: reading["windows"]["session"]["left"] for provider, reading in usage.items()},
                                 dict(claude=70.0, codex=75.0), agent)
                with contextlib.redirect_stdout(output):
                    subscription_usage.display(usage)
        self.assertEqual(output.getvalue().splitlines(), [
            "Claude usage: 5h 70% left, resets in 1h00m; 7d 100% left, no window open (read 1m ago)",
            "Codex usage: 5h 75% left, resets in 59m (read 0m ago)",
        ] * 2)
        # With the groups cleared, the profile's agent alone is followed again.
        store.update_host(slots=None)
        self.assertEqual(list(subscription_usage.readings(store.host_config(), NOW)), ["codex"])

    def test_newest_reading_per_provider_reaches_status_from_the_worker_caches(self):
        hour = 3600
        self.cache(self.login / "quota-claude-0123456789abcdef.json", flat(
            dict(utilization=37.5, resets_at=iso(NOW + 2 * hour)), dict(utilization=59, resets_at=iso(NOW + 80 * hour))), 600)
        self.cache(self.login / "quota-claude-fedcba9876543210.json", flat(dict(utilization=99, resets_at=iso(NOW)), None), 4000)
        self.cache(self.runtime("b" * 40) / "state/.quota-usage/0011223344556677/quota-claude-0123456789abcdef.json",
                   flat(dict(utilization=90, resets_at=iso(NOW + hour)), None), 900)
        # The newer reading is in the runtime the workers ran before an update, and lists the weekly window first.
        self.codex(self.runtime("a" * 40) / "state/fleet-1/cache/quota-codex.json", 120, (12, 7 * 24 * hour, 100 * hour), (40.0, 5 * hour, hour))
        self.codex(self.runtime("b" * 40) / "state/fleet-2/cache/quota-codex.json", 500, (1, 5 * hour, 4 * hour))
        (self.runtime("b" * 40) / "state/fleet-3/cache").mkdir(parents=True)
        (self.runtime("b" * 40) / "state/fleet-3/cache/quota-codex.json").write_text('{"fetched_at": ')
        self.cache(self.runtime("b" * 40) / "state/fleet-4/cache/quota-codex.json", {}, -30)
        account = hashlib.sha256(b"account").hexdigest()[:8]
        expected = dict(
            claude=dict(credential=account, other_credentials=0, fetched_at=NOW - 600, windows=dict(
                session=dict(seconds=5 * hour, used=37.5, left=62.5, resets_at=NOW + 2 * hour),
                weekly=dict(seconds=7 * 24 * hour, used=59.0, left=41.0, resets_at=NOW + 80 * hour))),
            codex=dict(credential=account, other_credentials=0, limit_reached=False, fetched_at=NOW - 120, windows=dict(
                weekly=dict(seconds=7.0 * 24 * hour, used=12.0, left=88.0, resets_at=NOW - 120 + 100 * hour),
                session=dict(seconds=5.0 * hour, used=40.0, left=60.0, resets_at=NOW - 120 + hour))),
        )
        self.assertEqual(subscription_usage.readings(SUBSCRIPTION, NOW), expected)
        self.assertEqual(subscription_usage.readings(dict(SUBSCRIPTION, agent="claude"), NOW), dict(claude=expected["claude"]))
        elsewhere = dict(SUBSCRIPTION, worker_env=dict(TAUCETI_LEGACY_DATA_ROOT=str(self.root / "kept")))
        host.worker_fields(elsewhere)
        self.cache(self.root / "kept/state/.quota-usage/0011223344556677/quota-claude-0123456789abcdef.json",
                   flat(dict(utilization=50, resets_at=iso(NOW + hour)), None), 5)
        self.assertEqual(subscription_usage.readings(elsewhere, NOW)["claude"]["fetched_at"], NOW - 5)
        self.codex(self.root / "kept/state/fleet-1/cache/quota-codex.json", 5, (3, 5 * hour, hour))
        self.assertEqual(subscription_usage.readings(elsewhere, NOW)["codex"]["windows"]["session"]["left"], 97.0)

        store.update_host(**SUBSCRIPTION)
        entry = dict(target="local", machine_id=store.host_config()["machine_id"])
        output = io.StringIO()
        with (
            patch.object(subscription_usage.time, "time", return_value=NOW),
            patch("subprocess.run", side_effect=AssertionError("process in status")),
            patch("urllib.request.urlopen", side_effect=AssertionError("request in status")),
        ):
            value = host.rpc(dict(action="status"))
            self.assertEqual(value["subscription_usage"], expected)
            with patch.object(remote, "inventory", return_value=dict(local=entry)), contextlib.redirect_stdout(output):
                cli.main(["status"], _status_results=dict(local=dict(value, status=dict(workers=[]))))
        text = output.getvalue()
        self.assertIn("Claude usage: 5h 62% left, resets in 2h00m; 7d 41% left, resets in 3d08h (read 10m ago)\n", text)
        self.assertIn("Codex usage: 5h 60% left, resets in 58m; 7d 88% left, resets in 4d03h (read 2m ago)\n", text)

    def test_readings_under_the_default_worker_data_root_reach_status(self):
        hour = 3600
        root = store.worker_data_home() / "root"
        self.cache(root / "state/.quota-usage/0011223344556677/quota-claude-0123456789abcdef.json",
                   flat(dict(utilization=25, resets_at=iso(NOW + hour)), None), 60)
        self.codex(root / "state/fleet-1/cache/quota-codex.json", 30, (10, 5 * hour, hour))
        value = subscription_usage.readings(SUBSCRIPTION, NOW)
        self.assertEqual(value["claude"]["windows"]["session"]["left"], 75.0)
        self.assertEqual(value["codex"]["windows"]["session"]["left"], 90.0)
        configured = dict(SUBSCRIPTION, worker_env=dict(TAUCETI_LEGACY_DATA_ROOT=str(self.root / "kept")))
        self.codex(self.root / "kept/state/fleet-2/cache/quota-codex.json", 5, (40, 5 * hour, hour))
        self.assertEqual(subscription_usage.readings(configured, NOW)["codex"]["fetched_at"], NOW - 5)
        self.assertEqual(subscription_usage.readings(configured, NOW)["claude"]["fetched_at"], NOW - 60)

    def launch(self, **environment):
        """Start the worker manager with these settings in its environment; status then runs without them."""
        token = self.root / "token"
        token.write_text("synthetic-token")
        store.update_host(github_token_file=str(token))
        with (
            patch.dict(os.environ, environment),
            patch.object(host, "executable", return_value="/fake/tauceti"),
            patch.object(host.os, "execv"),
        ):
            host.run_workers()

    def codex_left(self, **worker_env):
        """Codex's five-hour percentage left as the status action reports it with this worker_env, or None."""
        store.update_host(agent="codex", worker_env=worker_env)
        with patch.object(subscription_usage.time, "time", return_value=NOW):
            usage = host.rpc(dict(action="status"))["subscription_usage"]["codex"]
        return usage and usage["windows"]["session"]["left"]

    def test_readings_under_the_per_user_data_root_reach_status_without_an_explicit_root(self):
        hour = 3600
        user = self.root / "x/tauceti"
        xdg = dict(XDG_DATA_HOME=str(user.parent))
        self.assertIsNone(self.codex_left(**xdg))
        self.codex(user / "state/slot1/cache/quota-codex.json", 30, (42, 5 * hour, hour))
        self.assertEqual(capabilities.worker_data_root(xdg), user)
        self.assertEqual(self.codex_left(**xdg), 58.0)
        self.assertEqual(self.codex_left(TAUCETI_LEGACY_DATA_ROOT=str(user)), 58.0)
        self.assertIsNone(self.codex_left())
        # So do Claude's: beside a login that a worker with its home there recorded, and under that root's state.
        config = dict(claude_billing="subscription", worker_env=xdg)
        custom = self.root / "custom-login"
        marker = user / "state/slot1/home/.claude/.tauceti-creds-source"
        marker.parent.mkdir(parents=True)
        marker.write_text(str(custom))
        self.cache(custom / ".tauceti-quota/usage/quota-claude-0123456789abcdef.json",
                   flat(dict(utilization=20, resets_at=iso(NOW + hour)), None), 60)
        self.assertEqual(subscription_usage.readings(config, NOW)["claude"]["windows"]["session"]["left"], 80.0)
        self.cache(user / "state/.quota-usage/0011223344556677/quota-claude-0123456789abcdef.json",
                   flat(dict(utilization=35, resets_at=iso(NOW + hour)), None), 30)
        self.assertEqual(subscription_usage.readings(config, NOW)["claude"]["windows"]["session"]["left"], 65.0)
        # An earlier runtime's readings are still found beside it.
        self.codex(self.runtime("a" * 40) / "state/fleet-1/cache/quota-codex.json", 10, (3, 5 * hour, hour))
        self.assertEqual(self.codex_left(**xdg), 97.0)
        # Once Fleet's root holds state, Worker selects that one.
        self.codex(store.worker_data_home() / "root/state/fleet-1/cache/quota-codex.json", 60, (10, 5 * hour, hour))
        self.assertNotIn(user, subscription_usage.worker_roots(store.host_config()))

    def test_the_per_user_data_root_follows_the_manager_environment_too(self):
        hour = 3600
        inherited, own, default = self.root / "inherited", self.root / "own", self.root / "login/.local/share"
        for home, age, used in ((inherited, 30, 20), (own, 60, 30), (default, 90, 40)):
            self.codex(home / "tauceti/state/fleet-1/cache/quota-codex.json", age, (used, 5 * hour, hour))
        # With no setting anywhere, the per-user root is at the passwd home.
        self.launch()
        self.assertEqual(self.codex_left(), 60.0)
        self.assertEqual(self.codex_left(XDG_DATA_HOME=str(own)), 70.0)
        # Status runs in another process, which does not share the launcher's environment.
        self.launch(XDG_DATA_HOME=str(inherited))
        self.assertNotIn("XDG_DATA_HOME", os.environ)
        self.assertEqual(self.codex_left(), 80.0)
        # The manager hands the root it settled to its workers, so theirs in worker_env does not hide it.
        self.assertEqual(self.codex_left(XDG_DATA_HOME=str(own)), 80.0)
        roots = subscription_usage.worker_roots(store.host_config())
        self.assertEqual([root for root in roots if root.name == "tauceti"], [own / "tauceti", inherited / "tauceti"])
        # An explicit root, in either environment, is taken before any per-user one.
        explicit = self.root / "explicit"
        self.assertIsNone(self.codex_left(TAUCETI_LEGACY_DATA_ROOT=str(explicit)))
        self.launch(XDG_DATA_HOME=str(inherited), TAUCETI_LEGACY_DATA_ROOT=str(explicit))
        self.assertIsNone(self.codex_left(XDG_DATA_HOME=str(own)))

    def test_a_mac_reads_the_per_user_data_root_worker_uses_there(self):
        root = self.root / "login/Library/Application Support/tauceti/data"
        self.codex(root / "state/slot1/cache/quota-codex.json", 30, (42, 5 * 3600, 3600))
        with patch.object(hostos, "MACOS", True):
            value = subscription_usage.readings(dict(agent="codex"), NOW)["codex"]
        self.assertEqual(value["windows"]["session"]["left"], 58.0)

    def test_the_xdg_data_home_of_a_kept_manager_is_read_from_its_environment(self):
        hour = 3600
        home = self.root / "xdg data"
        self.codex(home / "tauceti/state/fleet-1/cache/quota-codex.json", 60, (20, 5 * hour, hour))
        self.assertIsNone(self.codex_left())
        proc, units = self.root / "proc", self.root / "units"
        (proc / "4242").mkdir(parents=True)
        (proc / "4242/environ").write_bytes(b"GH_TOKEN=synthetic\0XDG_DATA_HOME=" + os.fsencode(home) + b"\0LANG=C\0")
        units.mkdir()
        manager = subprocess.CompletedProcess([], 0, "4242\n", "")
        with patch.object(host, "units", return_value=units), patch.object(host, "run", return_value=manager), patch.object(host, "PROC", proc):
            host.start_workers()
        self.assertEqual(self.codex_left(), 80.0)

    def test_a_per_user_data_root_that_cannot_be_located_leaves_the_other_readings(self):
        hour = 3600
        self.codex(self.runtime("a" * 40) / "state/fleet-1/cache/quota-codex.json", 30, (25, 5 * hour, hour))
        self.assertEqual(self.codex_left(XDG_DATA_HOME="~missing_fleet_account_91/data"), 75.0)
        with patch.object(capabilities, "inspect", side_effect=PermissionError):
            self.assertEqual(self.codex_left(XDG_DATA_HOME=str(self.root / "closed")), 75.0)

    def test_windows_follow_the_worker_reading_of_each_response_shape(self):
        hour = 3600
        scoped = dict(group="weekly_scoped", percent=95, resets_at=iso(NOW + hour), scope=dict(model="one"))
        limits = dict(
            five_hour=dict(utilization=1, resets_at=iso(NOW + hour)),
            limits=[scoped, "noise", dict(kind="weekly_all", percent=140, resets_at=iso(NOW + 30 * hour), scope=None),
                    dict(group="session", percent=20, resets_at=iso(NOW - 60))],
        )
        cases = {
            "limits": (limits, dict(session=(None, NOW - 60), weekly=(0.0, NOW + 30 * hour))),
            "unopened": (flat(None, dict(utilization=None, resets_at=None)), dict(session=(100.0, None), weekly=(100.0, None))),
            "zero": (flat(dict(utilization=0), dict(utilization=4, resets_at=None)), dict(session=(100.0, None), weekly=(96.0, None))),
            "unusable": (flat({}, dict(utilization=True, resets_at="soon")) | dict(limits=7), dict(session=(None, None), weekly=(None, None))),
            "one window": (dict(seven_day=[1], five_hour=dict(utilization=-3, resets_at=10**400)), dict(session=(None, None), weekly=(None, None))),
            "empty": ({}, {}),
        }
        path = self.login / "quota-claude-0123456789abcdef.json"
        for name, (payload, expected) in cases.items():
            self.cache(path, payload, 30)
            windows = subscription_usage.readings(dict(claude_billing="subscription"), NOW)["claude"]["windows"]
            self.assertEqual({k: (v["left"], v["resets_at"]) for k, v in windows.items()}, expected, name)
        self.assertEqual(subscription_usage.readings(SUBSCRIPTION, NOW)["codex"], None)
        self.codex(self.runtime("a" * 40) / "state/fleet-1/cache/quota-codex.json", 30, (10**400, "long", None), (55, 5 * hour, 10))
        codex = subscription_usage.readings(SUBSCRIPTION, NOW)["codex"]["windows"]
        self.assertEqual(codex["weekly"], dict(seconds=None, used=None, left=None, resets_at=None))
        self.assertEqual(codex["session"], dict(seconds=5.0 * hour, used=None, left=None, resets_at=NOW - 20))

        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            subscription_usage.display(dict(
                claude=dict(fetched_at=NOW - 7200, windows=dict(
                    session=dict(seconds=5 * hour, used=None, left=None, resets_at=NOW - 60),
                    weekly=dict(seconds=7 * 24 * hour, used=0.0, left=100.0, resets_at=None))),
                codex=dict(fetched_at=NOW - 30, windows=codex | dict(session=dict(seconds=5.0 * hour, used=4.0, left=96.0, resets_at=None))),
                kiro=None, other=dict(fetched_at=NOW, windows={})), NOW)
        self.assertEqual(output.getvalue().splitlines(), [
            "Claude usage: 5h reset since this reading; 7d 100% left, no window open (read 2h00m ago)",
            "Codex usage: weekly unreadable; 5h 96% left (read 0m ago)",
            "Kiro usage: no reading yet",
            "Other usage: unreadable response (read 0m ago)",
        ])

    def test_credentials_with_served_readings_are_listed_rather_than_one_chosen(self):
        hour = 3600

        def claude(fp, used, age, **extra):
            name = hashlib.sha256(fp.encode()).hexdigest()[:16]
            self.cache(self.login / f"quota-claude-{name}.json", flat(dict(utilization=used, resets_at=iso(NOW + hour)), None),
                       age, fp=fp, **extra)

        def label(fp):
            return hashlib.sha256(fp.encode()).hexdigest()[:8]

        claude("first", 99, 600)
        claude("second", 10, 60)
        claude("third", 50, 2 * hour)
        claude("fourth", 20, 30, valid_until=NOW - 1)
        value = subscription_usage.readings(dict(claude_billing="subscription"), NOW)["claude"]
        self.assertEqual([(each["credential"], each["windows"]["session"]["left"]) for each in value["credentials"]],
                         [(label("second"), 90.0), (label("first"), 1.0)])
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            subscription_usage.display(dict(claude=value), NOW)
        self.assertEqual(output.getvalue().splitlines(), [
            "Claude usage: 2 credentials have current readings; the workers use the active one",
            f"  credential {label('second')}: 5h 90% left, resets in 1h00m; 7d 100% left, no window open (read 1m ago)",
            f"  credential {label('first')}: 5h 1% left, resets in 1h00m; 7d 100% left, no window open (read 10m ago)",
        ])

        # A reading no worker would serve any more gives way to one that would; with none served, the newest stands.
        (self.login / f"quota-claude-{hashlib.sha256(b'second').hexdigest()[:16]}.json").unlink()
        self.assertEqual(subscription_usage.readings(dict(claude_billing="subscription"), NOW)["claude"]["credential"], label("first"))
        (self.login / f"quota-claude-{hashlib.sha256(b'first').hexdigest()[:16]}.json").unlink()
        self.assertEqual(subscription_usage.readings(dict(claude_billing="subscription"), NOW)["claude"]["credential"], label("fourth"))

        self.codex(self.runtime("a" * 40) / "state/fleet-1/cache/quota-codex.json", 120, (40, 5 * hour, hour), fp="one")
        self.codex(self.runtime("a" * 40) / "state/fleet-2/cache/quota-codex.json", 60, (5, 5 * hour, hour), fp="two")
        self.codex(self.runtime("a" * 40) / "state/fleet-3/cache/quota-codex.json", 30, (7, 5 * hour, hour))
        codex = subscription_usage.readings(dict(agent="codex"), NOW)["codex"]["credentials"]
        self.assertEqual([each["credential"] for each in codex], [label("account"), label("two"), label("one")])
        self.codex(self.runtime("a" * 40) / "state/fleet-1/cache/quota-codex.json", 700, (40, 5 * hour, hour), fp="one")
        self.codex(self.runtime("a" * 40) / "state/fleet-2/cache/quota-codex.json", 60, (5, 5 * hour, hour))
        self.assertEqual(subscription_usage.readings(dict(agent="codex"), NOW)["codex"]["fetched_at"], NOW - 30)

    def test_a_login_whose_token_was_renewed_counts_once(self):
        hour, config = 3600, dict(claude_billing="subscription")

        def fp(token):
            return hashlib.sha256(token.encode()).hexdigest()[:16]

        def label(token):
            return hashlib.sha256(fp(token).encode()).hexdigest()[:8]

        def claude(usage, token, used, age):
            name = hashlib.sha256(fp(token).encode()).hexdigest()[:16]
            self.cache(usage / f"quota-claude-{name}.json", flat(dict(utilization=used, resets_at=iso(NOW + hour)), None), age, fp=fp(token))

        def hold(login, token):
            login.mkdir(parents=True, exist_ok=True)
            (login / ".credentials.json").write_text(json.dumps(dict(claudeAiOauth=dict(accessToken=token))))

        home = self.root / "home/.claude"
        claude(self.login, "earlier", 40, 600)
        claude(self.login, "renewed", 45, 60)
        hold(home, "renewed")
        with patch.object(subscription_usage, "KEYCHAIN", True):
            self.assertEqual(len(subscription_usage.readings(config, NOW)["claude"]["credentials"]), 2)
        with patch.object(subscription_usage, "KEYCHAIN", False):
            value = subscription_usage.readings(config, NOW)["claude"]
            self.assertEqual((value["credential"], value["other_credentials"], value["windows"]["session"]["left"]),
                             (label("renewed"), 0, 55.0))

            # Until a worker reads usage under the renewed token, the earlier token's figures are not passed off as current.
            hold(home, "again")
            value = subscription_usage.readings(config, NOW)["claude"]
            self.assertEqual(value, dict(credential=label("again"), awaiting_reading=True, other_credentials=0))
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                subscription_usage.display(dict(claude=value), NOW)
            self.assertEqual(output.getvalue(), "Claude usage: no reading under the current token yet\n")

            (home / ".credentials.json").write_text("{")
            self.assertEqual(len(subscription_usage.readings(config, NOW)["claude"]["credentials"]), 2)

            # Two logins, each read under its own token, are still two credentials.
            hold(home, "renewed")
            other = self.root / "other"
            marker = self.runtime("a" * 40) / "state/fleet-1/home/.claude/.tauceti-creds-source"
            marker.parent.mkdir(parents=True)
            marker.write_text(f"{other}\n")
            hold(other, "second")
            claude(other / ".tauceti-quota/usage", "second", 10, 30)
            claude(other / ".tauceti-quota/usage", "before", 90, 900)
            claude(self.runtime("a" * 40) / "state/.quota-usage/0011223344556677", "earlier", 40, 500)
            value = subscription_usage.readings(config, NOW)["claude"]
            self.assertEqual([each["credential"] for each in value["credentials"]], [label("second"), label("renewed")])

    def test_an_expired_reading_with_an_exhausted_window_stays_attributed_until_that_window_resets(self):
        hour = 3600

        def claude(fp, session, weekly, age):
            name = hashlib.sha256(fp.encode()).hexdigest()[:16]
            self.cache(self.login / f"quota-claude-{name}.json", flat(
                dict(utilization=session, resets_at=iso(NOW + hour)), dict(utilization=weekly, resets_at=iso(NOW + 72 * hour))),
                age, fp=fp)

        def label(fp):
            return hashlib.sha256(fp.encode()).hexdigest()[:8]

        claude("active", 20, 100, 3700)
        claude("other", 10, 10, 60)
        value = subscription_usage.readings(dict(claude_billing="subscription"), NOW)["claude"]
        self.assertNotIn("windows", value)
        self.assertEqual([(each["credential"], each["windows"]["weekly"]["left"]) for each in value["credentials"]],
                         [(label("other"), 90.0), (label("active"), 0.0)])

        # Once nothing else is current, the reading that remains is still named beside the ones set aside.
        claude("active", 20, 99, 3700)
        value = subscription_usage.readings(dict(claude_billing="subscription"), NOW)["claude"]
        self.assertEqual((value["credential"], value["other_credentials"]), (label("other"), 1))
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            subscription_usage.display(dict(claude=value), NOW)
        self.assertEqual(output.getvalue(), f"Claude usage, credential {label('other')} (1 other credential has an older reading): "
                         "5h 90% left, resets in 1h00m; 7d 90% left, resets in 3d00h (read 1m ago)\n")

        self.cache(self.runtime("a" * 40) / "state/fleet-1/cache/quota-codex.json", dict(rate_limit=dict(
            limit_reached=True, primary_window=dict(used_percent=30, limit_window_seconds=5 * hour, reset_after_seconds=2 * hour))),
            900, fp="one")
        self.codex(self.runtime("a" * 40) / "state/fleet-2/cache/quota-codex.json", 60, (5, 5 * hour, hour), fp="two")
        codex = subscription_usage.readings(dict(agent="codex"), NOW)["codex"]["credentials"]
        self.assertEqual([(each["credential"], each["limit_reached"]) for each in codex], [(label("two"), False), (label("one"), True)])
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            subscription_usage.display(dict(codex=dict(credentials=codex)), NOW)
        self.assertEqual(output.getvalue().splitlines()[2],
                         f"  credential {label('one')}: limit reached; 5h 70% left, resets in 1h45m (read 15m ago)")

    def test_claude_readings_are_found_beside_the_login_each_worker_recorded_as_its_source(self):
        hour = 3600
        payload = flat(dict(utilization=25, resets_at=iso(NOW + hour)), None)
        # A login chosen in the launcher's environment is recorded in each worker's isolated home.
        chosen = self.root / "chosen-login"
        marker = self.runtime("a" * 40) / "state/fleet-1/home/.claude/.tauceti-creds-source"
        marker.parent.mkdir(parents=True)
        marker.write_text(f"{chosen}\n")
        self.cache(chosen / ".tauceti-quota/usage/quota-claude-0123456789abcdef.json", payload, 60)
        self.assertEqual(subscription_usage.readings(dict(claude_billing="subscription"), NOW)["claude"]["fetched_at"], NOW - 60)
        # macOS keeps isolated worker homes under the login user's ~/.tauceti instead.
        other = self.root / "other-login"
        marker = self.root / "home/.tauceti/fleet-2/.claude/.tauceti-creds-source"
        marker.parent.mkdir(parents=True)
        marker.write_text(str(other))
        self.cache(other / ".tauceti-quota/usage/quota-claude-0123456789abcdef.json", payload, 30)
        self.assertEqual(subscription_usage.readings(dict(claude_billing="subscription"), NOW)["claude"]["fetched_at"], NOW - 30)
        marker.write_text("relative/login")
        self.assertEqual(list(subscription_usage.claude_logins(dict(claude_billing="subscription"))),
                         [self.root / "home/.claude", chosen])

    def hold(self, path, token):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(dict(claudeAiOauth=dict(accessToken=token))))

    def claude_token(self, usage, token, used, age):
        """A Claude reading cached as the worker caches it under this access token."""
        fp = hashlib.sha256(token.encode()).hexdigest()[:16]
        self.cache(usage / f"quota-claude-{hashlib.sha256(fp.encode()).hexdigest()[:16]}.json",
                   flat(dict(utilization=used, resets_at=iso(NOW + 3600)), None), age, fp=fp)

    @staticmethod
    def token_label(token):
        return hashlib.sha256(hashlib.sha256(token.encode()).hexdigest()[:16].encode()).hexdigest()[:8]

    def test_a_separate_usage_login_replaces_the_setup_token_login_the_agents_launch_from(self):
        config, label = dict(claude_billing="subscription"), self.token_label

        def usage(setting):
            return subscription_usage.readings(dict(config, worker_env={subscription_usage.USAGE_LOGIN: str(setting)}), NOW)["claude"]

        # Agents launch from a setup-token login, which a worker recorded as its source and which
        # still holds a reading from the OAuth token it had before.
        agents = self.root / "home/.claude"
        self.hold(agents / ".credentials.json", "setup-token")
        self.claude_token(self.login, "earlier-oauth", 70, 600)
        self.claude_token(self.runtime("a" * 40) / "state/.quota-usage/0011223344556677", "earlier-oauth", 70, 30)
        marker = self.runtime("a" * 40) / "state/fleet-1/home/.claude/.tauceti-creds-source"
        marker.parent.mkdir(parents=True)
        marker.write_text(f"{agents}\n")
        # The pacer reads usage with a login in another directory, named by the directory or by a file in it.
        login = self.root / "srv/claude/usage"
        self.hold(login / ".credentials.json", "usage-token")
        self.hold(login / "named.json", "named-token")
        for token, used, age in (("usage-token", 20, 60), ("named-token", 35, 120), ("earlier-usage-token", 90, 900)):
            self.claude_token(login / ".tauceti-quota/usage", token, used, age)
        link = self.root / "links/usage.json"
        link.parent.mkdir()
        link.symlink_to(login / "named.json")
        with patch.object(subscription_usage, "KEYCHAIN", False):
            # Read beside the agents' login, the setup token has no reading of its own.
            self.assertEqual(subscription_usage.readings(config, NOW)["claude"],
                             dict(credential=label("setup-token"), awaiting_reading=True, other_credentials=0))
            for setting, token, left in ((login, "usage-token", 80.0), (login / "named.json", "named-token", 65.0),
                                         (link, "named-token", 65.0)):
                value = usage(setting)
                self.assertEqual((value["credential"], value["other_credentials"], value["windows"]["session"]["left"]),
                                 (label(token), 0, left), setting)
            self.assertEqual(list(subscription_usage.claude_logins(dict(config, worker_env={subscription_usage.USAGE_LOGIN: str(link)}))),
                             [login.resolve()])
        # The worker reads the usage login from its file on macOS too, and a renewed token is awaited as for any login.
        with patch.object(subscription_usage, "KEYCHAIN", True):
            self.assertEqual(usage(login)["credential"], label("usage-token"))
            self.hold(login / ".credentials.json", "renewed-usage-token")
            self.assertEqual(usage(login), dict(credential=label("renewed-usage-token"), awaiting_reading=True, other_credentials=0))
        # A relative path depends on the worker's working directory; the agents' login is still not the one read.
        self.assertIsNone(usage("srv/claude/usage"))

    def test_usage_login_in_the_manager_environment_is_recorded_at_launch_and_for_a_kept_manager(self):
        token = self.root / "token"
        token.write_text("synthetic-token")
        store.update_host(github_token_file=str(token), claude_billing="subscription")
        login = self.root / "home/usage-login"
        self.hold(login / ".credentials.json", "usage-token")
        self.claude_token(login / ".tauceti-quota/usage", "usage-token", 20, 60)
        self.assertIsNone(subscription_usage.readings(store.host_config(), NOW)["claude"])
        with (
            patch.dict(os.environ, {subscription_usage.USAGE_LOGIN: "~/usage-login"}),
            patch.object(host, "executable", return_value="/fake/tauceti"),
            patch.object(host.os, "execv"),
        ):
            host.run_workers()
        self.assertNotIn(subscription_usage.USAGE_LOGIN, os.environ)
        self.assertEqual(subscription_usage.readings(store.host_config(), NOW)["claude"]["windows"]["session"]["left"], 80.0)
        # The host's worker environment is laid over the manager's; an empty value leaves the workers on the agents' login.
        store.update_host(worker_env={subscription_usage.USAGE_LOGIN: ""})
        self.assertIsNone(subscription_usage.readings(store.host_config(), NOW)["claude"])
        store.update_host(worker_env={})

        # A manager kept across a live update was launched before the usage login was recorded.
        kept = self.root / "durable"
        subscription_usage.record_launch_environment({"TAUCETI_LEGACY_DATA_ROOT": str(kept)})
        self.assertIsNone(subscription_usage.readings(store.host_config(), NOW)["claude"])
        proc = self.root / "proc"
        (proc / "4242").mkdir(parents=True)
        (proc / "4242/environ").write_bytes(
            b"GH_TOKEN=synthetic\0TAUCETI_CLAUDE_USAGE_CREDENTIALS=" + os.fsencode(login / ".credentials.json") + b"\0LANG=C\0")
        units = self.root / "units"
        units.mkdir()
        manager = subprocess.CompletedProcess([], 0, "4242\n", "")
        with patch.object(host, "units", return_value=units), patch.object(host, "run", return_value=manager), patch.object(host, "PROC", proc):
            host.start_workers()
        self.assertEqual(subscription_usage.readings(store.host_config(), NOW)["claude"]["windows"]["session"]["left"], 80.0)
        self.assertEqual(subscription_usage.recorded_source(subscription_usage.launched_data_root()), kept)

    def test_a_transferred_usage_login_is_read_beside_the_copy_stored_on_the_host(self):
        def private(name, text):
            path = self.root / "home/operator" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
            path.chmod(0o600)
            return f"~/operator/{name}"

        def add(**keys):
            """The profile, with these credential files, transferred to this host; its workers' env."""
            store.atomic(store.config_dir() / "profiles.json", dict(p=dict(
                github_token_file=private("gh", "synthetic"), claude_billing="subscription", **keys)))
            with patch.object(host, "install_service"):
                host.configure(dict(remote.profile("p"), profile="p", ci_allowed=False))
            config = store.host_config()
            return config, host.definition_env(config).get(subscription_usage.USAGE_LOGIN)

        def left():
            usage = subscription_usage.readings(store.host_config(), NOW)["claude"]
            return usage and usage["windows"]["session"]["left"]

        token = dict(claude_token_file=private("setup-token", "sk-ant-oat01-synthetic"))
        usage = dict(claude_usage_credentials_file=private("usage/.credentials.json", json.dumps(
            dict(claudeAiOauth=dict(accessToken="usage-token", refreshToken="synthetic")))))
        # Newer readings beside the host account's login and the login in the manager's environment, which these workers never use.
        self.claude_token(self.login, "host-login", 70, 30)
        other = self.root / "other-login"
        self.hold(other / ".credentials.json", "other-token")
        self.claude_token(other / ".tauceti-quota/usage", "other-token", 45, 30)
        subscription_usage.record_launch_environment({subscription_usage.USAGE_LOGIN: str(other)})

        config, named = add(**token, **usage)
        stored = claude_credentials.path(claude_credentials.USAGE)
        self.assertEqual((subscription_usage.usage_setting(config), named), (str(stored), str(stored)))
        self.assertIsNone(left())
        self.claude_token(stored.parent / ".tauceti-quota/usage", "usage-token", 38, 60)
        output = io.StringIO()
        with patch.object(subscription_usage.time, "time", return_value=NOW), contextlib.redirect_stdout(output):
            subscription_usage.display(host.rpc(dict(action="status"))["subscription_usage"])
        self.assertEqual(output.getvalue(), "Claude usage: 5h 62% left, resets in 1h00m; 7d 100% left, no window open (read 1m ago)\n")

        # A setup-token alone names no usage login: worker_env, or else the manager's environment, still does.
        config, named = add(**token)
        self.assertIsNone(named)
        self.assertEqual(left(), 55.0)
        store.update_host(worker_env={subscription_usage.USAGE_LOGIN: str(stored)})
        self.assertEqual(left(), 62.0)

    def test_worker_data_root_inherited_by_the_worker_launcher_is_searched_by_a_later_status(self):
        hour = 3600
        kept = self.root / "durable"
        token = self.root / "token"
        token.write_text("synthetic-token")
        store.update_host(github_token_file=str(token), agent="codex")
        self.codex(kept / "state/fleet-1/cache/quota-codex.json", 60, (20, 5 * hour, hour))
        self.assertIsNone(subscription_usage.readings(store.host_config(), NOW)["codex"])
        with (
            patch.dict(os.environ, {"TAUCETI_LEGACY_DATA_ROOT": str(kept)}),
            patch.object(host, "executable", return_value="/fake/tauceti"),
            patch.object(host.os, "execv"),
        ):
            host.run_workers()
        # Status runs in another process, which does not share the launcher's environment.
        self.assertNotIn("TAUCETI_LEGACY_DATA_ROOT", os.environ)
        self.assertEqual(subscription_usage.readings(store.host_config(), NOW)["codex"]["windows"]["session"]["left"], 80.0)
        with patch.object(host, "executable", return_value="/fake/tauceti"), patch.object(host.os, "execv"):
            host.run_workers()
        self.assertIsNone(subscription_usage.readings(store.host_config(), NOW)["codex"])

    def test_worker_data_root_of_an_already_running_manager_is_recorded_when_its_service_is_kept(self):
        hour = 3600
        kept = self.root / "durable worker state"
        store.update_host(agent="codex")
        self.codex(kept / "state/fleet-1/cache/quota-codex.json", 60, (20, 5 * hour, hour))
        # The running manager's own environment holds unit-level settings, unquoted.
        proc = self.root / "proc"
        (proc / "4242").mkdir(parents=True)
        (proc / "4242/environ").write_bytes(b"GH_TOKEN=synthetic\0TAUCETI_LEGACY_DATA_ROOT=" + os.fsencode(kept) + b"\0LANG=C\0")

        def systemctl(args, **_):
            output = "4242\n" if "--property=MainPID" in args else "LANG=C\n" if args[-1] == "show-environment" else ""
            return subprocess.CompletedProcess(args, 0, output, "")

        units = self.root / "units"
        units.mkdir()
        with (
            patch.object(host, "units", return_value=units),
            patch.object(host, "run", side_effect=systemctl),
            patch.object(host, "PROC", proc),
        ):
            host.start_workers()
        self.assertEqual(subscription_usage.readings(store.host_config(), NOW)["codex"]["windows"]["session"]["left"], 80.0)
        self.assertNotIn("synthetic", subscription_usage.launched_data_root().read_text())

    def test_kept_service_leaves_the_data_root_its_manager_was_launched_with(self):
        hour = 3600
        kept = self.root / "durable"
        token = self.root / "token"
        token.write_text("synthetic-token")
        store.update_host(github_token_file=str(token), agent="codex")
        self.codex(kept / "state/fleet-1/cache/quota-codex.json", 60, (20, 5 * hour, hour))
        with (
            patch.dict(os.environ, {"TAUCETI_LEGACY_DATA_ROOT": str(kept)}),
            patch.object(host, "executable", return_value="/fake/tauceti"),
            patch.object(host.os, "execv"),
        ):
            host.run_workers()
        # A root set on the service itself is absent from the user manager's environment.
        units = self.root / "units"
        units.mkdir()
        manager = subprocess.CompletedProcess([], 0, "LANG=C\n", "")
        with patch.object(host, "units", return_value=units), patch.object(host, "run", return_value=manager):
            host.start_workers()
        self.assertEqual(subscription_usage.readings(store.host_config(), NOW)["codex"]["windows"]["session"]["left"], 80.0)

    def test_inherited_data_root_is_searched_again_once_a_worker_env_override_is_removed(self):
        hour = 3600
        inherited, override = self.root / "inherited", self.root / "override"
        token = self.root / "token"
        token.write_text("synthetic-token")
        store.update_host(github_token_file=str(token), agent="codex", worker_env=dict(TAUCETI_LEGACY_DATA_ROOT=str(override)))
        with (
            patch.dict(os.environ, {"TAUCETI_LEGACY_DATA_ROOT": str(inherited)}),
            patch.object(host, "executable", return_value="/fake/tauceti"),
            patch.object(host.os, "execv"),
        ):
            host.run_workers()
        self.codex(override / "state/fleet-1/cache/quota-codex.json", 60, (30, 5 * hour, hour))
        self.assertEqual(subscription_usage.readings(store.host_config(), NOW)["codex"]["windows"]["session"]["left"], 70.0)
        # The manager keeps running; reconfigured workers fall back to the root it inherited.
        store.update_host(worker_env={})
        units = self.root / "units"
        units.mkdir()
        with patch.object(host, "units", return_value=units), patch.object(host, "run", return_value=subprocess.CompletedProcess([], 0, "", "")):
            host.start_workers()
        self.codex(inherited / "state/fleet-1/cache/quota-codex.json", 30, (20, 5 * hour, hour))
        self.assertEqual(subscription_usage.readings(store.host_config(), NOW)["codex"]["windows"]["session"]["left"], 80.0)


if __name__ == "__main__":
    unittest.main()
