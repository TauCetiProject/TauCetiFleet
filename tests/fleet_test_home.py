"""Give the test run a throwaway home directory and a recording `systemctl`.

Every test module imports this before anything outside the standard library (test_home_isolation
checks that); `tests/__init__.py` imports it too, for package-qualified runs such as
`python -m unittest tests.test_ci_tree`.
Fleet writes systemd user units under `~/.config/systemd/user`, keeps state under `~/.local`
and `~/.config`, and runs `systemctl --user`. Setting only TAUCETI_FLEET_CONFIG, _STATE and
_DATA is not enough: a test run once rewrote a host's real controller units with temporary
paths and enabled and restarted them.

Importing this module, before any test runs:
- points HOME and the XDG base directories at a new temporary directory;
- drops every inherited TAUCETI_* variable except the TAUCETI_TEST_* test controls, then points TAUCETI_FLEET_CONFIG, _STATE and _DATA
  inside that home, so a developer's own settings cannot leak in;
- puts a `systemctl` first on PATH that records its arguments and succeeds without output.
- points TAUCETI_FLEET_MEMORY_PSI and TAUCETI_FLEET_SLICE_MEMORY_PSI at a missing file, so neither
  the host's nor its Fleet slice's memory pressure (PSI) moves a controller pass's worker allowance;
- reports at least 1 TiB free from `shutil.disk_usage`, so a controller pass under test never pauses
  its workers for the free space of the machine running the tests.

At exit it fails the run if any unit file under the real home mentions the temporary directory.
"""

import atexit
import os
import pwd
import shutil
import sys
import tempfile
from pathlib import Path


def _real_homes():
    homes = {Path(pwd.getpwuid(os.getuid()).pw_dir)}
    if os.environ.get("HOME"):
        homes.add(Path(os.environ["HOME"]))
    return frozenset(home.resolve() for home in homes)


if "TAUCETI_FLEET_TEST_ROOT" in os.environ and Path(os.environ["TAUCETI_FLEET_TEST_ROOT"]).is_dir():
    # A child Python started by a test inherits the isolated environment; keep it.
    OWNER = False
    ROOT = Path(os.environ["TAUCETI_FLEET_TEST_ROOT"])
    REAL_HOMES = frozenset(Path(p) for p in os.environ["TAUCETI_FLEET_TEST_REAL_HOMES"].split(os.pathsep))
else:
    OWNER = True
    REAL_HOMES = _real_homes()
    ROOT = Path(tempfile.mkdtemp(prefix="tauceti-fleet-tests-")).resolve()
    atexit.register(shutil.rmtree, ROOT, True)

HOME = ROOT / "home"
BIN = ROOT / "bin"
SYSTEMCTL_LOG = ROOT / "systemctl.log"

# TAUCETI_TEST_* variables are test controls that CI supplies (for example TAUCETI_TEST_WORKER).
for _name in [name for name in os.environ if name.startswith("TAUCETI_") and not name.startswith("TAUCETI_TEST_")]:
    del os.environ[_name]
os.environ.update(
    TAUCETI_FLEET_TEST_ROOT=str(ROOT),
    TAUCETI_FLEET_TEST_REAL_HOMES=os.pathsep.join(str(home) for home in sorted(REAL_HOMES)),
    HOME=str(HOME),
    XDG_CONFIG_HOME=str(HOME / ".config"),
    XDG_STATE_HOME=str(HOME / ".local/state"),
    XDG_DATA_HOME=str(HOME / ".local/share"),
    XDG_CACHE_HOME=str(HOME / ".cache"),
    TAUCETI_FLEET_CONFIG=str(HOME / ".config/tauceti-fleet"),
    TAUCETI_FLEET_STATE=str(HOME / ".local/state/tauceti-fleet"),
    TAUCETI_FLEET_DATA=str(HOME / ".local/share/tauceti-fleet"),
    # A file that does not exist: no host memory pressure reading, so the machine running the tests
    # cannot move a controller pass's worker allowance. Tests that want one supply it.
    TAUCETI_FLEET_MEMORY_PSI=str(ROOT / "no-memory-psi"),
    TAUCETI_FLEET_SLICE_MEMORY_PSI=str(ROOT / "no-memory-psi"),
)
HOME.mkdir(parents=True, exist_ok=True)
BIN.mkdir(exist_ok=True)
_systemctl = BIN / "systemctl"
if not _systemctl.exists():
    _systemctl.write_text(
        "#!/bin/sh\n"
        f"printf '%s\\n' \"$*\" >> '{SYSTEMCTL_LOG}'\n"
        "exit 0\n"
    )
    _systemctl.chmod(0o755)
if os.environ.get("PATH", "").split(os.pathsep)[0] != str(BIN):
    os.environ["PATH"] = str(BIN) + os.pathsep + os.environ.get("PATH", os.defpath)

_disk_usage = shutil.disk_usage
shutil.disk_usage = lambda path: (usage := _disk_usage(path))._replace(free=max(usage.free, 1 << 40))


def real_unit_files_mentioning_root():
    """Unit files under a real home that name this run's temporary directory."""
    found = []
    for home in REAL_HOMES:
        directory = home / ".config/systemd/user"
        if not directory.is_dir():
            continue
        for path in directory.rglob("*"):
            try:
                if path.is_file() and str(ROOT) in path.read_text(errors="replace"):
                    found.append(path)
            except OSError:
                continue
    return sorted(found)


def _check_real_home():
    leaked = real_unit_files_mentioning_root()
    if leaked:
        sys.stderr.write("tests wrote these real systemd user units (they name " + str(ROOT) + "):\n")
        sys.stderr.writelines("  " + str(path) + "\n" for path in leaked)
        sys.stderr.flush()
        os._exit(1)


if OWNER:
    # Registered after the cleanup above, so it runs first.
    atexit.register(_check_real_home)
