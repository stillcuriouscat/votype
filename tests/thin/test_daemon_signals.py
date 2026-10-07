"""A stop signal that reaches the daemon while it still starts up stops it cleanly.

Regression (2026-10-06, pre-release check of e495a41, host load average 12): `votype kill` finds the
daemon through its socket, which accepts connections as soon as it is bound, and sends SIGTERM. The
daemon caught SIGTERM only from its main loop on, so a signal during the rest of its startup ended it
with Python's default action (exit -15, no shutdown): test_kill_stops_the_daemon failed in the sandbox.

Black-box: the votype under test runs as a process (tests/votype_cmd.py); the socket name is the
protocol's (tests/daemon_protocol.py).
"""

import os
import signal
import socket
import sqlite3
import subprocess
import time

import pytest

from tests import daemon_protocol, votype_cmd

STARTUP_TIMEOUT_S = 20
NO_REPLY_S = 0.3


def socket_accepts(root) -> bool:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        try:
            client.connect(daemon_protocol.socket_name(root))
        except OSError:
            return False
    return True


def test_sigterm_during_startup_stops_the_daemon_cleanly(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    log_path = tmp_path / "daemon.log"
    # Startup reads the Settings right after binding the socket: a locked settings.db holds it there.
    lock = sqlite3.connect(root / "settings.db", isolation_level=None)
    lock.execute("BEGIN EXCLUSIVE")
    with open(log_path, "wb") as log:
        process = votype_cmd.popen("--root", root, "daemon", "--no-tray", stdout=log, stderr=subprocess.STDOUT)
    try:
        deadline = time.monotonic() + STARTUP_TIMEOUT_S
        while not socket_accepts(root):
            assert process.poll() is None and time.monotonic() < deadline, log_path.read_text(errors="replace")
            time.sleep(0.05)
        # It is still starting up: it does not answer yet (else the SIGTERM below would come after startup).
        with pytest.raises(TimeoutError):
            daemon_protocol.send(root, "status", timeout=NO_REPLY_S)
        os.kill(process.pid, signal.SIGTERM)  # what `votype kill` sends
        time.sleep(0.5)
        lock.rollback()

        exit_code = process.wait(timeout=STARTUP_TIMEOUT_S)
    finally:
        lock.close()
        process.kill()
        process.wait(timeout=10)

    log_text = log_path.read_text(encoding="utf-8", errors="replace")
    assert exit_code == 0, log_text
    votype_cmd.assert_no_crash(exit_code, log_text, "votype daemon")
    assert not socket_accepts(root)
