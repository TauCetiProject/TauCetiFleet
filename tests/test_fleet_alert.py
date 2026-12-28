"""Fleet progress alerts: one message per incident, one on recovery, none for disabled hosts."""

import json
import time
import unittest
import urllib.parse
from unittest.mock import patch

import fleet_test_home  # noqa: F401  # isolates HOME, XDG and systemctl; keep before project imports

from tauceti_fleet import fleet_alert

MINUTE = 60


def report(states, *, enabled=True, finished=40, failed=10, unknown=0, now=0, admission="at_ceiling", detail="leantar crashed",
           prepared=None):
    return dict(
        workers_enabled=enabled,
        status=dict(
            workers=[dict(id=f"w{i}", state=s, alive=True, detail=detail if s == "backoff" else None)
                     for i, s in enumerate(states)],
            worker_admission=dict(state=admission),
            observed_at=now,
        ),
        activity=dict(summary=dict(prepared_at=now if prepared is None else prepared, rounds={"1h": {"author": dict(finished=finished, failed=failed, unknown=unknown)}})),
    )


class Run:
    """Ticks once a minute over one host, collecting the messages sent."""

    def __init__(self):
        self.state, self.sent, self.now, self.deliver = {}, [], 0, True

    def send(self, text):
        if self.deliver:
            self.sent.append(text)
        return self.deliver

    def minutes(self, count, make, name="tauchonki"):
        for _ in range(count):
            self.now += MINUTE
            fleet_alert.tick({name: ("m" * 32, make(self.now))}, self.state, self.now, self.send)


