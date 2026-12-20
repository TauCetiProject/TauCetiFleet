"""Worker admission that keeps the CI-idle reserve while CI is busy, on hosts that opt in (decision 473)."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import fleet_test_home  # noqa: F401  # isolates HOME, XDG and systemctl; keep before project imports

from tauceti_fleet import capacity, host, store

GIB = 1024**3
# tauchonki: 12.5 GiB reserve while CI is idle, 20.0 GiB while a CI guest is busy.
CAPS = dict(memory_total=int(125.4 * GIB), memory_available=int(16 * GIB))


class IdleReserve(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        environment = patch.dict(os.environ, {"TAUCETI_FLEET_" + key.upper(): str(Path(temporary.name) / key)
                                             for key in ("config", "state", "data")})
        environment.start()
        self.addCleanup(environment.stop)
        self.config = store.update_host(ci_enabled=True, workers_enabled=True, max_workers=60)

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


if __name__ == "__main__":
    unittest.main()
