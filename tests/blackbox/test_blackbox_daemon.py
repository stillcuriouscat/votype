"""tests/blackbox_daemon.py: the real `votype daemon` as a subprocess, alone and inside a RealSession."""

import array
import math
import time
import wave
from pathlib import Path

import pytest

from tests import blackbox_daemon, daemon_protocol, settings_db, votype_cmd
from tests.fake_http import asr_reply, polish_reply
from tests.votype_cmd import REPO_ROOT

LONG_PRIMARY = "这是一句足够长需要润色的主识别文本"  # 17 characters: long enough to be polished
PASTE_TARGET = REPO_ROOT / "tests" / "thin" / "paste_target.py"  # a GTK text box mirrored into a file
SYSTEM_PYTHON = "/usr/bin/python3"  # has PyGObject
KILL_TIMEOUT_S = 5.0  # `votype kill` waits this long after SIGTERM before it reports a daemon that did not stop


def tone_wav(path, seconds=1.0, hz=440, amplitude=8000):
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(16000)
        wav.writeframes(array.array("h", (int(amplitude * math.sin(2 * math.pi * hz * i / 16000))
                                          for i in range(int(seconds * 16000)))).tobytes())
    return path


def test_the_daemon_starts_answers_and_stops(daemons, tmp_path):
    root = tmp_path / "root"
    daemon = daemons(root)

    assert daemon.status() == "idle"
    assert daemon.pid == daemon.process.pid
    assert daemon.stop() == 0
    daemon.assert_no_crash()
    daemon_protocol.wait_socket_free(root)
    assert "daemon ready" in daemon.stderr()  # its log went to the file, not to a pipe
    assert daemon.errors_log() == ""


def test_a_votype_cmd_that_forks_votype_is_refused(monkeypatch, tmp_path):
    """Tests take Popen.pid as votype's PID; a VOTYPE_CMD that runs votype as its child breaks that."""
    root = tmp_path / "root"
    monkeypatch.setattr(votype_cmd, "VOTYPE", ("/bin/sh", "-c", '"$0" "$@"; exit $?', *votype_cmd.VOTYPE))

    with pytest.raises(AssertionError, match="must exec votype"):
        blackbox_daemon.start_daemon(root, tmp_path / "out")
    daemon_protocol.wait_socket_free(root)


def test_a_daemon_under_strace_is_found_as_strace_s_child(daemons, tmp_path):
    root = tmp_path / "root"
    fault = votype_cmd.Fault("openat", "ENOSPC", tmp_path / "strace.txt", path=tmp_path / "never-opened")

    daemon = daemons(root, fault=fault)

    assert daemon.pid != daemon.process.pid and blackbox_daemon.children(daemon.process.pid) == [daemon.pid]
    assert daemon.status() == "idle"
    assert daemon.stop() == 0
    assert fault.injected() == 0


def test_a_daemon_that_exits_at_start_fails_with_its_stderr(daemons, tmp_path):
    root = tmp_path / "root"
    daemons(root)

    with pytest.raises(AssertionError, match="exited \\(1\\) before it was ready:\n.*already running"):
        blackbox_daemon.start_daemon(root, tmp_path / "second")


@pytest.fixture
def dictation_root(tmp_path):
    """Factory: settings for a primary ASR service and a Polishing endpoint (both fakes) under a new root."""

    def make(primary, polishing):
        key_file = tmp_path / "client_api_key"
        key_file.write_text("test-key\n")
        root = tmp_path / "root"
        settings_db.write_rows(root, primary_asr=primary.base_url, polishing_endpoint=polishing.base_url,
                               polish="on", polishing_model="test-model", api_key_file=str(key_file))
        return root

    return make


def bring_to(daemon, session, status, wav) -> None:
    """Start a Recording (the real pw-record, the daemon's child); past "recording", play the tone into the
    microphone and stop it, so the services get their requests."""
    assert daemon.votype("start").returncode == 0
    [recorder] = daemon.recorder_pids()
    assert open(f"/proc/{recorder}/comm").read().strip() == "pw-record"
    if status != "recording":
        session.play(wav)
        assert daemon.votype("stop").returncode == 0
    daemon.wait_status(status, timeout_s=5)


