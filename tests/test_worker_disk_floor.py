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
    by_path = {os.path.realpath(path): free for path, free in by_path.items()}
    return lambda path: Usage(0, 0, by_path.get(os.path.realpath(path), default) * GIB)


class Shortfall(unittest.TestCase):
    def setUp(self):
        self.store = Path(self.enterContext(passes.tempfile.TemporaryDirectory())).resolve() / "builds"
        self.store.mkdir()
        self.config = dict(worker_env={"TAUCETI_BUILD_CACHE_ROOT": str(self.store)})
        # Every path here shares one device; give each store its own.
        self.absent = None

        def stat(path, **_):
            if self.absent in (path, *path.parents):
                raise FileNotFoundError(path)
            return os.stat_result((0, 0, hash(str(path)), *[0] * 7))

        devices = patch.object(Path, "stat", stat)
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

    def test_a_store_not_yet_created_is_measured_where_it_will_be_made(self):
        self.absent = self.store / "pool"
        new = self.absent / "new-store"
        self.config["worker_env"] = {"TAUCETI_SHARED_REPOSITORIES_DIR": str(new)}
        self.assertIn(f"3.0 GiB free at {new},", self.shortfall({str(self.store): 3}))
        self.assertIsNone(self.shortfall({}))

    def test_a_link_to_a_store_not_yet_created_is_measured_at_its_target(self):
        self.absent = self.store / "pool"
        link = self.store.parent / "mathlib-pool"
        link.symlink_to(self.absent / "new-pool")
        self.config["worker_env"] = {"TAUCETI_SHARED_MATHLIB_ROOT": str(link)}
        self.assertIn(f"3.0 GiB free at {link},", self.shortfall({str(self.store): 3}))
        self.assertIsNone(self.shortfall({str(link.parent): 3}))

    def test_an_empty_worker_setting_selects_the_default_over_the_inherited_one(self):
        old = self.store.parent / "old-pool"
        self.config["worker_env"]["TAUCETI_SHARED_MATHLIB_ROOT"] = ""
        with patch.dict(os.environ, TAUCETI_SHARED_MATHLIB_ROOT=str(old)):
            self.assertIsNone(self.shortfall({str(old): 3}))
            del self.config["worker_env"]["TAUCETI_SHARED_MATHLIB_ROOT"]
            self.assertIn(str(old), self.shortfall({str(old): 3}))

    def test_default_stores_are_checked_at_the_login_home(self):
        login = self.store.parent / "login"
        self.config["worker_env"] = {}
        with patch.object(host.pwd, "getpwuid", return_value=namedtuple("Entry", "pw_dir")(str(login))):
            for store in (".cache/tauceti/builds", ".cache/tauceti/mathlib-builds"):
                self.assertIn(str(login / store), self.shortfall({str(login / store): 3}))
        shared = Path(os.environ["XDG_STATE_HOME"]) / "tauceti/github-shared"
        self.assertIn(f"at {shared},", self.shortfall({str(shared): 3}))
        self.assertIn("github-shared/repositories", self.shortfall({str(shared / "repositories"): 3}))

    def test_parts_of_the_data_root_moved_to_another_filesystem_are_checked_there(self):
        # Worker's per-part migration: each part renamed into the new root, a link left at the old name.
        data = self.store.parent / "data"
        root, moved = data / "worker-data/root", self.store.parent / "other"
        root.mkdir(parents=True)
        for part in ("state", "checkouts", "logs", "host-repositories"):
            (moved / part).mkdir(parents=True)
            (root / part).symlink_to(moved / part)
        probed = []
        usage = free_space({str(moved / "state"): 3})

        def counted(path):
            probed.append(os.path.realpath(path))
            return usage(path)

        with patch.dict(os.environ, TAUCETI_FLEET_DATA=str(data)), patch.object(host.shutil, "disk_usage", counted), \
                patch.object(Path, "is_dir", lambda path: os.path.isdir(path)):
            reason = host.worker_disk_shortfall(self.config)
        self.assertEqual(reason, f"3.0 GiB free at {root / 'state'}, under the 20 GiB worker disk floor")
        # One probe per filesystem, however many stores share it.
        self.assertEqual(len(probed), len(set(probed)))
        self.config["worker_env"]["TAUCETI_SHARED_MATHLIB_ROOT"] = str(self.store)
        probed.clear()
        with patch.dict(os.environ, TAUCETI_FLEET_DATA=str(data)), patch.object(host.shutil, "disk_usage", counted):
            host.worker_disk_shortfall(self.config)
        self.assertEqual(probed.count(str(self.store)), 1)

    def test_workers_with_state_under_the_user_data_root_are_checked_there(self):
        fleet = self.store.parent / "data"
        home = self.store.parent / "home"
        for setting, old in ((str(self.store.parent / "old-data"), self.store.parent / "old-data"),
                             ("~/legacy", home / "legacy")):
            (old / "tauceti/state").mkdir(parents=True)
            with self.subTest(setting), \
                    patch.dict(os.environ, XDG_DATA_HOME=setting, HOME=str(home), TAUCETI_FLEET_DATA=str(fleet)), \
                    patch.object(Path, "is_dir", lambda path: os.path.isdir(path)), \
                    patch.object(Path, "exists", lambda path: os.path.exists(path)):
                self.assertIn(str(old / "tauceti"), self.shortfall({str(old / "tauceti"): 3}))
        with patch.dict(os.environ, XDG_DATA_HOME=setting, HOME=str(home), TAUCETI_FLEET_DATA=str(fleet)), \
                patch.object(Path, "is_dir", lambda path: os.path.isdir(path)), \
                patch.object(Path, "exists", lambda path: os.path.exists(path)):
            (fleet / "worker-data/root/state").mkdir(parents=True)
            self.assertIsNone(self.shortfall({str(old / "tauceti"): 3}))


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

    def test_an_unresolvable_per_user_root_pauses_only_workers_that_would_use_it(self):
        legacy = Path(self.enterContext(passes.tempfile.TemporaryDirectory())) / "legacy"
        legacy.mkdir()
        closed = legacy.parent / "closed"
        closed.mkdir()
        closed.chmod(0)
        self.addCleanup(closed.chmod, 0o700)
        unknown = "~missing_fleet_account_91/cache"
        with patch.object(host.shutil, "disk_usage", lambda path: Usage(0, 0, 500 * GIB)):
            # The worker takes an explicit root first, so the per-user one is never looked at.
            for xdg in (unknown, str(closed / "xdg")):
                with self.subTest(xdg=xdg):
                    store.update_host(worker_env=dict(TAUCETI_LEGACY_DATA_ROOT=str(legacy), XDG_DATA_HOME=xdg))
                    [done] = self.run_passes([passes.RUNNERS])
                    self.assertEqual(done["admission"]["workers"], ["w1", "w2"])
                    self.assertIsNone(done["status"]["error"])
            # Without one the workers cannot place their data, and wait; the controller stays up.
            store.update_host(worker_env=dict(XDG_DATA_HOME=unknown))
            [done] = self.run_passes([passes.RUNNERS])
            self.assertEqual(done["admission"]["workers"], [])
            self.assertIn("cannot tell where the workers keep their data", done["admission"]["reason"])
            self.assertIsNone(done["status"]["error"])

    def test_a_symbolic_link_loop_in_an_unused_per_user_root_pauses_no_workers(self):
        # Worker's is_dir() answers False for the loop, so its workers use Fleet's root and need no pause.
        fleet = store.data_dir() / "worker-data/root"
        (fleet / "state").mkdir(parents=True)
        user = Path(self.enterContext(passes.tempfile.TemporaryDirectory())) / "tauceti"
        user.mkdir()
        (user / "state").symlink_to("state")
        store.update_host(worker_env=dict(XDG_DATA_HOME=str(user.parent)))
        with patch.object(host.shutil, "disk_usage", lambda path: Usage(0, 0, 500 * GIB)):
            [done] = self.run_passes([passes.RUNNERS])
        self.assertEqual(done["admission"]["workers"], ["w1", "w2"])
        self.assertIsNone(done["status"]["error"])
        self.assertEqual(host.worker_store_paths(store.host_config())[0], fleet)


if __name__ == "__main__":
    unittest.main()
