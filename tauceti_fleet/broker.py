"""Host-scoped CI enrollment. GitHub credentials never enter volunteer hosts."""

import getpass
import json
import re
import secrets
import socket
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from .store import FleetError, atomic, config_dir, host_config, locked, read

DEFAULT_URL = "https://fleet.taucetiproject.org"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise FleetError("CI broker redirected an authenticated request; check its configured HTTPS origin")


def open_request(req):
    opener = urllib.request.build_opener(NoRedirect())
    for attempt in range(3):
        try:
            return opener.open(req, timeout=60)
        except urllib.error.URLError as exc:
            # DNS resolution fails before a request can be transmitted. Other
            # transport failures may have mutated state and must not be retried.
            if not isinstance(exc.reason, socket.gaierror) or attempt == 2:
                raise
            time.sleep(0.2)


def validate_url(value):
    url = urllib.parse.urlsplit(value)
    if url.scheme != "https" or not url.hostname or url.username or url.password or url.query or url.fragment or url.path not in ("", "/"):
        raise FleetError("CI broker must be an HTTPS origin without a path, credentials, query, or fragment")
    return value.rstrip("/")


def credential(config):
    """The machine's own broker credential; the controller needs it every loop."""
    file = Path(config["ci_broker_token_file"])
    if file.stat().st_mode & 0o077:
        raise FleetError("CI enrollment credential must be private; use chmod 600")
    token = file.read_text().strip()
    if not token or any(c.isspace() for c in token):
        raise FleetError("Invalid CI enrollment credential")
    return token


def request(config, path, *, method="GET", data=None, token=None):
    origin = validate_url(config["ci_broker_url"])
    if not path.startswith("/v1/") or "?" in path or "#" in path:
        raise FleetError("Invalid CI broker endpoint")
    if token is None:
        token = credential(config)
    if not token or any(c.isspace() for c in token):
        raise FleetError("Invalid CI enrollment credential")
    req = urllib.request.Request(
        origin + path,
        data=json.dumps(data).encode() if data is not None else None,
        method=method,
        headers={"Authorization": "Bearer " + token, "X-Fleet-Machine": config["machine_id"],
                 "Content-Type": "application/json", "User-Agent": "TauCetiFleet/host"},
    )
    try:
        with open_request(req) as response:
            raw = response.read(4 * 1024 * 1024 + 1)
            if len(raw) > 4 * 1024 * 1024:
                raise FleetError("CI broker response exceeds observation limit")
            return json.loads(raw)
    except urllib.error.HTTPError as exc:
        raise FleetError(f"CI broker returned HTTP {exc.code}; check enrollment, host capacity, and operator service status") from None
    except (OSError, ValueError) as exc:
        reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
        if isinstance(reason, ssl.SSLError):
            raise FleetError(tls_failure(reason)) from None
        raise FleetError("CI broker unavailable; retry after checking connectivity") from None


def tls_failure(exc, python=None):
    detail = getattr(exc, "verify_message", None) or getattr(exc, "reason", None) or type(exc).__name__
    paths = ssl.get_default_verify_paths()
    return (f"CI broker TLS failed under {python or sys.executable} ({detail}); "
            f"its CA file is {paths.cafile or paths.openssl_cafile}")


def handshake(url, timeout=20):
    """Exit 3 with a message if this interpreter cannot verify the broker's certificate."""
    origin = urllib.parse.urlsplit(validate_url(url))
    try:
        port = origin.port or 443
        context = ssl.create_default_context()
        with socket.create_connection((origin.hostname, port), timeout=timeout) as raw:
            with context.wrap_socket(raw, server_hostname=origin.hostname):
                pass
    except ssl.SSLCertVerificationError as exc:
        print(tls_failure(exc))
        raise SystemExit(3) from None
    except (OSError, ValueError):
        # Unreachable, reset, or a malformed port: not this interpreter's CA
        # store. The new controller reports these itself.
        pass


def check_tls(config, python, environment, *, timeout=40):
    """Refuse an interpreter that cannot verify the broker's certificate.

    A live update writes the interpreter running it into the controller's
    launcher. Under `uvx` that can be a uv-managed CPython, which looks for CA
    certificates in /etc/ssl/cert.pem; NixOS has none there, so every broker
    call from the new controller failed and the update rolled back (tauchonki,
    17 Dec 2026). The handshake runs under that interpreter with the
    controller unit's environment, so a CA or proxy setting only in the
    updater's shell does not count. Only a TLS handshake is made, no HTTP
    request, so the broker's per-host rate limit is untouched.
    """
    import subprocess

    root = str(Path(__file__).resolve().parent.parent)
    code = ("import sys; sys.path.insert(0, sys.argv[1]); from tauceti_fleet import broker; "
            "broker.handshake(sys.argv[2])")
    try:
        result = subprocess.run([python, "-c", code, root, config["ci_broker_url"]], env=environment,
                                capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return
    if result.returncode == 3:
        raise FleetError(result.stdout.strip()[:400] or f"CI broker TLS failed under {python}")


def invitation(token_file=None, *, target="local"):
    value = Path(token_file).expanduser().read_text().strip() if token_file else getpass.getpass(
        f"One-time enrollment code for {target}: "
    ).strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{43,128}", value):
        raise FleetError("Invalid one-time enrollment code")
    return value


def enroll(url=DEFAULT_URL, *, token_file=None, code=None):
    """Redeem on the machine being enrolled; called over the host stdin RPC."""
    with locked(config_dir() / "enrollment.lock"):
        return _enroll(url, token_file=token_file, code=code)


def _enroll(url, *, token_file, code):
    from . import host

    url = validate_url(url)
    config = host_config()
    # Workers may keep running: enrollment changes only CI settings.
    if config["ci_enabled"]:
        raise FleetError("Drain this host's CI before enrolling it for CI")
    from .vm import outstanding

    if outstanding():
        raise FleetError("Wait for this host's CI guest and runner registration to retire before enrolling it")
    path = config_dir() / "enrollment.json"
    saved = read(path)
    if saved and saved["url"] != url:
        raise FleetError("This host has an enrollment for another broker; preserve it before reconfiguring")
    if not saved:
        # Persist before redemption, allowing an exact retry after a lost response.
        saved = dict(url=url, host_token=secrets.token_urlsafe(48))
        atomic(path, saved)
    code = invitation(token_file) if code is None else code
    if not isinstance(code, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43,128}", code):
        raise FleetError("Invalid one-time enrollment code")
    result = request(dict(config, ci_broker_url=url), "/v1/enroll", method="POST", token=code,
                     data=dict(machine_id=config["machine_id"], host_token=saved["host_token"]))
    if result.get("machine_id") != config["machine_id"] or result.get("runner_group_id") != 3:
        raise FleetError("CI broker returned an unexpected host identity or runner group")
    # CI enrollment is independent of the host's worker identity/profile.
    status = host.configure(dict(ci_allowed=True, ci_broker_url=url,
                                 credentials={"ci_broker_token_file": saved["host_token"]}, runner_group_id=3))
    return dict(installed=status, doctor=host.doctor())
