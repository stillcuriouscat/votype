"""Unit tests for daemon building blocks: socket naming, naming and systemd, retention, recorder."""

import json
import os
import socket
import sys
import threading
import time
from pathlib import Path

import pytest

from tests.thin.fake_recorder import STOPPED_EXIT_CODE
from votype import daemon, desktop, recordings, settings
from votype.config import DEFAULT_CONFIG_ROOT, ConfigRoot
from votype.daemon import Status
from votype.recorder import RecorderError, SubprocessRecorder

REPO_ROOT = Path(__file__).resolve().parents[2]
FAKE_BIN = Path(__file__).resolve().parent / "fake_bin"


# --- socket name ------------------------------------------------------------------

def test_socket_name_is_abstract_and_hashed(tmp_path):
    name = daemon.socket_name(tmp_path)

    assert name.startswith("\0votype-")
    suffix = name.removeprefix("\0votype-")
    assert len(suffix) == 16
    int(suffix, 16)


def test_socket_name_follows_realpath(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)

    assert daemon.socket_name(link) == daemon.socket_name(real)
    assert daemon.socket_name(real) != daemon.socket_name(tmp_path / "other")


def test_production_and_test_roots_never_share_a_socket(tmp_path):
    assert daemon.socket_name(DEFAULT_CONFIG_ROOT.expanduser()) != daemon.socket_name(tmp_path)


def test_bind_twice_raises_already_running(tmp_path):
    first = daemon.bind_socket(tmp_path)
    try:
        with pytest.raises(daemon.DaemonAlreadyRunning):
            daemon.bind_socket(tmp_path)
    finally:
        first.close()
    daemon.bind_socket(tmp_path).close()  # released on close


def test_send_command_without_daemon_raises(tmp_path):
    with pytest.raises(daemon.DaemonNotRunning):
        daemon.send_command(tmp_path, "status")


# --- one way to run (user decision 2026-10-06) ---------------------------------------

def test_a_daemon_on_any_root_is_named_plain_votype(source_daemon, path_with, tmp_path, monkeypatch):
    """One name everywhere: a daemon run from the source checkout on a root of its own names itself "Votype"
    in its notifications, exactly as the installed package on its default root always did."""
    log = tmp_path / "notify.jsonl"
    monkeypatch.setenv("VOTYPE_FAKE_NOTIFY_LOG", str(log))
    path_with(FAKE_BIN / "notify")
    root = tmp_path / "any-root"
    source_daemon(root)

    reply = daemon.send_command(root, "toggle")  # not set up: one notification, no Recording

    assert not reply["ok"]
    assert [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] == [
        ["-a", "Votype", "-u", "critical", "-t", str(desktop.NOTIFY_EXPIRE_MS), "Votype", reply["message"]]]


def test_status_reply_says_whether_systemd_runs_the_daemon(source_daemon, tmp_path):
    """The daemon reports whether it runs as the systemd user unit; it has no channel any more."""
    root = tmp_path / "by-hand"
    source_daemon(root)

    reply = daemon.send_command(root, "status")

    assert reply["systemd_managed"] is False  # started by hand, not by systemd
    assert "channel" not in reply


@pytest.mark.parametrize("cgroup, managed", [
    ("0::/user.slice/user-1003.slice/user@1003.service/app.slice/votype.service\n", True),
    ("0::/user.slice/user-1003.slice/user@1003.service/app.slice/kitty-8887-0.scope\n", False),
    ("0::/user.slice/user-1003.slice/user@1003.service/app.slice/votype-old.service\n", False),
    ("12:pids:/user.slice\n1:name=systemd:/user.slice/user-1000.slice/user@1000.service/votype.service\n"
     "0::/user.slice/user-1000.slice/user@1000.service/votype.service\n", True),
    ("0::/\n", False),
], ids=["v2-unit", "v2-terminal-scope", "v2-other-unit", "v1-hybrid-unit", "container-root"])
def test_systemd_runs_the_process_in_the_units_cgroup(tmp_path, monkeypatch, cgroup, managed):
    """The cgroup is where systemd keeps a unit's processes (`systemctl status PID` reads it too); an
    environment variable such as INVOCATION_ID is inherited by anything started from the unit's children."""
    monkeypatch.setattr(daemon, "PROC_DIR", tmp_path)
    (tmp_path / "4242").mkdir()
    (tmp_path / "4242" / "cgroup").write_text(cgroup)

    assert daemon.managed_by_systemd(4242) is managed
    assert daemon.managed_by_systemd(4243) is False  # no such process