@pytest.fixture
def held_daemon(real_desktop, daemons, fake_service, held_service, dictation_root, tmp_path):
    """Factory: held_daemon(status) -> (daemon in that status, the held service or None)."""

    def make(status):
        primary = held_service(asr_reply(LONG_PRIMARY)) if status == "processing" else fake_service(
            asr_reply(LONG_PRIMARY))
        polishing = held_service(polish_reply("打好的字。")) if status == "polishing" else fake_service(
            polish_reply("打好的字。"))
        daemon = daemons(dictation_root(primary, polishing), env=real_desktop.env)
        bring_to(daemon, real_desktop, status, tone_wav(tmp_path / "tone.wav"))
        held = {"processing": primary, "polishing": polishing}.get(status)
        if held is not None:
            held.wait_for_requests(1)
        return daemon, held

    return make


@pytest.mark.parametrize("status", ["recording", "processing", "polishing"])
def test_a_held_service_keeps_the_daemon_in_its_status(held_daemon, status):
    daemon, held = held_daemon(status)
    time.sleep(1)

    assert daemon.status() == status
    if held is not None:
        held.release()
        daemon.wait_status("idle", timeout_s=15)


@pytest.mark.parametrize("status", ["recording", "processing", "polishing"])
def test_the_daemon_can_be_stopped_in_a_status(held_daemon, status):
    daemon, _held = held_daemon(status)

    assert daemon.stop() == 0
    daemon.assert_no_crash()
    blackbox_daemon.wait_until(lambda: not blackbox_daemon.children(daemon.pid) or None, 5, "recorder gone")
    daemon_protocol.wait_socket_free(daemon.root)


@pytest.mark.parametrize("status", ["recording", "processing", "polishing"])
def test_votype_kill_stops_the_daemon_at_once_and_drops_the_recording(real_desktop, held_daemon, tmp_path,
                                                                      status):
    """Regression (bd voice_input-8xp, 2026-10-07): SIGTERM while an ASR request was in flight did not end
    the daemon until the request finished (up to the ASR timeout, 30 s), so `votype kill` gave up after
    its 5 s and failed. The daemon exits at once in every status; the Recording in progress is dropped:
    nothing is typed, no Training data row is written, and no recorder is left."""
    typed = tmp_path / "typed.txt"
    real_desktop.open_focused([SYSTEM_PYTHON, str(PASTE_TARGET), "votype-paste-target", str(typed)],
                              "votype-paste-target")
    daemon, held = held_daemon(status)
    recorders = daemon.recorder_pids()

    started = time.monotonic()
    result = daemon.votype("kill", timeout=KILL_TIMEOUT_S + 5)
    exit_code = daemon.process.wait(timeout=KILL_TIMEOUT_S)

    assert (result.returncode, result.stdout.strip()) == (0, "Daemon stopped"), result.stderr
    assert time.monotonic() - started < KILL_TIMEOUT_S
    assert exit_code == 0
    daemon.assert_no_crash()
    assert not [pid for pid in recorders if Path(f"/proc/{pid}").exists()]
    if held is not None:
        held.release()  # the request in flight is answered, but nobody is left to type its text
    assert not typed.exists() or typed.read_text(encoding="utf-8") == ""
    assert not (daemon.root / "transcriptions.csv").exists()


def test_a_dictation_is_typed_into_a_focused_window(real_desktop, daemons, held_service, fake_service,
                                                     dictation_root, tmp_path):
    typed = tmp_path / "typed.txt"
    real_desktop.open_focused([SYSTEM_PYTHON, str(PASTE_TARGET), "votype-paste-target", str(typed)],
                              "votype-paste-target")
    primary = held_service(asr_reply(LONG_PRIMARY))
    daemon = daemons(dictation_root(primary, fake_service(polish_reply("打好的字。"))), env=real_desktop.env)
    bring_to(daemon, real_desktop, "processing", tone_wav(tmp_path / "tone.wav"))

    primary.release()

    daemon.wait_status("idle", timeout_s=15)
    blackbox_daemon.wait_until(lambda: typed.exists() and typed.read_text(encoding="utf-8") == "打好的字。", 5,
                               "text typed")
    assert daemon.errors_log() == "" and real_desktop.notifications() == []


def test_the_daemon_with_its_tray_runs_in_a_real_session(real_desktop, daemons, tmp_path):
    root = tmp_path / "root"
    daemon = daemons(root, env=real_desktop.env, tray=True)

    assert daemon.status() == "idle"
    assert "--no-tray" not in open(f"/proc/{daemon.pid}/cmdline").read().split("\0")
    assert daemon.stop() == 0
    daemon.assert_no_crash()
