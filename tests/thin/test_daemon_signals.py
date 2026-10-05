"""A stop signal that reaches the daemon while it still starts up stops it cleanly.

Regression (2026-10-06, pre-release check of e495a41, host load average 12): `votype kill` finds the
daemon through its socket, which accepts connections as soon as it is bound, and sends SIGTERM. The
daemon caught SIGTERM only from its main loop on, so a signal during the rest of its startup ended it
with Python's default action (exit -15, no shutdown): test_kill_stops_the_daemon failed in the sandbox.
"""

import os
import signal
import socket
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

from votype import daemon

REPO_ROOT = Path(__file__).resolve().parents[2]
STARTUP_TIMEOUT_S = 20


def socket_accepts(root: Path) -> bool:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        try:
            client.connect(daemon.socket_name(root))
        except OSError:
            return False
    return True


def test_sigterm_during_startup_stops_the_daemon_cleanly(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    # Startup reads the Settings right after binding the socket: a locked settings.db holds it there.
    lock = sqlite3.connect(root / "settings.db", isolation_level=None)
    lock.execute("BEGIN EXCLUSIVE")
    process = subprocess.Popen([sys.executable, "-m", "votype", "--root", str(root), "daemon", "--no-tray"],
                               cwd=REPO_ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        deadline = time.monotonic() + STARTUP_TIMEOUT_S
        while not socket_accepts(root):
            assert process.poll() is None and time.monotonic() < deadline, process.stdout.read()
            time.sleep(0.05)
        os.kill(process.pid, signal.SIGTERM)  # what `votype kill` sends
        time.sleep(0.5)
        lock.rollback()

        exit_code = process.wait(timeout=STARTUP_TIMEOUT_S)
        log = process.stdout.read()
    finally:
        lock.close()
        process.kill()

    assert exit_code == 0, log
    assert not socket_accepts(root)
