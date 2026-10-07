"""`votype start`, `stop` and `kill`, as the old version had them.

Old voice_input.py:1673-1691 (`git show 0325bf6^`): `start` starts a Recording, `stop` stops it and
types the text, `kill` stops the daemon. `start` while recording and `stop` without a Recording were
refused with a notification (:407-410, :468-471). `kill` asked the daemon to stop and, when it did not
answer, sent SIGTERM to its PID (:1512-1531); a daemon that is not running is not an error.
When systemd runs the daemon (the installed package's votype.service), `kill` stops the unit first
(otherwise systemd could start it again); a daemon started by hand is stopped by SIGTERM only.

Black-box: the real `votype --root R daemon --no-tray` runs as a process (tests/blackbox_daemon.py) in a
RealSession (tests/real_session.py): the real pw-record (or arecord) records the virtual microphone, the real
xdotool/xclip type into a GTK window (tests/thin/paste_target.py, mirrored into a file), and notifications
are read back from the session bus. Only the HTTP services are fakes. The CLI runs as a process too.

`kill` with systemd (the unit's daemon, a daemon started by hand next to the installed unit, the unit
waiting to restart a crashed daemon) runs against a real systemd user manager: tests/systemd/test_user_unit.py.
"""

import array
import math
import os
import re
import signal
import time
import wave
from pathlib import Path

import pytest

from tests import daemon_protocol, settings_db, votype_cmd
from tests.blackbox_daemon import RECORDER_NAMES, comm, daemons, wait_until  # noqa: F401 - daemons: fixture
from tests.exec_trace import ExecTrace
from tests.fake_http import asr_reply, polish_reply
from tests.real_session import tone_power, tone_wav
from tests.session_daemon import is_alive, live_recorders, path_of_tools

REPO_ROOT = votype_cmd.REPO_ROOT
PASTE_TARGET = Path(__file__).resolve().parent / "paste_target.py"
SYSTEM_PYTHON = "/usr/bin/python3"  # has PyGObject
WINDOW_TITLE = "votype-paste-target"
LONG_PRIMARY = "这是一句足够长需要润色的主识别文本"  # 17 characters: polished (a shorter text skips Polish)
POLISHED = "打好的字。"
KILL_TIMEOUT_S = 5.0  # `votype kill` waits this long after SIGTERM
SETTLE_S = 0.5  # after idle: a late (second) typing or notification would arrive within this


# --- the session -----------------------------------------------------------------------

@pytest.fixture
def dictation_root(fake_service, tmp_path):
    """Factory: dictation_root(root=tmp_path/root, polishing=None) -> root whose settings.db has a fake primary
    ASR service (LONG_PRIMARY), a fake secondary ASR service and a Polishing endpoint (default: a fake that
    answers POLISHED at once)."""
    def make(root: Path | None = None, polishing=None) -> Path:
        root = root or tmp_path / "root"
        key_file = tmp_path / "client_api_key"
        key_file.write_text("test-key\n")
        polishing = polishing or fake_service(polish_reply(POLISHED))
        settings_db.write_rows(root, settings_db.all_on_rows(
            fake_service(asr_reply(LONG_PRIMARY)).base_url, fake_service(asr_reply("secondary")).base_url,
            polishing.base_url, key_file))
        return root

    return make


@pytest.fixture
def paste_target(real_desktop, tmp_path):
    """Factory: paste_target() opens the GTK text box and focuses it; returns the file its text is mirrored to."""
    def open_window() -> Path:
        mirror = tmp_path / "typed.txt"
        real_desktop.open_focused([SYSTEM_PYTHON, str(PASTE_TARGET), WINDOW_TITLE, str(mirror)], WINDOW_TITLE)
        return mirror

    return open_window


def window_text(mirror: Path) -> str:
    """What the window holds ("" before anything was typed: the mirror file is written on the first change)."""
    return mirror.read_text(encoding="utf-8") if mirror.exists() else ""


