"""Ordinary CI uses staging's one-file RAM margin while worker rounds are paused for memory."""

import json
import os
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import fleet_test_home  # noqa: F401  # isolates HOME, XDG and systemctl; keep before project imports

from tauceti_fleet import ci_priority, host, lean_host, lean_pressure, store

GIB = 1024**3
TOTAL = 112 * GIB
# Between the one-file (about 10.1 GiB) and two-file (about 19 GiB) margins of a 112 GiB ceiling.
BETWEEN = 15
PAUSED = ["host memory headroom low"]


def workers(*states):
    return [dict(id=f"w{i}", alive=True, state=state) for i, state in enumerate(states)]


class ControllerRelief(unittest.TestCase):
    config = dict(workers_enabled=True)

    def test_paused_for_ram_with_no_round_running(self):
        self.assertTrue(host.ci_memory_relief(self.config, PAUSED, 0, workers("waiting-capacity", "idle", "backoff")))

    def test_a_running_or_surveying_round_keeps_the_normal_margin(self):
        for state in ("running", "surveying", "verifying", "working", "checking-quota", None, "something-new"):
            with self.subTest(state=state):
                self.assertFalse(host.ci_memory_relief(self.config, PAUSED, 0, workers("waiting-capacity", state)))

    def test_unknown_liveness_counts_as_possibly_running(self):
        for alive in (None, "yes"):
            with self.subTest(alive=alive):
                record = dict(id="w", alive=alive, state="running")
                self.assertFalse(host.ci_memory_relief(self.config, PAUSED, 0, [record]))
                self.assertFalse(host.ci_memory_relief(self.config, PAUSED, 0, [dict(record, state=None)]))

    def test_only_dead_workers_are_ignored(self):
        gone = dict(id="gone", alive=False, state="running", phase="fix")
        self.assertTrue(host.ci_memory_relief(self.config, PAUSED, 0, [gone, *workers("waiting-capacity")]))

    def test_a_launched_session_waiting_for_budget_keeps_the_normal_margin(self):
        # It continues when budget allows, whatever worker admission says.
        for state in ("waiting-budget", "waiting-quota"):
            with self.subTest(state=state):
                in_round = dict(id="w", alive=True, state=state, phase="review")
                self.assertFalse(host.ci_memory_relief(self.config, PAUSED, 0, [in_round]))
                self.assertTrue(host.ci_memory_relief(self.config, PAUSED, 0, [dict(in_round, phase=None)]))

    def test_rounds_waiting_for_admission_or_backing_off_allow_relief(self):
        # An unlaunched API context waits for admission, which stays closed during relief.
        waiting = [dict(id="a", alive=True, state="waiting-capacity", phase="fix"),
                   dict(id="b", alive=True, state="backoff", phase="review")]
        self.assertTrue(host.ci_memory_relief(self.config, PAUSED, 0, waiting))

    def test_workers_resuming_restore_the_normal_margin(self):
        # Pressure cleared: the scaler ramps workers back in, even before any round starts.
        self.assertFalse(host.ci_memory_relief(self.config, [], 10, workers("waiting-capacity")))
        self.assertFalse(host.ci_memory_relief(self.config, [], 0, workers("waiting-capacity")))
        self.assertFalse(host.ci_memory_relief(self.config, PAUSED, 1, workers("waiting-capacity")))

    def test_other_pauses_keep_the_normal_margin(self):
        working_set = ["worker working set near hard memory limit"]
        self.assertFalse(host.ci_memory_relief(self.config, working_set, 0, workers("waiting-capacity")))

    def test_host_without_workers_keeps_the_normal_margin(self):
        self.assertFalse(host.ci_memory_relief(dict(workers_enabled=False), [], 0, []))
        self.assertFalse(host.ci_memory_relief(dict(workers_enabled=False), PAUSED, 0, []))


