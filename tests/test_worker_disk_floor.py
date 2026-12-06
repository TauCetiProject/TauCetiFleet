import os
import unittest
from collections import namedtuple
from pathlib import Path
from unittest.mock import patch

import fleet_test_home  # noqa: F401  # isolates HOME, XDG and systemctl; keep before project imports
import test_inventory_grace as passes

from tauceti_fleet import host, store

GIB = 1024**3
Usage = namedtuple("Usage", "total used free")


def free_space(by_path, default=500):
    """shutil.disk_usage reporting `by_path[path]` GiB free, `default` elsewhere."""
    return lambda path: Usage(0, 0, by_path.get(str(path), default) * GIB)


class Shortfall(unittest.TestCase):
    def setUp(self):
        self.store = Path(self.enterContext(passes.tempfile.TemporaryDirectory())) / "builds"
        self.store.mkdir()
        self.config = dict(worker_env={"TAUCETI_BUILD_CACHE_ROOT": str(self.store)})
        # Every path here shares one device; give each store its own.
        devices = patch.object(Path, "stat", lambda path, **_: os.stat_result((0, 0, hash(str(path)), *[0] * 7)))
        devices.start()
        self.addCleanup(devices.stop)

    def shortfall(self, by_path, **config):
        with patch.object(host.shutil, "disk_usage", free_space(by_path)):
            return host.worker_disk_shortfall({**self.config, **config})

    def test_space_above_the_floor_everywhere_is_no_shortfall(self):
        self.assertIsNone(self.shortfall({}))

    def test_the_home_filesystem_under_the_floor_is_named(self):
        reason = self.shortfall({str(Path.home()): 3})
        self.assertEqual(reason, f"3.0 GiB free at {Path.home()}, under the 20 GiB worker disk floor")

    def test_a_store_the_worker_environment_places_is_checked(self):
        self.assertIn(str(self.store), self.shortfall({str(self.store): 19}))

    def test_the_floor_is_a_host_setting_and_zero_turns_it_off(self):
        self.assertIsNone(self.shortfall({str(Path.home()): 3}, worker_disk_floor_gib=2))
        self.assertIsNone(self.shortfall({str(Path.home()): 0}, worker_disk_floor_gib=0))
        self.assertIn("50 GiB", self.shortfall({str(Path.home()): 30}, worker_disk_floor_gib=50))

    def test_fleet_data_and_the_worker_data_beneath_it_are_checked(self):
        data = self.store.parent / "data"
        (data / "worker-data/root").mkdir(parents=True)
        with patch.dict(os.environ, TAUCETI_FLEET_DATA=str(data)):
            self.assertIn(f"at {data},", self.shortfall({str(data): 3}))
            self.assertIn("worker-data/root", self.shortfall({str(data / "worker-data/root"): 3}))

    def test_a_home_relative_store_is_read_from_the_login_home(self):
        self.config["worker_env"]["TAUCETI_SHARED_MATHLIB_ROOT"] = "~/mathlib"
        login = Path(self.store.parent / "login")
        (login / "mathlib").mkdir(parents=True)
        with patch.object(host.pwd, "getpwuid", return_value=namedtuple("Entry", "pw_dir")(str(login))):
            self.assertIn(str(login / "mathlib"), self.shortfall({str(login / "mathlib"): 3}))

    def test_a_store_not_yet_created_is_skipped(self):
        self.config["worker_env"]["TAUCETI_SHARED_REPOSITORIES_DIR"] = str(self.store / "absent")
        real = os.stat
        with patch.object(Path, "stat", lambda path, **_: real(path)):
            self.assertIsNone(self.shortfall({}))


class ControllerPass(unittest.TestCase):
    setUp = passes.BrokerOutage.setUp
    run_passes = passes.BrokerOutage.run_passes

    def test_a_full_disk_closes_admission_and_space_reopens_it(self):
        free = iter([500, 3, 500])
        with patch.object(host.shutil, "disk_usage", lambda path: Usage(0, 0, self.gib * GIB)):
            def between(index):
                self.gib = next(free)

            self.gib = next(free)
            first, full, after = self.run_passes([passes.RUNNERS] * 3, between=between)
        self.assertEqual(first["admission"]["workers"], ["w1", "w2"])
        self.assertEqual(full["admission"]["workers"], [])
        self.assertIn("under the 20 GiB worker disk floor", full["admission"]["reason"])
        self.assertEqual(after["admission"]["workers"], ["w1", "w2"])


if __name__ == "__main__":
    unittest.main()