def cli_run(under_test, *args: str, **run_args) -> tuple[int, str]:
    """`votype --root R ARGS...` in the daemon's environment: (exit code, stdout + stderr)."""
    result = under_test.votype(*args, **run_args)
    return result.returncode, result.stdout + result.stderr


def assert_typed_once(mirror: Path, text: str = POLISHED) -> None:
    """The window holds exactly `text`, and still does SETTLE_S later (a second typing would add to it)."""
    wait_until(lambda: window_text(mirror) == text, 5, f"window holds {text!r} (it holds {window_text(mirror)!r})")
    time.sleep(SETTLE_S)
    assert window_text(mirror) == text


def idle_then_settle(under_test) -> None:
    under_test.wait_status("idle", timeout_s=30)
    time.sleep(SETTLE_S)


# --- start / stop ------------------------------------------------------------------------

def test_start_then_stop_types_the_text(real_desktop, daemons, dictation_root, paste_target, tmp_path):
    under_test = daemons(dictation_root(), env=real_desktop.env)
    mirror = paste_target()

    started = cli_run(under_test, "start")
    status_while_recording = under_test.status()
    real_desktop.play(tone_wav(tmp_path / "tone.wav"), into=under_test.recording())
    stopped = cli_run(under_test, "stop")
    idle_then_settle(under_test)

    assert started[0] == 0 and "recording" in started[1].lower(), started
    assert status_while_recording == "recording"
    assert stopped[0] == 0, stopped
    assert_typed_once(mirror)
    assert real_desktop.notifications_before_barrier() == []  # also: every Notify call on the bus was parsed


def test_start_while_recording_is_refused_and_keeps_the_recording(real_desktop, daemons, dictation_root,
                                                                  paste_target, tmp_path):
    under_test = daemons(dictation_root(), env=real_desktop.env)
    mirror = paste_target()
    assert cli_run(under_test, "start")[0] == 0
    real_desktop.play(tone_wav(tmp_path / "tone.wav"), into=under_test.recording())
    recorders_before = under_test.recorder_pids()

    exit_code, output = cli_run(under_test, "start")

    recorders_after = under_test.recorder_pids()
    assert exit_code == 1
    assert "already recording" in output.lower(), output
    assert len(recorders_before) == 1 and recorders_after == recorders_before  # the same recorder goes on
    assert cli_run(under_test, "stop")[0] == 0
    idle_then_settle(under_test)
    assert_typed_once(mirror)
    notified = real_desktop.notifications_before_barrier()  # also: every Notify call on the bus was parsed
    assert len(notified) == 1 and "already recording" in notified[0].body.lower(), notified


def test_stop_without_a_recording_is_refused(real_desktop, daemons, dictation_root, paste_target):
    under_test = daemons(dictation_root(), env=real_desktop.env)
    mirror = paste_target()

    exit_code, output = cli_run(under_test, "stop")

    assert exit_code == 1
    assert "no recording in progress" in output.lower(), output
    assert under_test.status() == "idle"
    wait_until(lambda: real_desktop.notifications(), 5, "the refusal's notification")
    time.sleep(SETTLE_S)
    notified = real_desktop.notifications_before_barrier()  # also: every Notify call on the bus was parsed
    assert len(notified) == 1 and "no recording in progress" in notified[0].body.lower(), notified
    assert window_text(mirror) == ""


def test_start_while_processing_is_refused(real_desktop, daemons, dictation_root, paste_target, held_service,
                                           tmp_path):
    polishing = held_service(polish_reply(POLISHED))  # answers when the test releases it
    under_test = daemons(dictation_root(polishing=polishing), env=real_desktop.env)
    mirror = paste_target()
    try:
        assert cli_run(under_test, "start")[0] == 0
        real_desktop.play(tone_wav(tmp_path / "tone.wav"), into=under_test.recording())
        assert cli_run(under_test, "stop")[0] == 0
        wait_until(lambda: under_test.status() in ("processing", "polishing"), 15, "processing or polishing")

        exit_code, output = cli_run(under_test, "start")
    finally:
        polishing.release()

    assert exit_code == 1
    assert "still processing" in output.lower(), output
    under_test.wait_status("idle", timeout_s=30)
    assert_typed_once(mirror)


