"""The hotkey with no daemon running, black-box (user decision 2026-10-05, 4b: a failed start is reported).

`votype toggle` starts `votype daemon` and waits until it answers. A daemon that dies before it answers is
reported: an urgent "Service failed to start" notification and errors.log, both naming its exit code and
<root>/daemon.log; toggle exits 1.
"""

import os
import re
import signal
from pathlib import Path

from tests import votype_cmd
from tests.real_session import RealSession

LISTEN_DELAY_US = 1_000_000  # several of toggle's 0.2 s polls connect while the daemon is stuck in listen()
FAILED_START = re.compile(r"Service failed to start\n`.* daemon` exited with code (-?\d+); see (.+)")


def kill_left_over(root: Path) -> None:
    """SIGKILL any process still running on the root (a daemon that did start, detached from the test)."""
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit() and int(entry.name) != os.getpid():
            try:
                cmdline = (entry / "cmdline").read_bytes().decode("utf-8", "replace")
            except OSError:
                continue
            if str(root) in cmdline:
                try:
                    os.kill(int(entry.name), signal.SIGKILL)
                except ProcessLookupError:
                    pass


def test_a_daemon_that_dies_while_toggle_waits_for_its_answer_is_reported(real_desktop: RealSession, tmp_path):
    """The tray daemon binds its socket, then aborts because there is no display. toggle's `status` polls that
    connected in between get ECONNRESET (or EOF), not a refused connection; strace delays the daemon's
    listen() by 1 s so that some poll always connects in that window (it once printed
    "votype: [Errno 104] Connection reset by peer" and reported nothing)."""
    root = tmp_path / "root"
    env = {key: value for key, value in real_desktop.env.items() if key != "DISPLAY"}  # the tray cannot start
    fault = votype_cmd.Fault("listen", None, tmp_path / "strace.txt", delay_exit_us=LISTEN_DELAY_US)

    try:
        result = votype_cmd.run("--root", root, "toggle", env=env, fault=fault, timeout=50)
    finally:
        kill_left_over(root)

    daemon_log = (root / "daemon.log").read_text(encoding="utf-8", errors="replace")
    assert fault.injected() == 1, fault.trace_file.read_text()
    assert "daemon ready" not in daemon_log, daemon_log  # it never answered
    assert result.returncode == 1, (result.stdout, result.stderr)
    assert "Connection reset" not in result.stderr and "closed the connection" not in result.stderr, result.stderr
    assert "votype: the daemon failed to start: `" in result.stderr, result.stderr

    starting, failed = [n for n in real_desktop.notifications() if n.app_name == "Votype"]
    assert starting.body == "Starting service, please wait...\nRecording unavailable until startup completes"
    assert failed.urgency == "critical", failed
    found = FAILED_START.fullmatch(failed.body)
    assert found, failed.body
    code, log_path = found.groups()
    assert int(code) != 0 and log_path == str(root / "daemon.log")
    assert failed.body in (root / "errors.log").read_text(encoding="utf-8")