# --- recordings -------------------------------------------------------------------

def _recording(root: Path, name: str, size: int, mtime: int) -> Path:
    path = root / name
    path.write_bytes(b"\0" * size)
    os.utime(path, (mtime, mtime))
    return path


def test_new_recording_path_is_timestamped_and_unique(tmp_path):
    first = recordings.new_recording_path(tmp_path)
    first.write_bytes(b"x")
    second = recordings.new_recording_path(tmp_path)

    assert first.parent == tmp_path and first.name.startswith("recording_") and first.suffix == ".wav"
    assert second != first
    assert second.name.startswith("recording_")


def test_retention_keeps_everything_under_cap(tmp_path):
    paths = [_recording(tmp_path, f"recording_{i}.wav", 100, 1000 + i) for i in range(3)]

    recordings.enforce_retention(tmp_path, max_total_bytes=300)

    assert all(p.exists() for p in paths)


def test_retention_deletes_oldest_first_until_under_cap(tmp_path):
    oldest = _recording(tmp_path, "recording_b.wav", 100, 1000)
    middle = _recording(tmp_path, "recording_a.wav", 100, 2000)
    newest = _recording(tmp_path, "recording_c.wav", 100, 3000)
    other = _recording(tmp_path, "transcriptions.csv", 1000, 500)

    recordings.enforce_retention(tmp_path, max_total_bytes=250)

    assert not oldest.exists()
    assert middle.exists() and newest.exists() and other.exists()


def test_default_cap_is_ten_gib():
    assert daemon.MAX_RECORDING_BYTES == 10 * 1024 ** 3


# --- status sequence (the tray icon) -----------------------------------------------

class InstantRecording:
    pid = 1

    def stop(self) -> None:
        pass


class InstantRecorder:
    def start(self, output: Path) -> InstantRecording:
        output.write_bytes(b"\0" * 1000)
        return InstantRecording()


@pytest.mark.parametrize("polish_enabled, expected", [
    (True, [Status.IDLE, Status.RECORDING, Status.PROCESSING, Status.POLISHING, Status.IDLE]),
    (False, [Status.IDLE, Status.RECORDING, Status.PROCESSING, Status.IDLE]),
])
def test_status_sequence_of_one_recording(tmp_path, polish_enabled, expected):
    """Regression (bd 183, 2026-04-04): the tray icon flickered polishing -> processing -> idle and
    switched to processing repeatedly. Each status appears once, in order, and idle comes after typing."""
    seen, seen_when_typing = [], []
    done = threading.Event()

    def on_status(status: Status) -> None:
        seen.append(status)
        if len(seen) > 1 and status == Status.IDLE:
            done.set()

    def transcriber(_recording: Path, on_polishing, type_text) -> None:
        if polish_enabled:
            on_polishing()
        type_text("终。")

    class Typer:
        def type_text(self, text: str) -> None:
            seen_when_typing.append(list(seen))

    components = daemon.Components(recorder=InstantRecorder(), transcriber=transcriber, typer=Typer(),
                                   notifier=None,
                                   load_settings=lambda: settings.Settings(primary_asr="http://127.0.0.1:1/v1"))
    core = daemon.Daemon(ConfigRoot(tmp_path), components)
    core.add_status_listener(on_status)

    assert core.toggle()["ok"] and core.toggle()["ok"]
    assert done.wait(timeout=5)

    assert seen == expected
    assert seen_when_typing == [expected[:-1]]