class PublisherRelief(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        environment = patch.dict(os.environ, TAUCETI_FLEET_STATE=str(self.root))
        environment.start()
        self.addCleanup(environment.stop)
        self.clock = 1000.0
        self.cpu = [0, 0]
        self.busy_cpu = False
        self.available = BETWEEN * GIB
        self.receipts = []
        self.listeners = {}
        self.clients = {}
        self.request = 0

    def guest(self, name, kinds):
        directory = self.root / "vms" / name
        directory.mkdir(parents=True)
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(listener.close)
        listener.bind(str(directory / "pressure.sock"))
        listener.listen()
        listener.settimeout(1)
        self.listeners[name] = listener
        self.receipts.append(dict(directory=str(directory), ci_kinds=kinds))

    def status(self, *, relief, age=2, admitted=(), **extra):
        value = dict(ci_vms=self.receipts, observed_at=self.clock - age, **extra)
        if relief is not None:
            value["ci_memory_relief"] = relief
        store.atomic(self.root / "status.json", value)
        self.admit(admitted)

    def admit(self, admitted):
        store.atomic(self.root / "admission.json", dict(version=1, expires_at=self.clock + 25, workers=list(admitted)))

    def cpu_sample(self):
        self.cpu[0] += 100
        self.cpu[1] += 5 if self.busy_cpu else 90
        return tuple(self.cpu)

    def step(self):
        with patch.object(lean_pressure, "cpu_sample", side_effect=self.cpu_sample), \
                patch.object(lean_host, "worker_cpu", return_value=0), \
                patch.object(lean_host.time, "time", return_value=self.clock), \
                patch.object(lean_host.time, "monotonic", return_value=self.clock), \
                patch.object(lean_pressure, "memory", return_value=(TOTAL, self.available)):
            self.publisher.step()
        # Past the quarter-second ramp allowance of the previous step's grants.
        self.clock += 1

    def start(self):
        with patch.object(lean_pressure, "cpu_sample", side_effect=self.cpu_sample):
            self.publisher = lean_host.Publisher(collect=False)
        self.addCleanup(self.publisher.close)
        self.step()
        for name, listener in self.listeners.items():
            client, _ = listener.accept()
            self.addCleanup(client.close)
            client.settimeout(1)
            self.clients[name] = client
        self.frames()

    def frames(self):
        result = {}
        for name, client in self.clients.items():
            lines = client.recv(65536).decode().splitlines()
            result[name] = json.loads(lines[-1])
        return result

    def ask(self, waiting):
        """Each named guest sends a fresh request; the publisher answers in one step."""
        for name, client in self.clients.items():
            self.request += 1
            n = waiting.get(name, 0)
            client.sendall(f"{self.request if n else 0}:{n}\n".encode())
        self.step()
        return self.frames()

    def report(self):
        return store.read(self.root / "lean-host-pressure.json")["ci_memory_relief"]

    def test_nightly_gets_permits_down_to_the_staging_margin_during_relief(self):
        self.guest("nightly", ["nightly"])
        self.status(relief=True)
        self.start()
        nightly = self.ask(dict(nightly=42))["nightly"]
        self.assertTrue(nightly["permit"])
        # (15 - 10.1) GiB of credits: no more than one worst-file margin is left free.
        self.assertEqual(nightly["starts"], 1)
        self.assertEqual(nightly["priority"], "normal")
        self.assertEqual(nightly["memory_margin"], "one_file")
        self.assertEqual(nightly["cpu_percent"], nightly["observed_cpu_percent"])
        self.assertEqual(self.report(), dict(active=True, guests=1))

    def test_transitions_both_ways(self):
        self.guest("nightly", ["nightly"])
        self.status(relief=False)
        self.start()
        self.assertEqual(self.ask(dict(nightly=42))["nightly"]["permit"], 0)
        self.status(relief=True)
        self.assertTrue(self.ask(dict(nightly=42))["nightly"]["permit"])
        # Workers resume: the next request already uses the two-file margin.
        self.status(relief=False)
        nightly = self.ask(dict(nightly=42))["nightly"]
        self.assertEqual(nightly["permit"], 0)
        self.assertEqual(nightly["memory_margin"], "two_file")
        self.assertEqual(self.report(), dict(active=False, guests=0))

    def test_reopened_worker_admission_ends_relief_before_the_status_catches_up(self):
        # The controller writes admission.json first; status.json still says relief.
        self.guest("nightly", ["nightly"])
        self.status(relief=True)
        self.start()
        self.assertTrue(self.ask(dict(nightly=42))["nightly"]["permit"])
        self.admit(["w1"])
        self.assertEqual(self.ask(dict(nightly=42))["nightly"]["permit"], 0)
        (self.root / "admission.json").unlink()
        self.assertEqual(self.ask(dict(nightly=42))["nightly"]["permit"], 0)

    def test_never_admits_below_the_staging_margin(self):
        self.guest("nightly", ["nightly"])
        self.status(relief=True)
        self.available = int(ci_priority.headroom(TOTAL, staging=True))
        self.start()
        self.assertEqual(self.ask(dict(nightly=42))["nightly"]["permit"], 0)

    def test_relief_keeps_the_cpu_limit_for_ordinary_ci(self):
        self.guest("nightly", ["nightly"])
        self.status(relief=True)
        self.busy_cpu = True
        self.start()
        self.assertEqual(self.ask(dict(nightly=42))["nightly"]["permit"], 0)

    def test_a_waiting_staging_guest_keeps_the_band_to_itself(self):
        self.guest("nightly", ["nightly"])
        self.guest("staging", ["staging"])
        self.status(relief=True)
        # 19 GiB: just below the two-file margin, two one-file credits. Staging takes one;
        # the one left would admit the nightly if a waiting staging guest did not hold relief off.
        self.available = 19 * GIB
        self.assertLess(self.available, ci_priority.headroom(TOTAL))
        self.start()
        frames = self.ask(dict(nightly=42, staging=1))
        self.assertTrue(frames["staging"]["permit"])
        self.assertEqual(frames["staging"]["starts"], 1)
        self.assertEqual(frames["nightly"]["permit"], 0)
        self.assertEqual(frames["nightly"]["memory_margin"], "two_file")
        # An idle staging guest leaves relief in force.
        frames = self.ask(dict(nightly=42))
        self.assertTrue(frames["nightly"]["permit"])
        self.assertEqual(frames["staging"]["permit"], 0)

    def test_stale_or_missing_relief_fails_closed(self):
        self.guest("nightly", ["nightly"])
        self.status(relief=True, age=lean_host.RELIEF_STATUS_SECONDS + 5)
        self.start()
        self.assertEqual(self.ask(dict(nightly=42))["nightly"]["permit"], 0)
        self.status(relief="yes")
        self.assertEqual(self.ask(dict(nightly=42))["nightly"]["permit"], 0)

    def test_host_without_workers_is_unchanged(self):
        # The controller of a CI-only host never sets the flag.
        self.guest("nightly", ["nightly"])
        self.status(relief=False, workers_enabled=False, memory_pressure=[])
        self.start()
        self.assertEqual(self.ask(dict(nightly=42))["nightly"]["permit"], 0)
        self.status(relief=None)
        self.assertEqual(self.ask(dict(nightly=42))["nightly"]["permit"], 0)


class GuestRelief(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.target = self.root / "pressure.json"
        required = self.root / "required"
        required.touch()
        for name, value in (("HOST_PRESSURE", self.target), ("HOST_REQUIRED", required)):
            p = patch.object(lean_pressure, name, value)
            p.start()
            self.addCleanup(p.stop)

    def allowed(self, **policy):
        observation = dict(version=1, at=100, cpu_percent=20, memory_total=TOTAL, memory_available=BETWEEN * GIB)
        self.target.write_text(json.dumps(dict(ci_priority.frame(observation, **policy), received_monotonic=100)))
        with patch.object(lean_pressure.time, "time", return_value=100), \
                patch.object(lean_pressure.time, "monotonic", return_value=100), \
                patch.object(lean_pressure, "memory", return_value=(TOTAL, 30 * GIB)):
            return lean_pressure.capacity_available()

    def test_ordinary_guest_wrapper_accepts_the_one_file_margin_only_during_relief(self):
        self.assertFalse(self.allowed())
        self.assertTrue(self.allowed(one_file=True))
        self.assertTrue(self.allowed(staging=True))


if __name__ == "__main__":
    unittest.main()
