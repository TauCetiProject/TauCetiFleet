"""Worker admission that keeps the CI-idle reserve while CI is busy, on hosts that opt in (decision 473)."""

import os
import signal
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import fleet_test_home  # noqa: F401  # isolates HOME, XDG and systemctl; keep before project imports

from tauceti_fleet import capacity, host, store

GIB = 1024**3
# tauchonki: 12.5 GiB reserve while CI is idle, 20.0 GiB while a CI guest is busy.
CAPS = dict(memory_total=int(125.4 * GIB), memory_available=int(16 * GIB))


class Home(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        environment = patch.dict(os.environ, {"TAUCETI_FLEET_" + key.upper(): str(Path(temporary.name) / key)
                                             for key in ("config", "state", "data")})
        environment.start()
        self.addCleanup(environment.stop)
        self.config = store.update_host(ci_enabled=True, workers_enabled=True, max_workers=60)


class IdleReserve(Home):
    def reserves(self, config):
        return [round(host.admission_reserve(config, CAPS, ci_busy=busy) / GIB, 1) for busy in (False, True)]

    def test_off_by_default_keeps_the_busy_ci_reserve(self):
        self.assertNotIn(capacity.IDLE_RESERVE, self.config)
        self.assertFalse(capacity.idle_reserve(self.config))
        self.assertEqual(self.reserves(self.config), [12.5, 20.0])
        self.assertEqual(self.reserves(dict(self.config, **{capacity.IDLE_RESERVE: False})), [12.5, 20.0])

    def test_on_keeps_the_idle_reserve_while_ci_is_busy(self):
        config = dict(self.config, **{capacity.IDLE_RESERVE: True})
        self.assertEqual(self.reserves(config), [12.5, 12.5])
        # Only admission moves: the worker slice's memory.high still leaves CI one worst-case file.
        self.assertGreater(host.worker_cache_headroom(CAPS, ci_busy=True), host.worker_cache_headroom(CAPS))

    def test_the_reserve_reaches_admission(self):
        config = dict(self.config, **{capacity.IDLE_RESERVE: True})
        scaler = host.Scaler()
        target, reason = scaler.step(now=0, enabled=True, ci_busy=True, available=CAPS["memory_available"],
                                     reserve=host.admission_reserve(config, CAPS, ci_busy=True), idle=0, maximum=60)
        # 16 GiB available is above 12.5 GiB: no shortfall.
        self.assertEqual(target, 60)
        self.assertNotIn("below reserve", reason)
        target, reason = host.Scaler().step(now=0, enabled=True, ci_busy=True, available=CAPS["memory_available"],
                                            reserve=host.admission_reserve(self.config, CAPS, ci_busy=True),
                                            idle=0, maximum=60)
        self.assertLess(target, 60)
        self.assertIn("16.0 GiB available against a 20.0 GiB reserve", reason)

    def test_live_switch(self):
        with patch.object(host, "resources", return_value=CAPS), patch.object(host, "run") as run:
            shown = host.rpc(dict(action="idle-reserve", setting=None))
            on = host.rpc(dict(action="idle-reserve", setting="on"))
            off = host.rpc(dict(action="idle-reserve", setting="off"))
        run.assert_not_called()
        self.assertEqual((shown["worker_idle_reserve_during_ci"], shown["reserve_ci_busy_gib"]), (False, 20.0))
        self.assertEqual((on["worker_idle_reserve_during_ci"], on["reserve_ci_busy_gib"]), (True, 12.5))
        self.assertEqual(on["reserve_ci_idle_gib"], 12.5)
        self.assertFalse(off["worker_idle_reserve_during_ci"])
        config = store.host_config()
        self.assertIs(config[capacity.IDLE_RESERVE], False)
        self.assertTrue(config["ci_enabled"] and config["workers_enabled"])
        self.assertEqual(config["max_workers"], 60)
        with self.assertRaises(store.FleetError):
            host.rpc(dict(action="idle-reserve", setting="maybe"))
        with self.assertRaises(store.FleetError):
            capacity.validate_idle_reserve({capacity.IDLE_RESERVE: "on"})


class ControllerPasses(Home):
    """The controller applies the switch on its next pass while a CI guest is busy."""

    def run_passes(self, settings):
        """One controller pass per entry of `settings` (the switch before that pass): what it published."""
        clock = [1_000_000.0]
        passes, handlers, current = [], {}, {}

        def publish(path, value):
            name = Path(path).name
            if name == "admission.json":
                current["admission"] = value
            elif name == "status.json":
                passes.append(dict(current, status=value))
                current.clear()
                clock[0] += 30
                if len(passes) == len(settings):
                    handlers[signal.SIGTERM]()
                else:
                    store.update_host(**{capacity.IDLE_RESERVE: settings[len(passes)]})

        def refresh(config, caps, memory, *, ci_busy=False):
            current["memory_high_ci_busy"] = ci_busy

        store.update_host(**{capacity.IDLE_RESERVE: settings[0]})
        with (
            patch.multiple(
                host,
                install_pressure_service=Mock(),
                resources=Mock(return_value=dict(CAPS)),
                cpu_sample=Mock(return_value=(10, 9)),
                collect_ci_results=Mock(),
                worker_config=Mock(return_value=[f"w{n}" for n in range(1, 61)]),
                start_workers=Mock(),
                worker_statuses=Mock(return_value=[]),
                worker_memory=Mock(return_value=dict(pinned=0, working_set=0, swap=0, maximum=100 * GIB)),
                refresh_worker_memory=refresh,
                refresh_repair_memory=Mock(return_value={}),
                event=Mock(),
                atomic=publish,
            ),
            patch.object(host.github, "runners", return_value=[dict(id=7, status="online", busy=True)]),
            patch.object(host.ci_pool, "priority_observation", return_value=None),
            patch.object(host.ci_pool, "plan", return_value={0}),
            patch.object(host.vm, "slots_in_use", return_value=[0]),
            patch.object(host.vm, "outstanding", return_value=False),
            patch.object(host.CISlot, "step", autospec=True,
                         side_effect=lambda *a, **k: dict(slot=0, instance="guest-0", runner_id=7, busy=True)),
            patch.object(host.signal, "signal", side_effect=handlers.__setitem__),
            patch.object(host.time, "sleep"),
            patch.object(host.time, "time", side_effect=lambda: clock[0]),
        ):
            host.daemon()
        return passes

    def test_off_on_off_while_ci_is_busy(self):
        passes = self.run_passes([False, True, False])
        self.assertEqual(len(passes), 3)
        for record in passes:
            self.assertTrue(record["status"]["ci_busy"])
            # The worker slice's memory.high keeps its busy-CI headroom whatever the switch.
            self.assertTrue(record["memory_high_ci_busy"])
        reserves = [round(record["status"]["worker_admission_reserve"] / GIB, 1) for record in passes]
        self.assertEqual(reserves, [20.0, 12.5, 20.0])
        # 16 GiB available is short of 20.0 GiB but not of 12.5 GiB.
        low = ["host memory headroom low" in record["status"]["memory_pressure"] for record in passes]
        self.assertEqual(low, [True, False, True])
        self.assertTrue(passes[0]["status"]["worker_admission"]["reason"].startswith(
            "host memory headroom below reserve: 16.0 GiB available against a 20.0 GiB reserve"))
        self.assertNotIn("below reserve", passes[1]["status"]["worker_admission"]["reason"])
        self.assertTrue(passes[2]["status"]["worker_admission"]["reason"].startswith(
            "host memory headroom below reserve: 16.0 GiB available against a 20.0 GiB reserve"))


if __name__ == "__main__":
    unittest.main()
