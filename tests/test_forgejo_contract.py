import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import fleet_test_home  # noqa: F401  # isolates HOME, XDG and systemctl; keep before project imports

from tauceti_fleet import host
from tauceti_fleet.store import FleetError

# The Worker's startup source selection, then the $HOME move its isolate_home makes off macOS before
# the Forgejo source resolves its credential.
PROBE = r"""
import argparse, json, os, sys
from pathlib import Path
from types import SimpleNamespace

from tauceti_worker import worker_sources

isolated = Path(sys.argv[2])
try:
    worker_sources.configure(argparse.Namespace(github=sys.argv[1] == "both", forgejo=True, new_pr_forge="forgejo"))
    os.environ["HOME"] = str(isolated)
    source = worker_sources.native_source(SimpleNamespace(home=isolated))
except BaseException as error:
    print(json.dumps(dict(refused=f"{type(error).__name__}: {error}")))
else:
    print(json.dumps(dict(token_file=str(source.token_file) if source.token_file else None)))
"""


@unittest.skipUnless(os.environ.get("TAUCETI_TEST_WORKER"), "cross-repository Worker executable not supplied")
class ForgejoSourceContract(unittest.TestCase):
    def test_every_environment_fleet_accepts_reaches_the_credential_fleet_checked(self):
        python = Path(os.environ["TAUCETI_TEST_WORKER"]).read_text().splitlines()[0].removeprefix("#!").strip()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home, isolated, explicit = root / "home", root / "slot-home", root / "forgejo-token"
            isolated.mkdir()
            for token in (home / ".config/tauceti-forgejo/worker-token", explicit):
                token.parent.mkdir(parents=True, exist_ok=True)
                token.write_text("test-token\n")
                token.chmod(0o600)
            other = dict(TAUCETI_FORGEJO_REPOSITORY_ID="7", TAUCETI_FORGEJO_TOKEN_FILE=str(explicit))
            environments = [
                {}, dict(TAUCETI_PR="12"), dict(TAUCETI_FORGEJO_TOKEN_FILE=str(explicit)),
                dict(TAUCETI_FORGEJO_REPO="Other/Repo", TAUCETI_FORGEJO_REPOSITORY_ID="7"),
                dict(TAUCETI_REPO="Other/Repo"), dict(TAUCETI_FORGEJO_REPOSITORY_ID="0"),
                dict(other, TAUCETI_REPO="Other/Repo", TAUCETI_FORGEJO_ORIGIN="https://forge.example"),
                dict(other, TAUCETI_FORGEJO_ORIGIN="https://forge.example"),
            ]
            for origin in ("https://git.taucetiproject.org", "https://GIT.taucetiproject.org/",
                           "https://git.taucetiproject.org:443", ""):
                environments += [dict(TAUCETI_FORGEJO_ORIGIN=origin),
                                 dict(TAUCETI_FORGEJO_ORIGIN=origin, TAUCETI_FORGEJO_TOKEN_FILE=str(explicit))]
            accepted = 0
            for slots, counts in (("both", dict(both_forge_workers=1)), ("forgejo", dict(forgejo_workers=1))):
                for env in environments:
                    with self.subTest(slots=slots, env=env):
                        try:
                            with patch.object(Path, "home", return_value=home):
                                expected = host.forgejo_credential_path(dict(counts, worker_env=env))
                        except FleetError:
                            continue
                        accepted += 1
                        result = subprocess.run(
                            [python, "-c", PROBE, slots, str(isolated)], capture_output=True, text=True, check=True,
                            env={"PATH": os.environ["PATH"], "HOME": str(home), **env},
                        )
                        self.assertEqual(json.loads(result.stdout.splitlines()[-1]), dict(token_file=str(expected)))
            self.assertGreater(accepted, 10)
