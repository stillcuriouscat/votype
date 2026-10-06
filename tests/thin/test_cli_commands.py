"""`votype start`, `stop` and `kill`, as the old version had them.

Old voice_input.py:1673-1691 (`git show 0325bf6^`): `start` starts a Recording, `stop` stops it and
types the text, `kill` stops the daemon. `start` while recording and `stop` without a Recording were
refused with a notification (:407-410, :468-471). `kill` asked the daemon to stop and, when it did not
answer, sent SIGTERM to its PID (:1512-1531); a daemon that is not running is not an error.
When systemd runs the daemon (the installed package's votype.service), `kill` stops the unit first
(otherwise systemd could start it again); a daemon started by hand is stopped by SIGTERM only.

A real daemon process per test (tests/thin/daemon_harness.py), driven through `votype.cli.main`.
"""

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests.thin.test_daemon import (  # noqa: F401 - start_daemon is a fixture
    is_alive, live_recorders, start_daemon, wait_for,
)
from votype import cli, config, daemon

FAKE_BIN = Path(__file__).resolve().parent / "fake_bin"


def votype(capsys, root: Path, command: str) -> tuple[int, str]:
    exit_code = cli.main(["--root", str(root), command])
    captured = capsys.readouterr()
    return exit_code, captured.out + captured.err


def assert_socket_free(root: Path) -> None:
    daemon.bind_socket(root).close()  # raises DaemonAlreadyRunning while a daemon holds the name


# --- start / stop ------------------------------------------------------------------

def test_start_then_stop_types_the_text(start_daemon, capsys):
    under_test = start_daemon()

    started = votype(capsys, under_test.root, "start")
    status_while_recording = under_test.status()
    stopped = votype(capsys, under_test.root, "stop")
    under_test.wait_idle()

    assert started[0] == 0 and "recording" in started[1].lower()
    assert status_while_recording == "recording"
    assert stopped[0] == 0
    assert under_test.typed == ["打好的字。"]
    assert under_test.notified == []


def test_start_while_recording_is_refused_and_keeps_the_recording(start_daemon, capsys):
    under_test = start_daemon()
    assert votype(capsys, under_test.root, "start")[0] == 0
    recorder_pid = under_test.send("status")["recorder_pid"]

    exit_code, output = votype(capsys, under_test.root, "start")

    assert exit_code == 1
    assert "already recording" in output.lower()
    assert under_test.send("status")["recorder_pid"] == recorder_pid
    assert len(under_test.notified) == 1 and "already recording" in under_test.notified[0]["message"].lower()
    assert votype(capsys, under_test.root, "stop")[0] == 0
    under_test.wait_idle()
    assert under_test.typed == ["打好的字。"]


def test_stop_without_a_recording_is_refused(start_daemon, capsys):
    under_test = start_daemon()

    exit_code, output = votype(capsys, under_test.root, "stop")

    assert exit_code == 1
    assert "no recording in progress" in output.lower()
    assert under_test.status() == "idle"
    assert len(under_test.notified) == 1 and "no recording in progress" in under_test.notified[0]["message"].lower()
    assert under_test.typed == []


def test_start_while_processing_is_refused(start_daemon, capsys):
    under_test = start_daemon(polish_delay_s=1.5)
    assert votype(capsys, under_test.root, "start")[0] == 0
    assert votype(capsys, under_test.root, "stop")[0] == 0

    exit_code, output = votype(capsys, under_test.root, "start")

    assert exit_code == 1
    assert "still processing" in output.lower()
    under_test.wait_idle()
    assert under_test.typed == ["打好的字。"]


@pytest.mark.parametrize("command", ["start", "stop"])
def test_start_and_stop_without_daemon_are_clear(tmp_path, capsys, command):
    exit_code, output = votype(capsys, tmp_path / "nobody-home", command)

    assert exit_code == 1
    assert "not running" in output


# --- kill ----------------------------------------------------------------------------

def test_kill_stops_the_daemon(start_daemon, capsys):
    under_test = start_daemon()

    exit_code, output = votype(capsys, under_test.root, "kill")

    assert exit_code == 0
    assert "Daemon stopped" in output
    assert under_test.process.wait(timeout=10) == 0
    assert_socket_free(under_test.root)


def test_kill_leaves_no_warning_in_the_daemon_log(start_daemon, capsys):
    """`kill` reads the daemon's PID and hangs up without a request: that is no failed reply."""
    under_test = start_daemon()

    assert votype(capsys, under_test.root, "kill")[0] == 0

    under_test.process.wait(timeout=10)
    assert "could not reply" not in under_test.process.stderr.read()


def test_kill_mid_recording_leaves_no_recorder(start_daemon, capsys):
    under_test = start_daemon()
    assert under_test.send("toggle")["status"] == "recording"
    recorder_pid = under_test.send("status")["recorder_pid"]

    assert votype(capsys, under_test.root, "kill")[0] == 0

    under_test.process.wait(timeout=10)
    wait_for(lambda: not is_alive(recorder_pid))
    assert live_recorders(under_test.root) == []