@pytest.mark.parametrize("command", ["start", "stop"])
def test_start_and_stop_without_daemon_are_clear(tmp_path, command):
    result = votype_cmd.run("--root", tmp_path / "nobody-home", command)

    assert result.returncode == 1
    assert "not running" in result.stdout + result.stderr


# --- kill ----------------------------------------------------------------------------------

def test_kill_stops_the_daemon(real_desktop, daemons, dictation_root, tmp_path):
    root = dictation_root()
    under_test = daemons(root, env=real_desktop.env)

    exit_code, output = cli_run(under_test, "kill")

    assert exit_code == 0
    assert "Daemon stopped" in output
    assert under_test.process.wait(timeout=10) == 0
    status = under_test.votype("status")
    assert "Daemon: not running" in status.stdout, status.stdout  # the socket name is free ...
    assert daemons(root, env=real_desktop.env, out_dir=tmp_path / "second").status() == "idle"  # ... for a new one


def test_kill_leaves_no_warning_in_the_daemon_log(real_desktop, daemons, dictation_root):
    """`kill` reads the daemon's PID and hangs up without a request: that is no failed reply."""
    under_test = daemons(dictation_root(), env=real_desktop.env)

    received = daemon_protocol.raw_exchange(under_test.root, b"", half_close=True)  # what kill's PID lookup does
    assert cli_run(under_test, "kill")[0] == 0

    under_test.process.wait(timeout=10)
    log = under_test.stdout() + under_test.stderr()
    assert received == b""  # the daemon did not even try to reply
    assert "daemon ready" in log, log  # the log is the daemon's, not empty
    assert "could not reply" not in log


def test_kill_mid_recording_leaves_no_recorder(real_desktop, daemons, dictation_root):
    under_test = daemons(dictation_root(), env=real_desktop.env)
    assert cli_run(under_test, "toggle")[0] == 0
    assert under_test.status() == "recording"
    recorders = under_test.recorder_pids()
    assert len(recorders) == 1, recorders
    assert live_recorders(under_test.root) == recorders  # the check below finds a live recorder

    assert cli_run(under_test, "kill")[0] == 0

    under_test.process.wait(timeout=10)
    wait_until(lambda: not is_alive(recorders[0]), 10, "the recorder exited")
    assert live_recorders(under_test.root) == []


def test_kill_without_daemon_is_not_an_error(tmp_path):
    result = votype_cmd.run("--root", tmp_path / "nobody-home", "kill")

    assert result.returncode == 0
    assert "Daemon is not running" in result.stdout + result.stderr


def test_kill_stops_a_hung_daemon(tmp_path):
    """Old stop_daemon: a daemon that does not answer is stopped by SIGTERM to its PID."""
    root = tmp_path / "hung"
    with daemon_protocol.hold_socket(root) as hung:
        started = time.monotonic()
        result = votype_cmd.run("--root", root, "kill")
        took = time.monotonic() - started

        assert result.returncode == 0, result.stdout + result.stderr
        assert "Daemon stopped" in result.stdout + result.stderr
        assert hung.process.wait(timeout=10) == -signal.SIGTERM
        assert took < 5.0


def test_kill_reports_a_daemon_that_does_not_stop(tmp_path):
    root = tmp_path / "stubborn"
    with daemon_protocol.hold_socket(root, ignore_sigterm=True) as hung:
        result = votype_cmd.run("--root", root, "kill", timeout=KILL_TIMEOUT_S + 25)
        output = result.stdout + result.stderr

        assert result.returncode == 1
        assert f"did not stop within {KILL_TIMEOUT_S:g} s" in output, output
        assert re.search(rf"\b{hung.pid}\b", output), output
        assert hung.process.poll() is None