class Episodes(unittest.TestCase):
    def test_backoff_alerts_once_after_fifteen_minutes_and_recovers_once(self):
        run = Run()
        run.minutes(14, lambda now: report(["backoff"] * 58 + ["running"] * 2, now=now))
        self.assertEqual(run.sent, [])
        run.minutes(60, lambda now: report(["backoff"] * 58 + ["running"] * 2, now=now))
        self.assertEqual(len(run.sent), 1)
        self.assertIn("**tauchonki**: 58 of 60 workers in backoff or blocked for 15 min", run.sent[0])
        self.assertIn("`leantar crashed`", run.sent[0])
        # A brief healthy minute does not close the incident.
        run.minutes(1, lambda now: report(["running"] * 60, now=now))
        run.minutes(5, lambda now: report(["backoff"] * 60, now=now))
        self.assertEqual(len(run.sent), 1)
        run.minutes(16, lambda now: report(["running"] * 60, now=now))
        self.assertEqual(len(run.sent), 2)
        self.assertIn("**tauchonki** recovered after 1h 35m. Now 60 of 60 workers working", run.sent[1])
        run.minutes(30, lambda now: report(["running"] * 60, now=now))
        self.assertEqual(len(run.sent), 2)

    def test_hosts_with_workers_disabled_never_alert(self):
        run = Run()
        # A drained host keeps its last workers alive, and a CI-only host has none.
        run.minutes(120, lambda now: report(["backoff"] * 31 + ["running"] * 27, enabled=False, finished=0, now=now))
        run.minutes(120, lambda now: report([], enabled=False, finished=0, now=now), name="chungus5")
        self.assertEqual(run.sent, [])

    def test_disabling_workers_closes_an_open_alert(self):
        run = Run()
        run.minutes(20, lambda now: report(["backoff"] * 10, now=now))
        run.minutes(1, lambda now: report([], enabled=False, now=now))
        self.assertEqual(len(run.sent), 2)
        self.assertIn("workers disabled; closing the alert", run.sent[1])

    def test_unreachable_or_cached_reports_neither_open_nor_close(self):
        run = Run()
        run.minutes(20, lambda now: report(["backoff"] * 10, now=now))
        run.minutes(60, lambda now: dict(report(["running"] * 10, now=now), offline=True, error="ssh"))
        run.minutes(60, lambda now: dict(error="ssh"))
        self.assertEqual(len(run.sent), 1)

    def test_a_memory_reduced_allowance_is_still_open_admission(self):
        run = Run()
        # Memory holds the allowance below the ceiling for hours; blocked workers still alert.
        run.minutes(20, lambda now: report(["backoff"] * 10, now=now, admission="reduced"))
        self.assertEqual(len(run.sent), 1)

    def test_admission_waits_and_single_workers_are_not_incidents(self):
        run = Run()
        run.minutes(60, lambda now: report(["waiting-capacity"] * 30 + ["waiting-budget"] * 30, now=now))
        run.minutes(60, lambda now: report(["backoff", "backoff"], now=now), name="small")
        self.assertEqual(run.sent, [])
        run.minutes(20, lambda now: report(["waiting-github"] * 9 + ["running"], now=now))
        self.assertEqual(len(run.sent), 1)

    def test_no_successful_rounds_needs_an_observed_hour_and_open_admission(self):
        run = Run()
        # Workers alive and running, but every round in the window failed.
        run.minutes(59, lambda now: report(["running"] * 20, finished=30, failed=30, now=now))
        self.assertEqual(run.sent, [])
        run.minutes(17, lambda now: report(["running"] * 20, finished=30, failed=30, now=now))
        self.assertEqual(len(run.sent), 1)
        self.assertIn("no round finished without failure in the last hour with 20 workers alive", run.sent[0])
        self.assertIn("30 rounds finished in the last hour, 30 of them failed", run.sent[0])
        other = Run()
        # Outside a schedule slot admission pauses and rounds stop on purpose; stale counts are unknown.
        other.minutes(120, lambda now: report(["idle"] * 20, finished=0, failed=0, now=now, admission="paused"))
        other.minutes(120, lambda now: report(["running"] * 20, finished=0, failed=0, now=now, prepared=now - 3600))
        self.assertEqual(other.sent, [])

    def test_stale_reports_and_unknown_rounds_are_no_evidence(self):
        run = Run()
        run.minutes(80, lambda now: report(["running"] * 20, finished=0, failed=0, now=now))
        self.assertEqual(len(run.sent), 1)
        # A stopped controller's frozen report, or rounds nobody has counted lately, close nothing.
        run.minutes(30, lambda now: report(["running"] * 20, now=now - 3600))
        run.minutes(4, lambda now: report(["running"] * 20, now=now, prepared=now - 3600))
        run.minutes(30, lambda now: dict(report([], now=now), status=dict(error="controller error", observed_at=now)))
        run.minutes(16, lambda now: report(["running"] * 20, finished=0, failed=0, now=now))
        self.assertEqual(len(run.sent), 1)
        run.minutes(16, lambda now: report(["running"] * 20, now=now))
        self.assertEqual(len(run.sent), 2)

    def test_silence_restarts_pending_periods(self):
        run = Run()
        run.minutes(1, lambda now: report(["backoff"] * 10, now=now))
        run.minutes(60, lambda now: dict(error="ssh"))
        run.minutes(15, lambda now: report(["backoff"] * 10, now=now))
        self.assertEqual(run.sent, [])
        run.minutes(1, lambda now: report(["backoff"] * 10, now=now))
        self.assertEqual(len(run.sent), 1)

    def test_no_live_workers_with_open_admission_alerts(self):
        run = Run()
        run.minutes(16, lambda now: report([], now=now))
        self.assertEqual(len(run.sent), 1)
        self.assertIn("no workers alive although admission is open", run.sent[0])

    def test_pauses_do_not_count_toward_the_observed_hour(self):
        run = Run()
        # Budget and quota waits, then a schedule pause, then fifty admitted minutes.
        run.minutes(120, lambda now: report(["waiting-budget"] * 10 + ["waiting-quota"] * 10, finished=0, failed=0,
                                            now=now))
        run.minutes(120, lambda now: report(["idle"] * 20, finished=0, failed=0, now=now, admission="paused"))
        run.minutes(50, lambda now: report(["running"] * 20, finished=0, failed=0, now=now))
        self.assertEqual(run.sent, [])
        # The observed hour still completes after a pause.
        run.minutes(26, lambda now: report(["running"] * 20, finished=0, failed=0, now=now))
        self.assertEqual(len(run.sent), 1)

    def test_disabling_workers_restarts_the_observed_hour(self):
        run = Run()
        run.minutes(70, lambda now: report(["running"] * 20, now=now))
        run.minutes(60, lambda now: report(["running"] * 20, enabled=False, now=now))
        run.minutes(50, lambda now: report(["running"] * 20, finished=0, failed=0, now=now))
        self.assertEqual(run.sent, [])

    def test_explicit_pauses_override_blocked_workers(self):
        run = Run()
        run.minutes(60, lambda now: report(["waiting-github"] * 10, now=now, admission="paused"))
        self.assertEqual(run.sent, [])

    def test_unconfirmed_rounds_and_missing_fields_are_no_evidence(self):
        run = Run()
        run.minutes(80, lambda now: report(["running"] * 20, finished=0, failed=0, now=now))
        self.assertEqual(len(run.sent), 1)
        run.minutes(30, lambda now: report(["running"] * 20, finished=3, failed=1, unknown=2, now=now))
        run.minutes(30, lambda now: {k: v for k, v in report(["running"] * 20, now=now).items()
                                     if k != "workers_enabled"})
        run.minutes(30, lambda now: report(["running"] * 20, now=now, admission=None))
        run.minutes(30, lambda now: report(["waiting-budget"] * 20, now=now, admission=None))
        partial = report(["running"] * 20)
        del partial["activity"]["summary"]["rounds"]["1h"]["author"]["failed"]
        run.minutes(30, lambda now: dict(partial, status=dict(partial["status"], observed_at=now),
                                         activity=dict(summary=dict(partial["activity"]["summary"], prepared_at=now))))
        self.assertEqual(len(run.sent), 1)

    def test_missing_worker_lists_and_unknown_admission_are_no_evidence(self):
        run = Run()
        run.minutes(30, lambda now: dict(report([], now=now), status=dict(observed_at=now,
                                                                          worker_admission=dict(state="at_ceiling"))))
        self.assertEqual(run.sent, [])
        # Bad, then half an hour without a verdict, then bad again: the 15 minutes start afresh.
        run.minutes(1, lambda now: report(["backoff"] * 10, now=now))
        run.minutes(30, lambda now: report(["backoff"] * 10, now=now, admission=None))
        run.minutes(15, lambda now: report(["backoff"] * 10, now=now))
        self.assertEqual(run.sent, [])
        run.minutes(1, lambda now: report(["backoff"] * 10, now=now))
        self.assertEqual(len(run.sent), 1)

    def test_each_delivery_is_saved_before_the_next_host(self):
        state, saved = {}, []
        bad = report(["backoff"] * 10, now=0)
        for now in range(0, 17 * MINUTE, MINUTE):
            fleet_alert.tick({"a": ("a" * 32, dict(bad, status=dict(bad["status"], observed_at=now))),
                              "b": ("b" * 32, dict(bad, status=dict(bad["status"], observed_at=now)))},
                             state, now, lambda text: True, lambda: saved.append(json.dumps(state, sort_keys=True)))
        self.assertEqual(len(saved), 2)
        self.assertIn('"alerted_at"', saved[0])

    def test_failed_delivery_is_retried_on_the_next_run(self):
        run = Run()
        run.deliver = False
        run.minutes(20, lambda now: report(["backoff"] * 10, now=now))
        run.deliver = True
        run.minutes(1, lambda now: report(["backoff"] * 10, now=now))
        run.minutes(5, lambda now: report(["backoff"] * 10, now=now))
        self.assertEqual(len(run.sent), 1)
        self.assertIn("for 20 min", run.sent[0])


