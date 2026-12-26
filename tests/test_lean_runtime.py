import os
import shlex
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import fleet_test_home  # noqa: F401  # isolates HOME, XDG and systemctl; keep before project imports

from tauceti_fleet import host, hostos, lean_pressure, lean_runtime
from tauceti_fleet.capabilities import GIB

hostos.MACOS = False


class LeanRuntime(unittest.TestCase):
    def test_ci_wraps_watchdog_without_invalidating_official_toolchain_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            toolchain = root / "elan/toolchains/snapshot"
            (toolchain / "bin").mkdir(parents=True)
            compiler = toolchain / "bin/lean"
            compiler.write_text("#!/bin/sh\necho compiler\n")
            compiler.chmod(0o755)
            snapshot = compiler.read_bytes()
            watchdog = root / "watchdog"
            (watchdog / "bin").mkdir(parents=True)
            wrapped = watchdog / "bin/lean-real"
            wrapped.symlink_to(compiler)
            entry = watchdog / "bin/lean"
            entry.write_text('#!/bin/sh\nexec "$(dirname "$0")/lean-real" "$@"\n')
            entry.chmod(0o755)
            helper = root / "tauceti-lean"
            helper.write_bytes(Path(lean_pressure.__file__).read_bytes())
            helper.chmod(0o755)
            startup = root / "ci-startup"
            startup.write_text(lean_runtime.STARTUP)
            env = {
                **os.environ,
                "BASH_ENV": str(startup),
                "WATCHDOG_TOOLCHAIN": str(watchdog),
                "TAUCETI_LEAN_WRAPPER": str(helper),
                "SHLVL": "1",
            }
            result = subprocess.run(
                ["bash", "-ec", "bash -ec true"],
                env=env,
                text=True,
                capture_output=True,
                timeout=5,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(wrapped.is_symlink())
            self.assertEqual(compiler.read_bytes(), snapshot)
            self.assertEqual(sorted(p.name for p in toolchain.rglob("*")), ["bin", "lean"])
            result = subprocess.run(
                [str(entry), "--print-prefix"], env={"PATH": os.environ["PATH"]}, text=True, capture_output=True
            )
            self.assertEqual(result.stdout.strip(), str(watchdog))
            result = subprocess.run([str(entry), "--githash"], capture_output=True, text=True)
            self.assertEqual(result.stdout.strip(), "compiler")

    def test_ci_startup_does_not_recurse_through_a_bash_python_shim(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            startup = root / "startup"
            startup.write_text(lean_runtime.STARTUP)
            calls = root / "calls"
            helper = root / "wrapped-python"
            helper.write_text("#!/usr/bin/env bash\nprintf x >> " + shlex.quote(str(calls)) + "\n")
            helper.chmod(0o755)
            (root / "bin").mkdir()
            compiler = root / "compiler"
            compiler.write_text("compiler")
            (root / "bin/lean-real").symlink_to(compiler)
            result = subprocess.run(
                ["bash", "-ec", "true"],
                env={
                    **os.environ,
                    "BASH_ENV": str(startup),
                    "TAUCETI_LEAN_WRAPPER": str(helper),
                    "WATCHDOG_TOOLCHAIN": str(root),
                    "SHLVL": "1",
                },
                text=True,
                capture_output=True,
                timeout=5,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(calls.read_text(), "x")

    def test_ci_install_failure_does_not_block_final_status_reporting(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            startup = root / "startup"
            startup.write_text(lean_runtime.STARTUP)
            (root / "bin").mkdir()
            (root / "bin/lean-real").symlink_to("/bin/false")
            result = subprocess.run(
                ["bash", "-ec", "printf reported"],
                env={
                    **os.environ,
                    "BASH_ENV": str(startup),
                    "TAUCETI_LEAN_WRAPPER": "/bin/false",
                    "WATCHDOG_TOOLCHAIN": str(root),
                    "SHLVL": "1",
                },
                text=True,
                capture_output=True,
                timeout=5,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, "reported")
            self.assertIn("::warning::", result.stderr)

    def test_ci_bootstrap_installs_hook_and_dotenv_without_new_base_image(self):
        commands = lean_runtime.ci_commands()
        text = "\n".join(commands)
        self.assertIn("LAKE_OVERRIDE_LEAN=true", text)
        self.assertIn("BASH_ENV=/opt/tauceti-lean-env", text)
        self.assertIn("--install-watchdog", text)
        self.assertIn("/opt/actions-runner/.env", text)
        subprocess.run(["bash", "-n"], input=text, text=True, check=True)
        with tempfile.TemporaryDirectory() as directory:
            dotenv = Path(directory) / "runner.env"
            command = commands[-1].split("; chown", 1)[0].replace("/opt/actions-runner/.env", shlex.quote(str(dotenv)))
            subprocess.run(["bash", "-c", command], check=True)
            values = dict(line.split("=", 1) for line in dotenv.read_text().splitlines())
            self.assertEqual(values["LAKE_OVERRIDE_LEAN"], "true")
            self.assertEqual(values["LEAN"], "/usr/local/bin/tauceti-lean")
            self.assertEqual(values["BASH_ENV"], "/opt/tauceti-lean-env")

    def test_workers_and_ci_share_parent_ceiling_and_keep_cpu_priorities(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            caps = dict(memory_total=128 * GIB, memory_available=100 * GIB)
            with (
                patch.object(host, "units", return_value=root),
                patch.object(host, "worker_statuses", return_value=[]),
                patch.object(host, "run", return_value=subprocess.CompletedProcess([], 0, stdout="0")),
            ):
                maximum = host.write_slices(dict(ci_allowed=True, ci_memory_gib=64), caps)
            self.assertGreater(maximum, 100 * GIB)
            for name in ("tauceti", "tauceti-fleet-ci", "tauceti-fleet-workers"):
                self.assertIn(f"MemoryMax={int(maximum)}\n", (root / (name + ".slice")).read_text())
            # The ceiling is on the parent, shared with the repair slice beside this one.
            self.assertNotIn("Memory", (root / "tauceti-fleet.slice").read_text())
            self.assertLess(maximum + GIB, caps["memory_total"])
            self.assertIn("CPUWeight=1000", (root / "tauceti-fleet-ci.slice").read_text())
            self.assertIn("CPUWeight=10", (root / "tauceti-fleet-workers.slice").read_text())

    def test_worker_service_prefers_workers_over_ci_for_kernel_oom(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(host, "units", return_value=Path(directory)),
            patch.object(host, "run"),
            patch.object(host.Path, "home", return_value=Path("/home/op")),
            patch.dict(host.os.environ, PATH="/usr/bin:/home/op/.local/bin"),
        ):
            host.start_workers()
            text = (Path(directory) / "tauceti-fleet-workers.service").read_text()
            # A PATH that already lists ~/.local/bin keeps its order.
            self.assertIn('Environment="PATH=/usr/bin:/home/op/.local/bin"\n', text)
            # Only the supervisor is protected; run_workers keeps workers at 500.
            self.assertIn("OOMScoreAdjust=100", text)
            self.assertEqual(host.WORKER_OOM_SCORE_ADJ, 500)

    def test_worker_service_puts_user_tools_ahead_of_system_packages(self):
        # A host whose installing shell lacked ~/.local/bin (a NixOS ssh login) would otherwise run the
        # system package's claude instead of the native installer's.
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(host, "units", return_value=Path(directory)),
            patch.object(host, "run"),
            patch.object(host.Path, "home", return_value=Path("/home/op")),
            patch.dict(host.os.environ, PATH="/run/wrappers/bin:/run/current-system/sw/bin"),
        ):
            host.start_workers()
            text = (Path(directory) / "tauceti-fleet-workers.service").read_text()
            self.assertIn('Environment="PATH=/home/op/.local/bin:/run/wrappers/bin:/run/current-system/sw/bin"\n', text)


if __name__ == "__main__":
    unittest.main()