# --- the recorder ------------------------------------------------------------------------

def voiced_seconds(samples: list[int], rate: int, window_s: float = 0.01, rms_threshold: float = 1000) -> float:
    """How long the recording holds sound: the 10 ms windows whose RMS is above the threshold."""
    size = int(rate * window_s)
    voiced = 0
    for start in range(0, len(samples) - size + 1, size):
        window = samples[start:start + size]
        if math.sqrt(sum(s * s for s in window) / size) > rms_threshold:
            voiced += 1
    return voiced * window_s


def read_wav(path: Path) -> tuple[list[int], int]:
    with wave.open(str(path), "rb") as wav:
        assert (wav.getnchannels(), wav.getsampwidth()) == (1, 2), path
        frames = wav.readframes(wav.getnframes())
        rate = wav.getframerate()
    return list(array.array("h", frames)), rate


def test_daemon_on_a_machine_without_pipewire_records_with_arecord(real_desktop, daemons, dictation_root,
                                                                   paste_target, tmp_path):
    """The real recorder choice inside a real daemon: only arecord on PATH (old fallback). arecord records the
    virtual microphone through PipeWire's ALSA plugin."""
    path = path_of_tools(tmp_path / "bin", "arecord", "notify-send", "xdotool", "xclip", "xprop")
    env = {**real_desktop.env, "PATH": str(path)}
    trace = ExecTrace(tmp_path / "exec.log", detach=True)
    under_test = daemons(dictation_root(), env=env, fault=trace)
    assert trace.assert_traced_process_execs_once() == under_test.pid
    mirror = paste_target()

    assert cli_run(under_test, "toggle")[0] == 0
    recorders = under_test.recorder_pids()
    recorder_names = [comm(pid) for pid in recorders]
    real_desktop.play(tone_wav(tmp_path / "tone.wav"), into=under_test.recording())
    assert cli_run(under_test, "toggle")[0] == 0
    idle_then_settle(under_test)

    assert recorder_names == ["arecord"], recorder_names
    assert_typed_once(mirror)
    assert real_desktop.notifications_before_barrier() == []  # also: every Notify call on the bus was parsed
    ran = [call.program for call in trace.started() if call.result == "detached" and call.program in RECORDER_NAMES]
    assert ran == ["arecord"], trace.calls()
    [recording] = sorted(under_test.root.glob("recording_*.wav"))
    samples, rate = read_wav(recording)
    assert abs(voiced_seconds(samples, rate) - 1.0) <= 0.1, voiced_seconds(samples, rate)
    assert tone_power(samples, 440, rate) > 100 * tone_power(samples, 1000, rate)


def test_daemon_pid_is_read_from_the_kernel(real_desktop, daemons, dictation_root):
    """`kill` finds the daemon through the kernel (the socket's peer), also one that cannot answer: a stopped
    (SIGSTOP) daemon is sent SIGTERM, which it handles once it runs again."""
    under_test = daemons(dictation_root(), env=real_desktop.env)
    os.kill(under_test.pid, signal.SIGSTOP)
    try:
        exit_code, output = cli_run(under_test, "kill", timeout=KILL_TIMEOUT_S + 25)
    finally:
        os.kill(under_test.pid, signal.SIGCONT)

    assert exit_code == 1
    assert f"did not stop within {KILL_TIMEOUT_S:g} s" in output, output
    assert re.search(rf"\b{under_test.pid}\b", output), output
    other_pids = {str(os.getpid())} | {str(p.pid) for p in real_desktop.processes}
    assert not set(re.findall(r"\b\d+\b", output)) & other_pids, output
    assert under_test.process.wait(timeout=10) == 0
