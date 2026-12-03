"""Cache host serial measurements where the offline compiler sandbox can read them."""

import io
import json
import math
import os
import secrets
import select
import socket
import time
from pathlib import Path

try:
    from . import lean_statistics
except ImportError:  # Standalone copy installed in disposable guests.
    try:
        import tauceti_lean_statistics as lean_statistics
    except Exception:
        lean_statistics = None
except Exception:
    lean_statistics = None

TARGET = Path("/usr/local/share/tauceti/host-pressure.json")
PORT = Path("/dev/virtio-ports/org.tauceti.pressure")
SOCKET = Path("/usr/local/share/tauceti/admission.sock")
# Match the measured two-file headroom used by the compiler gate. Keep this
# standalone so cloud-init does not need to install a Python package.
HEADROOM = 2 * 9_431_461_888
# One batch of starts may hold one measured worst file and otherwise typical files
# (2 GiB, above 99.5% of measured files); see lean_host.window_starts.
WORST_FILE_RSS_BYTES = 9_431_461_888
TYPICAL_FILE_RSS_BYTES = 2 * 1024**3


def batch_limit(meminfo=Path("/proc/meminfo")):
    """Compilers one host permit may release at once, from this guest's own free RAM.

    Released compilers check guest RAM before they allocate, so a batch must fit
    together: one worst file and typical files for the rest. Always at least one;
    that compiler's own check still refuses to start without a worst file free.
    """
    try:
        for line in meminfo.read_text().splitlines():
            if line.startswith("MemAvailable:"):
                available = int(line.split()[1]) * 1024
                return max(1, 1 + (available - WORST_FILE_RSS_BYTES) // TYPICAL_FILE_RSS_BYTES)
    except (OSError, ValueError, IndexError):
        pass
    return 1


def reclaim(value, last_reclaim):
    now = time.monotonic()
    limit = max(60, math.floor(100 - 100 * HEADROOM / value["memory_total"]) - 1)
    used = 100 * (1 - value.get("measured_memory_available", value.get("observed_memory_available", value["memory_available"])) / value["memory_total"])
    if used > limit - 3 and now - last_reclaim >= 30:
        try:
            # Host QEMU RSS includes the guest's file cache. Without reclaim,
            # every compiler can wait on RAM held by caches in other guests.
            Path("/proc/sys/vm/drop_caches").write_text("1\n")
            return now
        except OSError:
            pass
    return last_reclaim


def receive(stream, target=TARGET, last_reclaim=-math.inf):
    while True:
        try:
            line = stream.readline(4097)
        except OSError:
            return last_reclaim
        if not line:
            return last_reclaim
        if len(line) > 4096 or not line.endswith(b"\n"):
            # Drop an incomplete frame after a host reconnect.
            continue
        try:
            value = json.loads(line)
            if value.get("version") != 1:
                continue
            cpu, total, available = (value[k] for k in ("cpu_percent", "memory_total", "memory_available"))
            if (
                any(type(x) not in (int, float) or not math.isfinite(x) for x in (cpu, total, available))
                or not 0 <= cpu <= 100
                or not 0 <= available <= total
                or total <= 0
            ):
                continue
            value["received_monotonic"] = time.monotonic()
            temporary = target.with_suffix(".next")
            temporary.write_text(json.dumps(value, allow_nan=False))
            temporary.chmod(0o644)
            os.replace(temporary, target)
            last_reclaim = reclaim(value, last_reclaim)
        except (ValueError, TypeError, KeyError, AttributeError):
            continue


class Broker:
    def __init__(self):
        self.clients = []
        # A receiver restart cannot reuse a request the host already granted.
        self.request = 1 + secrets.randbits(48)
        self.statistics = None
        self.statistics_supported = False

    def grant(self, value):
        age = time.time() - value.get("at", 0)
        if value.get("permit") != self.request:
            return
        # Consume even an expired token so the next request can recover without
        # disconnecting a healthy serial link after a guest pause.
        self.request += 1
        if not -2 <= age <= 10:
            return
        remaining = value.get("starts", 1)
        if type(remaining) is not int or not 1 <= remaining <= 256:
            return
        # The host paces by its own RAM; a smaller guest bounds the batch by its own.
        remaining = min(remaining, batch_limit())
        while self.clients:
            client = self.clients.pop(0)
            try:
                client.sendall(b"1")
                remaining -= 1
                if remaining <= 0:
                    return
            except OSError:
                pass
            finally:
                client.close()

    def run(self, port, listener):
        last_request = 0
        buffer = b""
        last_reclaim = -math.inf
        while True:
            if self.statistics:
                try:
                    self.statistics.poll()
                except (OSError, KeyError, ValueError):
                    try:
                        self.statistics.close()
                    except (OSError, KeyError, ValueError):
                        pass
                    self.statistics = None
            poller = select.poll()
            for fd in [port, listener, *self.clients]:
                poller.register(fd, select.POLLIN | select.POLLHUP | select.POLLERR)
            ready = {fd for fd, _ in poller.poll(50)}
            if listener.fileno() in ready:
                client, _ = listener.accept()
                client.settimeout(0.01)
                if len(self.clients) < 256:
                    self.clients.append(client)
                else:
                    client.close()
            for client in list(self.clients):
                if client.fileno() in ready:
                    # Clients send no data. Readability means a disconnected
                    # compiler, or malformed input; either is safe to discard.
                    client.close()
                    self.clients.remove(client)
            if port in ready:
                chunk = os.read(port, 4096)
                if not chunk:
                    return
                buffer = (buffer + chunk)[-8192:]
                while b"\n" in buffer:
                    line, buffer = buffer.split(b"\n", 1)
                    last_reclaim = receive(io.BytesIO(line + b"\n"), last_reclaim=last_reclaim)
                    try:
                        frame = json.loads(line)
                        self.statistics_supported = frame.get("statistics") == 1
                        self.grant(frame)
                    except (ValueError, TypeError, AttributeError):
                        pass
            if time.monotonic() - last_request >= 0.05:
                os.write(
                    port, (str(self.request if self.clients else 0) + ":" + str(len(self.clients)) + "\n").encode()
                )
                last_request = time.monotonic()
            if (
                self.statistics
                and self.statistics_supported
                and time.monotonic() - getattr(self, "last_statistics", 0) >= 1
            ):
                try:
                    frame = json.dumps(self.statistics.snapshot(), allow_nan=False, separators=(",", ":"))
                    os.write(port, ("S" + frame + "\n").encode())
                except Exception:
                    pass
                self.last_statistics = time.monotonic()


def main():
    SOCKET.unlink(missing_ok=True)
    broker = Broker()
    try:
        broker.statistics = lean_statistics.Collector("/usr/local/share/tauceti/lean-statistics.sock")
        broker.statistics.listen()
    except Exception:
        broker.statistics = None
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(str(SOCKET))
        SOCKET.chmod(0o666)
        listener.listen(256)
        while True:
            try:
                with PORT.open("r+b", buffering=0) as port:
                    broker.run(port.fileno(), listener)
            except OSError:
                pass
            time.sleep(1)


if __name__ == "__main__":
    main()