class Delivery(unittest.TestCase):
    def post(self, config, text="hello"):
        requests = []

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, n):
                return json.dumps(dict(result="success")).encode()

        class Opener:
            def open(self, request, timeout):
                requests.append(request)
                return Response()

        with patch.object(fleet_alert.urllib.request, "build_opener", return_value=Opener()):
            fleet_alert.zulip(config, text)
        return requests[0]

    def test_stream_topic_and_private_targets(self):
        base = dict(site="https://example.zulipchat.com", email="bot@example.com", api_key="k")
        request = self.post(dict(base, stream="ops", topic="fleet health"))
        self.assertEqual(request.full_url, "https://example.zulipchat.com/api/v1/messages")
        self.assertEqual(urllib.parse.parse_qs(request.data.decode()),
                         dict(type=["stream"], to=["ops"], topic=["fleet health"],
                              content=[":robot: Claude says: hello"]))
        request = self.post(dict(base, recipient_id=7))
        self.assertEqual(urllib.parse.parse_qs(request.data.decode())["to"], ["[7]"])
        self.assertEqual(urllib.parse.parse_qs(request.data.decode())["content"], [":robot: Claude says: hello"])
        request = self.post(dict(base, recipient_id=7), fleet_alert.PREFIX + "hello")
        self.assertEqual(urllib.parse.parse_qs(request.data.decode())["content"], [":robot: Claude says: hello"])
        for bad in (dict(base, site="http://example.zulipchat.com", stream="ops", topic="t"), base):
            with self.assertRaises(ValueError):
                fleet_alert.zulip(bad, "hello")