def test_kill_without_daemon_is_not_an_error(tmp_path, capsys):
    exit_code, output = votype(capsys, tmp_path / "nobody-home", "kill")

    assert exit_code == 0
    assert "Daemon is not running" in output


def hung_daemon(root: Path, ignore_sigterm: bool = False) -> subprocess.Popen:
    """A process holding the daemon's socket that never accepts a connection (a hung daemon)."""
    code = ("import signal, socket, sys, time\n"
            f"{'signal.signal(signal.SIGTERM, signal.SIG_IGN)' if ignore_sigterm else ''}\n"
            "s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)\n"
            f"s.bind({daemon.socket_name(root)!r}); s.listen()\n"
            "print('ready', flush=True)\n"
            "time.sleep(60)\n")
    process = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    assert process.stdout.readline().strip() == "ready"
    return process


def test_kill_stops_a_hung_daemon(tmp_path, capsys):
    """Old stop_daemon: a daemon that does not answer is stopped by SIGTERM to its PID."""
    root = tmp_path / "hung"
    process = hung_daemon(root)
    try:
        started = time.monotonic()
        exit_code, output = votype(capsys, root, "kill")

        assert exit_code == 0, output
        assert "Daemon stopped" in output
        assert process.wait(timeout=10) == -15  # SIGTERM
        assert time.monotonic() - started < daemon.CLIENT_TIMEOUT_S
    finally:
        process.kill()
        process.wait()


def test_kill_reports_a_daemon_that_does_not_stop(tmp_path, capsys):
    root = tmp_path / "stubborn"
    process = hung_daemon(root, ignore_sigterm=True)
    try:
        exit_code, output = votype(capsys, root, "kill")

        assert exit_code == 1
        assert f"did not stop within {daemon.KILL_TIMEOUT_S:g} s" in output
        assert str(process.pid) in output
        assert process.poll() is None
    finally:
        process.kill()
        process.wait()


def systemctl_calls(log: Path) -> list:
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def test_kill_of_a_daemon_systemd_runs_stops_the_unit_first(start_daemon, capsys, systemctl_log, systemd_runs):
    under_test = start_daemon()  # the fake `systemctl stop` leaves it running
    systemd_runs(under_test.process.pid)

    exit_code, output = votype(capsys, under_test.root, "kill")

    assert exit_code == 0, output
    assert systemctl_calls(systemctl_log) == [["--user", "stop", "votype"]]
    assert under_test.process.wait(timeout=10) == 0  # then SIGTERM, as the unit did not stop it
    assert_socket_free(under_test.root)


@pytest.mark.parametrize("on_default_root", [False, True], ids=["other-root", "default-root-unit-installed"])
def test_kill_of_a_daemon_started_by_hand_never_touches_systemd(start_daemon, capsys, monkeypatch, tmp_path,
                                                                systemctl_log, on_default_root):
    """Not the unit's process, so `kill` must not stop the unit, even on the default root with the unit
    installed (the unit's daemon cannot run there at the same time: one daemon per root)."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    under_test = start_daemon(root=config.DEFAULT_CONFIG_ROOT.expanduser() if on_default_root else None)

    assert votype(capsys, under_test.root, "kill")[0] == 0

    assert systemctl_calls(systemctl_log) == []
    assert under_test.process.wait(timeout=10) == 0


def test_kill_with_no_daemon_stops_the_unit_systemd_would_start(capsys, monkeypatch, tmp_path, systemctl_log):
    """On the default root with the unit installed, a daemon that just crashed is restarted by systemd
    (Restart=on-failure, RestartSec=3 s): `kill` stops the unit then too, as the installed package always did."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("VOTYPE_ROOT", raising=False)

    exit_code = cli.main(["kill"])

    assert exit_code == 0
    assert capsys.readouterr().out == "Daemon is not running\n"
    assert systemctl_calls(systemctl_log) == [["--user", "cat", "votype.service"], ["--user", "stop", "votype"]]
    assert votype(capsys, tmp_path / "other-root", "kill") == (0, "Daemon is not running\n")
    assert len(systemctl_calls(systemctl_log)) == 2  # another root: systemd never starts its daemon


def test_daemon_on_a_machine_without_pipewire_records_with_arecord(start_daemon, monkeypatch, path_with, tmp_path):
    """The real recorder choice inside a real daemon: only arecord on PATH (old fallback)."""
    log = tmp_path / "recorders.jsonl"
    monkeypatch.setenv("VOTYPE_FAKE_RECORDER_LOG", str(log))
    path_with(FAKE_BIN / "alsa")
    under_test = start_daemon(installed_recorder=True)

    assert under_test.send("toggle")["status"] == "recording"
    assert under_test.send("toggle")["ok"]
    under_test.wait_idle()

    assert under_test.typed == ["打好的字。"]
    assert [json.loads(line)["name"] for line in log.read_text().splitlines()] == ["arecord"]
    assert under_test.notified == []


def test_daemon_pid_is_read_from_the_kernel(start_daemon):
    under_test = start_daemon()

    assert daemon.daemon_pid(under_test.root) == under_test.process.pid