# --- recorder -----------------------------------------------------------------------

FAKE_RECORDER = [sys.executable, "-m", "tests.thin.fake_recorder"]


@pytest.fixture
def in_repo(monkeypatch):
    monkeypatch.chdir(REPO_ROOT)


def test_recorder_writes_file_and_stops(in_repo, tmp_path):
    output = tmp_path / "out.wav"

    active = SubprocessRecorder(FAKE_RECORDER).start(output)
    active.stop()

    assert output.stat().st_size > 44
    with pytest.raises(ProcessLookupError):
        os.kill(active.pid, 0)


def test_recorder_start_failure_raises_with_reason(in_repo, tmp_path):
    with pytest.raises(RecorderError, match="no microphone"):
        SubprocessRecorder(FAKE_RECORDER + ["--mode", "fail"]).start(tmp_path / "out.wav")


def test_recorder_that_exited_while_recording_raises_on_stop(in_repo, tmp_path):
    active = SubprocessRecorder(FAKE_RECORDER + ["--mode", "dies"]).start(tmp_path / "out.wav")
    active.process.wait(timeout=10)

    with pytest.raises(RecorderError, match="stopped while recording.*code 3.*device disappeared"):
        active.stop()


def test_recorder_stopped_normally_does_not_raise(in_repo, tmp_path):
    active = SubprocessRecorder(FAKE_RECORDER).start(tmp_path / "out.wav")

    active.stop()  # exits with pw-record's code for SIGTERM: a normal stop

    assert active.process.returncode == STOPPED_EXIT_CODE


def test_recorder_failing_as_it_is_stopped_raises(in_repo, tmp_path):
    """Regression (2026-10-05, bd voice_input-yoh): the recorder exited with an error just as it was
    stopped; stop() sent SIGTERM, never looked at the exit code, and the Recording was processed."""
    active = SubprocessRecorder(FAKE_RECORDER + ["--mode", "dies-on-stop"]).start(tmp_path / "out.wav")

    with pytest.raises(RecorderError, match="stopped while recording.*code 3.*device disappeared"):
        active.stop()


def test_recorder_stderr_cannot_block_the_recorder(in_repo, tmp_path):
    """Nobody reads stderr while recording: a chatty recorder must not stall on a full pipe."""
    output = tmp_path / "out.wav"

    active = SubprocessRecorder(FAKE_RECORDER + ["--mode", "noisy-stderr"]).start(output)
    try:
        deadline = time.monotonic() + 10
        while not (output.exists() and output.stat().st_size > 44) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert output.exists() and output.stat().st_size > 44
    finally:
        active.stop()


def test_missing_recorder_binary_raises(tmp_path):
    with pytest.raises(RecorderError, match="not found"):
        SubprocessRecorder(["votype-no-such-recorder"]).start(tmp_path / "out.wav")


def test_recorder_ignoring_sigterm_is_killed(tmp_path):
    stubborn = [sys.executable, "-c",
                "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"]

    active = SubprocessRecorder(stubborn, stop_timeout_s=0.5).start(tmp_path / "out.wav")
    with pytest.raises(RecorderError, match="killed"):  # its WAV was never finished: not a normal stop
        active.stop()

    with pytest.raises(ProcessLookupError):
        os.kill(active.pid, 0)


def test_status_reply_rejects_other_users(tmp_path, monkeypatch):
    """Abstract sockets have no file permissions, so the daemon checks the peer uid itself."""
    listener = daemon.bind_socket(tmp_path)
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        client.connect(daemon.socket_name(tmp_path))
        connection, _ = listener.accept()
        monkeypatch.setattr(os, "getuid", lambda: os.geteuid() + 1)
        assert daemon.peer_is_same_user(connection) is False
        connection.close()
    finally:
        client.close()
        listener.close()
