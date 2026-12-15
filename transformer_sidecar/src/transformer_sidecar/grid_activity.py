"""Best-effort receive rates during remote science-container reads."""

import re
import subprocess
import time
from contextlib import contextmanager
from threading import Event, Thread
from urllib.parse import urlsplit

PORTS = {"root": 1094, "roots": 1094, "http": 80, "https": 443, "davs": 443}
INTERVAL = 10


def counters(port):
    # Science and sidecar containers share the pod's network namespace.
    # No reverse DNS, process information, packet capture or extra privileges.
    output = subprocess.check_output(
        ["ss", "-HntOi", "state", "established", "dport", "=", str(port)],
        text=True,
        timeout=1,
        stderr=subprocess.DEVNULL,
    )
    result = {}
    for line in output.splitlines():
        fields = line.split()
        match = re.search(r"\bbytes_received:(\d+)", line)
        if len(fields) >= 5 and match:
            result[tuple(fields[2:4])] = int(match[1])
    return result


def sample(stop, port, logger, extra):
    try:
        if stop.wait(min(1, INTERVAL)):
            return
        previous = counters(port)
        start = time.monotonic()
        while not stop.wait(INTERVAL):
            current = counters(port)
            now = time.monotonic()
            # Only compare sockets seen at both boundaries. Missing samples
            # cannot establish zero traffic (e.g. a short-lived connection).
            deltas = [
                current[k] - previous[k]
                for k in current.keys() & previous.keys()
                if current[k] >= previous[k]
            ]
            if deltas and not stop.is_set():
                logger.info(
                    "Grid socket sample",
                    extra={
                        **extra,
                        "port": port,
                        "rx_bps": int(sum(deltas) / (now - start)),
                    },
                )
            previous, start = current, now
    except (OSError, subprocess.SubprocessError, ValueError):
        # Older local images and platforms without Linux socket stats.
        return


@contextmanager
def monitor_input(path, logger, extra):
    worker = None
    stop = Event()
    try:
        url = urlsplit(path)
        if url.scheme in PORTS and url.hostname:
            worker = Thread(
                target=sample,
                daemon=True,
                args=(stop, url.port or PORTS[url.scheme], logger, extra),
            )
            worker.start()
    except (RuntimeError, ValueError, OSError):
        worker = None
    try:
        yield
    finally:
        stop.set()
        if worker:
            worker.join(timeout=0.05)