def run(conclusion, at, url="https://example.invalid/run"):
    return dict(conclusion=conclusion, updated_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at)), html_url=url)


class DocsStaleness(unittest.TestCase):
    """The API docs check: one alert after a day of failing, one recovery after the next success."""

    HOUR = 60 * 60
    START = 1_795_000_000

    def tick(self, state, now, success, finished, sent):
        return fleet_alert.docs_tick(state, now, lambda text: sent.append(text) or True,
                                     fetch=lambda: (success, finished))

    def test_alerts_once_after_a_day_and_recovers_once(self):
        state, sent = {}, []
        good = run("success", self.START)
        for hours in range(1, 30):
            self.tick(state, self.START + hours * self.HOUR, good, run("failure", self.START + hours * self.HOUR), sent)
        self.assertEqual(len(sent), 1)
        self.assertIn("keeps failing", sent[0])
        self.assertIn("last success 25h 00m ago", sent[0])
        now = self.START + 31 * self.HOUR
        self.tick(state, now, run("success", now), run("success", now), sent)
        self.assertEqual(len(sent), 2)
        self.assertIn("succeeded again", sent[1])

    def test_checks_at_most_hourly(self):
        state, sent, calls = {}, [], []
        def fetch():
            calls.append(1)
            return run("success", self.START), run("success", self.START)
        for minutes in range(0, 120, 1):
            fleet_alert.docs_tick(state, self.START + minutes * 60, sent.append, fetch=fetch)
        self.assertEqual(len(calls), 2)
        self.assertEqual(sent, [])

    def test_recent_success_or_unreadable_runs_are_no_incident(self):
        now = self.START + 10 * self.HOUR
        self.assertIsNone(fleet_alert.docs_verdict(run("success", self.START), run("failure", now), now))
        self.assertIsNone(fleet_alert.docs_verdict(None, None, now))
        self.assertEqual(fleet_alert.docs_verdict(None, run("failure", now), now)[0], "bad")
        state, sent = {}, []
        def broken():
            raise fleet_alert.FleetError("GitHub request unavailable")
        fleet_alert.docs_tick(state, now, sent.append, fetch=broken)
        self.assertEqual(sent, [])

    def test_docs_record_does_not_disturb_host_records(self):
        state = {}
        self.tick(state, self.START, run("success", self.START), run("success", self.START), [])
        fleet_alert.tick({"tauchonki": ("m" * 32, report(["working"] * 4, now=self.START))}, state, self.START,
                         lambda text: True)
        self.assertIn(fleet_alert.DOCS_STATE, state)
        self.assertIn("m" * 32, state)

    def test_a_success_between_checks_closes_the_alert(self):
        state, sent = {}, []
        good = run("success", self.START)
        for hours in range(1, 27):
            self.tick(state, self.START + hours * self.HOUR, good, run("failure", self.START + hours * self.HOUR), sent)
        self.assertEqual(len(sent), 1)
        # Between two checks a run succeeds and the next one fails again.
        now = self.START + 28 * self.HOUR
        self.tick(state, now, run("success", now - 30 * 60), run("failure", now), sent)
        self.assertEqual(len(sent), 2)
        self.assertIn("succeeded again", sent[1])
        # A new day of failures opens a new incident.
        for hours in range(29, 54):
            self.tick(state, self.START + hours * self.HOUR, run("success", now - 30 * 60),
                      run("failure", self.START + hours * self.HOUR), sent)
        self.assertEqual(len(sent), 3)
        self.assertIn("keeps failing", sent[2])

    def test_unreadable_listings_are_rejected(self):
        for listing in ({}, {"workflow_runs": None}, {"workflow_runs": [{}]},
                        {"workflow_runs": [{"conclusion": "failure", "updated_at": "yesterday"}]},
                        {"workflow_runs": [{"conclusion": "failure", "updated_at": "2026-11-20T00:00:61Z"}]}):
            with self.subTest(listing=listing), self.assertRaises(ValueError):
                fleet_alert.newest_run(listing)
        for bad in ({"workflow_runs": [run("", self.START)]}, {"workflow_runs": [{"conclusion": None, "updated_at": "2026-11-24T00:00:00Z"}]}):
            with self.subTest(listing=bad), self.assertRaises(ValueError):
                fleet_alert.newest_run(bad)
        with self.assertRaises(ValueError):
            fleet_alert.newest_run({"workflow_runs": [run("failure", self.START)]}, "success")
        with self.assertRaises(ValueError):
            fleet_alert.newest_run({"total_count": 1, "workflow_runs": []})
        self.assertIsNone(fleet_alert.newest_run({"total_count": 0, "workflow_runs": []}))
        # A rerun of an older run finishes last although GitHub lists it second.
        rerun = run("success", self.START + 50)
        listing = {"workflow_runs": [run("success", self.START), rerun]}
        self.assertIs(fleet_alert.newest_run(listing, "success"), rerun)
        listing = {"workflow_runs": [run("failure", self.START)]}
        self.assertEqual(fleet_alert.newest_run(listing)["conclusion"], "failure")
        state, sent = {}, []
        def unreadable():
            return fleet_alert.newest_run({}), None
        fleet_alert.docs_tick(state, self.START, sent.append, fetch=unreadable)
        self.assertEqual(sent, [])
        self.assertNotIn("alerted_at", state[fleet_alert.DOCS_STATE])


