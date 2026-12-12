import ast
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import fleet_test_home

from tauceti_fleet import activity, host, hostos, monitoring, report, store

hostos.MACOS = False

TESTS = Path(__file__).resolve().parent


def under(path, directory):
    return Path(path).resolve().is_relative_to(directory)


class HomeIsolation(unittest.TestCase):
    """A test run must never write under the real home or drive the real user systemd manager."""

    def test_every_test_module_imports_the_isolation_before_any_project_code(self):
        def project(node):
            if isinstance(node, ast.ImportFrom) and node.level:
                return True
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module or ""]
            return any(name.split(".")[0] not in sys.stdlib_module_names for name in names)

        late = []
        for path in sorted(TESTS.glob("test_*.py")):
            body = ast.parse(path.read_text(), str(path)).body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                body = body[1:]  # docstring
            for node in body:
                if isinstance(node, ast.Import) and [a.name for a in node.names] == ["fleet_test_home"]:
                    break
                if not isinstance(node, (ast.Import, ast.ImportFrom)) or project(node):
                    late.append(path.name)
                    break
            else:
                late.append(path.name)
        self.assertEqual(late, [], "import fleet_test_home before any non-standard-library import or other module code")

    def test_home_relative_paths_resolve_inside_the_temporary_home(self):
        home = fleet_test_home.HOME
        paths = [Path.home(), Path("~").expanduser(), Path(os.path.expanduser("~")), host.units(),
                 store.config_dir(), store.state_dir(), store.data_dir(), activity.activity_root(), report.budget_path()]
        for path in paths:
            self.assertTrue(under(path, home), path)
        self.assertEqual(Path(shutil.which("systemctl")), fleet_test_home.BIN / "systemctl")

    def test_installing_units_writes_only_temporary_files_and_calls_the_recording_systemctl(self):
        home = Path(tempfile.mkdtemp(dir=fleet_test_home.ROOT))
        environment = patch.dict(os.environ, dict(
            HOME=str(home), XDG_CONFIG_HOME=str(home / ".config"), TAUCETI_FLEET_CONFIG=str(home / "config"),
            TAUCETI_FLEET_STATE=str(home / "state"), TAUCETI_FLEET_DATA=str(home / "data")))
        environment.start()
        self.addCleanup(environment.stop)
        store.update_host(ci_broker_url="https://broker.invalid")
        before = fleet_test_home.SYSTEMCTL_LOG.read_text() if fleet_test_home.SYSTEMCTL_LOG.exists() else ""
        host.install_service(restart=True)
        monitoring.install_local()
        self.assertEqual(host.units(), home / ".config/systemd/user")
        names = {path.name for path in host.units().iterdir()}
        self.assertLessEqual({"tauceti-fleet.service", "tauceti-fleet-pressure.service",
                              "tauceti-fleet-monitoring.service"}, names)
        calls = fleet_test_home.SYSTEMCTL_LOG.read_text()[len(before):].splitlines()
        self.assertIn("--user restart tauceti-fleet.service", calls)
        self.assertIn("--user restart tauceti-fleet-monitoring.service", calls)
        self.assertEqual(fleet_test_home.real_unit_files_mentioning_root(), [])


if __name__ == "__main__":
    unittest.main()
