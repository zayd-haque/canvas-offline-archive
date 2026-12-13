# sleep_helper.py
# Sleep-safe helper: detects system sleep/wake events and network drops,
# providing auto-pause and resume capabilities across all Canvas scripts.

import time
import socket
from urllib.parse import urlparse

MAX_NETWORK_WAIT = 30 * 60


def _endpoint(target: str):
    """Host and port of the site being captured (a URL or a bare host name)."""
    text = str(target or "").strip()
    parsed = urlparse(text if "://" in text else f"https://{text}")
    try:
        port = parsed.port
    except ValueError:
        port = None
    return parsed.hostname, port or (80 if parsed.scheme == "http" else 443)


def check_internet_connection(target: str, timeout: float = 3.0) -> bool:
    """Checks that the site actually being captured is reachable.

    Probing the captured host (never a fixed third-party host) keeps the check
    meaningful for every institution and sends no traffic anywhere else.
    """
    host, port = _endpoint(target)
    if not host:
        return True
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def wait_for_network_resume(target: str, poll_interval: int = 5, max_wait: float = MAX_NETWORK_WAIT):
    """Pauses while the captured site is unreachable; gives up after max_wait seconds."""
    if check_internet_connection(target):
        return
    host, _ = _endpoint(target)
    print(f"\n⏸️ Cannot reach {host}; the network may be down or the computer asleep. Pausing...", flush=True)
    deadline = time.monotonic() + max_wait
    next_notice = time.monotonic() + 60
    while not check_internet_connection(target):
        if time.monotonic() >= deadline:
            raise ConnectionError(f"{host} stayed unreachable for {int(max_wait // 60)} minutes; stopping the capture.")
        time.sleep(poll_interval)
        if time.monotonic() >= next_notice:
            print(f"   ⏳ Still waiting for {host} to become reachable...", flush=True)
            next_notice = time.monotonic() + 60
    print("\n🌐 Network connection restored! Resuming script execution...\n", flush=True)