def iso(moment):
    import datetime
    return datetime.datetime.fromtimestamp(moment, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def summary(now, pools, *, partial=False, through=None, latest=None):
    """A parsed public pool summary: `pools` maps a pool to {window hours: (succeeded, failed)};
    each pool's latest build failed a minute before `now` unless `latest` gives (conclusion, time)."""
    at = now if through is None else through
    conclusion, completed = latest or ("failure", now - 60)
    rows = []
    for name, windows in pools.items():
        rows.append(dict(pool=name, builds=dict(
            windows=[dict(seconds=hours * 3600, finished=s + f + 3, success=s, failure=f, cancelled=3, skipped=0, other=0)
                     for hours, (s, f) in windows.items()],
            latest_completion=dict(id="1", url=f"https://github.com/x/y/actions/runs/1/job/{name}",
                                   conclusion=conclusion, completed_at=iso(completed)))))
    return dict(through=iso(at), coverage="partial" if partial else "retained_observations",
                partial=partial, pools=rows)


class FailingPools(unittest.TestCase):
    """The CI pool check: one alert when a host's pool fails nearly every build, one on recovery."""

    HOUR = 60 * 60
    START = 1_795_000_000
    HEALTHY = {"brett": {3: (20, 2), 24: (160, 15)}, "self-hosted": {3: (100, 5), 24: (950, 56)},
               "github": {3: (0, 2), 24: (2, 12)}}

    def tick(self, state, now, pools, sent, **kwargs):
        return fleet_alert.pools_tick(state, now, lambda text: sent.append(text) or True,
                                      fetch=lambda: summary(now, {**self.HEALTHY, **pools}, **kwargs))

    def test_alerts_once_and_recovers_once(self):
        state, sent = {}, []
        broken = {"leanfro": {3: (0, 12), 24: (1, 102)}}
        for hours in range(5):
            self.tick(state, self.START + hours * self.HOUR, broken, sent)
        self.assertEqual(len(sent), 1)
        self.assertIn("CI pool **leanfro** fails nearly every build", sent[0])
        self.assertIn("0 of 12 in 3h, 1 of 103 in 24h", sent[0])
        self.assertIn("120 of 129 on the rest of the fleet in 3h", sent[0])
        self.assertIn("job/leanfro", sent[0])
        # The fixed slot's first successes: the 3 h window recovers while 24 h still holds the failures.
        now = self.START + 6 * self.HOUR
        self.tick(state, now, {"leanfro": {3: (2, 1), 24: (3, 103)}}, sent, latest=("success", now - 60))
        self.assertEqual(len(sent), 2)
        self.assertIn("leanfro** builds succeed again", sent[1])
        self.assertIn("closing the alert opened 6h 00m ago", sent[1])
        # A quiet slot or an ordinary failure afterwards does not reopen it from the old 24 h window.
        self.tick(state, now + self.HOUR, {"leanfro": {3: (0, 0), 24: (3, 103)}}, sent)
        self.tick(state, now + 2 * self.HOUR, {"leanfro": {3: (0, 2), 24: (3, 105)}}, sent)
        self.assertEqual(len(sent), 2)
        # A fresh run of fast failures does.
        self.tick(state, now + 4 * self.HOUR, {"leanfro": {3: (0, 11), 24: (3, 116)}}, sent)
        self.assertEqual(len(sent), 3)

    def test_only_a_success_after_the_alert_closes_it(self):
        state, sent = {}, []
        self.tick(state, self.START, {"leanfro": {3: (1, 11), 24: (1, 11)}}, sent)
        self.assertEqual(len(sent), 1)
        # The failures age out of the 3 h window, leaving a success from before the alert.
        now = self.START + self.HOUR
        self.tick(state, now, {"leanfro": {3: (1, 0), 24: (1, 11)}}, sent, latest=("success", self.START - 60))
        self.assertEqual(len(sent), 1)
        now += self.HOUR
        self.tick(state, now, {"leanfro": {3: (2, 0), 24: (2, 11)}}, sent, latest=("success", now - 60))
        self.assertEqual(len(sent), 2)

    def test_reopening_waits_for_windows_that_start_after_the_recovery(self):
        state, sent = {}, []
        self.tick(state, self.START, {"leanfro": {3: (0, 12), 24: (0, 12)}}, sent)
        recovered = self.START + self.HOUR
        self.tick(state, recovered, {"leanfro": {3: (3, 0), 24: (3, 12)}}, sent, latest=("success", recovered - 60))
        self.assertEqual(len(sent), 2)
        # Three hours later by the local clock, but the summary lags: its 3 h window starts before the recovery.
        now = recovered + 3 * self.HOUR
        self.tick(state, now, {"leanfro": {3: (0, 12), 24: (3, 24)}}, sent, through=now - 10 * 60)
        self.assertEqual(len(sent), 2)
        now += self.HOUR
        self.tick(state, now, {"leanfro": {3: (0, 12), 24: (3, 36)}}, sent)
        self.assertEqual(len(sent), 3)

    def test_the_day_window_catches_slow_failures(self):
        sent = []
        self.tick({}, self.START, {"leanfro": {3: (0, 4), 24: (2, 30)}}, sent)
        self.assertEqual(len(sent), 1)
        self.assertIn("in 24h", sent[0])

    def test_thresholds(self):
        cases = [
            ({"leanfro": {3: (0, 9), 24: (0, 9)}}, 0),  # too few builds
            ({"leanfro": {3: (1, 9), 24: (1, 9)}}, 0),  # 10 builds but 10% succeeded
            ({"leanfro": {3: (0, 10), 24: (0, 10)}}, 1),
            ({"leanfro": {3: (2, 3), 24: (2, 40)}}, 0),  # recent builds mostly succeed
            ({"leanfro": {3: (0, 0), 24: (0, 40)}}, 0),  # nothing finished lately
            ({"github": {3: (0, 40), 24: (0, 400)}}, 0),  # not a host's pool
        ]
        for pools, expected in cases:
            with self.subTest(pools=pools):
                sent = []
                self.tick({}, self.START, pools, sent)
                self.assertEqual(len(sent), expected)

    def test_a_failing_fleet_is_not_a_host_fault(self):
        sent = []
        fleet_alert.pools_tick({}, self.START, lambda text: sent.append(text) or True, fetch=lambda: summary(
            self.START, {"leanfro": {3: (0, 12), 24: (0, 100)}, "brett": {3: (5, 5), 24: (50, 50)}}))
        self.assertEqual(sent, [])

    def test_the_day_window_needs_the_fleet_healthy_now(self):
        sent = []
        fleet_alert.pools_tick({}, self.START, lambda text: sent.append(text) or True, fetch=lambda: summary(
            self.START, {"leanfro": {3: (0, 10), 24: (1, 11)}, "brett": {3: (0, 12), 24: (100, 12)}}))
        self.assertEqual(sent, [])

    def test_summaries_missing_a_window_are_unusable(self):
        sent = []
        self.tick({}, self.START, {"leanfro": {3: (0, 12), 24: (0, 100)}, "brett": {3: (20, 2)}}, sent)
        self.assertEqual(sent, [])

    def test_malformed_state_and_truncated_reads_are_survived(self):
        import http.client
        sent = []
        for bad in ({fleet_alert.POOLS_STATE: dict(checked_at="soon")}, {fleet_alert.POOLS_STATE: None},
                    {fleet_alert.POOLS_STATE: dict(pools=dict(leanfro=None))}):
            with self.subTest(state=bad):
                self.assertTrue(fleet_alert.pools_due(bad, self.START))
                self.tick(bad, self.START, {"leanfro": {3: (0, 12), 24: (0, 100)}}, sent)
        self.assertEqual(len(sent), 3)
        def truncated():
            raise http.client.IncompleteRead(b"")
        fleet_alert.pools_tick({}, self.START, sent.append, fetch=truncated)
        self.assertEqual(len(sent), 3)

    def test_checks_at_most_hourly_and_ignores_unusable_summaries(self):
        state, sent, calls = {}, [], []
        def fetch():
            calls.append(1)
            return summary(self.START, {**self.HEALTHY, "leanfro": {3: (0, 12), 24: (0, 100)}}, partial=True)
        for minutes in range(120):
            fleet_alert.pools_tick(state, self.START + minutes * 60, sent.append, fetch=fetch)
        self.assertEqual((len(calls), sent), (2, []))
        stale = {}
        self.tick(stale, self.START, {"leanfro": {3: (0, 12), 24: (0, 100)}}, sent, through=self.START - self.HOUR)
        def broken():
            raise OSError("unreachable")
        fleet_alert.pools_tick({}, self.START, sent.append, fetch=broken)
        self.assertEqual(sent, [])

    def test_failed_delivery_is_retried_next_hour(self):
        state, sent = {}, []
        broken = summary(self.START, {**self.HEALTHY, "leanfro": {3: (0, 12), 24: (0, 100)}})
        fleet_alert.pools_tick(state, self.START, lambda text: False, fetch=lambda: broken)
        self.assertNotIn("leanfro", state[fleet_alert.POOLS_STATE]["pools"])
        fleet_alert.pools_tick(state, self.START + self.HOUR, lambda text: sent.append(text) or True,
                               fetch=lambda: dict(broken, through=summary(self.START + self.HOUR, {})["through"]))
        self.assertEqual(len(sent), 1)

    def test_pool_record_does_not_disturb_host_records(self):
        state = {}
        self.tick(state, self.START, {}, [])
        fleet_alert.tick({"tauchonki": ("m" * 32, report(["working"] * 4, now=self.START))}, state, self.START,
                         lambda text: True)
        self.assertIn(fleet_alert.POOLS_STATE, state)
        self.assertIn("m" * 32, state)


if __name__ == "__main__":
    unittest.main()
