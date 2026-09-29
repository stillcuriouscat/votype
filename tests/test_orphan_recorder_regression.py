"""
Regression tests for voice_input-2z7 — orphan recorder leaking the microphone.

Real incident (2026-08-15, reconstructed from /tmp/voice-input-notify.log):

    14:02:51  stop_recording()  -> status=processing, LLM polish starts (8.22s)
    14:02:53  daemon            -> status=polishing
    14:03:00  toggle_recording() during polishing: the busy guard only checked
              status=='processing', so it fell through and spawned pw-record
              PID 1078370 (recording_20260815_140300.wav)
    14:03:01  the in-flight _post_process tail wrote status='idle'
              unconditionally, clobbering the recording state written 1s earlier
    14:03:02  toggle_recording(): is_recording() is False (status=='idle'), so a
              second recorder PID 1078396 was spawned and overwrote recording_pid
              -> PID 1078370 became unreferenced
    14:11:03  stop_recording() SIGTERMed 1078396 only; 1078370 kept recording for
              38 minutes (73 MB) with the mic LED on until killed manually

Three defects, one test class each:
  1. busy guard missed the 'polishing' status        -> TestPolishingBlocksToggle
  2. unconditional idle write clobbered newer state  -> TestIdleWriteDoesNotClobber
  3. no reaping of a live-but-unreferenced recorder  -> TestOrphanRecorderReaper

TestIncidentReplay replays the whole sequence and asserts no recorder is left
behind.
"""

import os
import signal
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
import state_db
import voice_input

# Captured before any test patches voice_input.subprocess.Popen — that patch hits
# the shared subprocess module, so helpers must not go through the patched name.
_REAL_POPEN = subprocess.Popen


# ============ Fixtures ============

@pytest.fixture
def state_db_env(tmp_path, monkeypatch):
    """Isolated state DB — never touches the production ~/.config/voice-input."""
    config_dir = tmp_path / "config" / "voice-input"
    config_dir.mkdir(parents=True)

    db_path = config_dir / "state.db"
    monkeypatch.setattr("voice_input.CONFIG_DIR", config_dir)
    monkeypatch.setattr("voice_input.STATE_DB_PATH", db_path)
    monkeypatch.setattr("voice_input.PID_FILE", config_dir / "recording.pid")
    monkeypatch.setattr("voice_input.AUDIO_FILE", config_dir / "recording.wav")
    monkeypatch.setattr("voice_input.DAEMON_PID_FILE", config_dir / "daemon.pid")
    monkeypatch.setattr("voice_input.SOCKET_PATH", config_dir / "daemon.sock")
    monkeypatch.setattr("state_db.DEFAULT_DB_PATH", db_path)
    state_db.init_db(db_path)

    return {"config_dir": config_dir, "db_path": db_path}


@pytest.fixture
def mock_notify(monkeypatch):
    """Silence desktop notifications, keep the calls inspectable."""
    fake = MagicMock()
    monkeypatch.setattr("voice_input.notify", fake)
    return fake


@pytest.fixture
def spawn_process(tmp_path):
    """Spawn real, killable processes and guarantee cleanup.

    ``spawn_process("pw-record")`` starts a long sleeper whose /proc cmdline
    contains "pw-record" (a shell script by that name, not exec'd away), which is
    what the reaper's recorder check looks for. ``spawn_process(None)`` starts a
    plain ``sleep`` that must never be mistaken for a recorder.
    """
    started: list[subprocess.Popen] = []

    def _spawn(recorder_name):
        if recorder_name is None:
            cmd = ["sleep", "300"]
        else:
            script = tmp_path / "bin" / recorder_name
            script.parent.mkdir(parents=True, exist_ok=True)
            # No exec: the script itself stays as argv[1] of /bin/sh
            script.write_text("#!/bin/sh\nsleep 300\n")
            script.chmod(0o755)
            cmd = [str(script)]
        proc = _REAL_POPEN(
            cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        started.append(proc)
        return proc

    yield _spawn

    for proc in started:
        try:
            proc.kill()
            proc.wait(timeout=5)
        except (ProcessLookupError, OSError, subprocess.TimeoutExpired):
            pass


def _alive(proc: subprocess.Popen) -> bool:
    """Popen.poll() rather than os.kill(pid, 0): a SIGTERMed child lingers as a
    zombie until reaped, and signalling a zombie still succeeds."""
    return proc.poll() is None


def _wait_until_exited(proc: subprocess.Popen, timeout: float = 5.0) -> bool:
    """SIGTERM delivery is asynchronous — poll instead of sleeping a fixed time."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _alive(proc):
            return True
        time.sleep(0.05)
    return not _alive(proc)


# ============ 1. Busy guard must cover 'polishing' ============

class TestPolishingBlocksToggle:
    """14:03:00 — the hotkey pressed during LLM polish must not start a recording."""

    def test_toggle_during_polishing_does_not_start_recording(self, state_db_env, mock_notify):
        state_db.update_state(state_db_env["db_path"], status="polishing")

        with patch("voice_input.is_daemon_ready", return_value=True):
            with patch("voice_input.start_recording") as mock_start:
                with patch("voice_input.stop_recording") as mock_stop:
                    voice_input.toggle_recording()

        mock_start.assert_not_called()
        mock_stop.assert_not_called()

    def test_toggle_during_polishing_notifies_user(self, state_db_env, mock_notify):
        state_db.update_state(state_db_env["db_path"], status="polishing")

        with patch("voice_input.is_daemon_ready", return_value=True):
            with patch("voice_input.start_recording"):
                voice_input.toggle_recording()

        mock_notify.assert_called()

    def test_toggle_during_polishing_leaves_status_untouched(self, state_db_env, mock_notify):
        """A rejected toggle must not knock the pipeline out of 'polishing'."""
        state_db.update_state(state_db_env["db_path"], status="polishing")

        with patch("voice_input.is_daemon_ready", return_value=True):
            with patch("voice_input.start_recording"):
                voice_input.toggle_recording()

        assert state_db.get_state(state_db_env["db_path"])["status"] == "polishing"

    def test_processing_status_still_blocks_toggle(self, state_db_env, mock_notify):
        """Pre-existing behaviour must be preserved."""
        state_db.update_state(state_db_env["db_path"], status="processing")

        with patch("voice_input.is_daemon_ready", return_value=True):
            with patch("voice_input.start_recording") as mock_start:
                voice_input.toggle_recording()

        mock_start.assert_not_called()

    def test_stale_polishing_over_120s_proceeds(self, state_db_env, mock_notify):
        """A wedged polish must not lock the hotkey out forever."""
        old = (datetime.now(timezone.utc) - timedelta(seconds=200)).isoformat()
        state_db.update_state(state_db_env["db_path"], status="polishing", updated_at=old)

        with patch("voice_input.is_daemon_ready", return_value=True):
            with patch("voice_input.is_recording", return_value=False):
                with patch("voice_input.start_recording") as mock_start:
                    voice_input.toggle_recording()

        mock_start.assert_called_once()

    def test_idle_status_still_starts_recording(self, state_db_env, mock_notify):
        """The guard must not over-block: idle is not busy."""
        with patch("voice_input.is_daemon_ready", return_value=True):
            with patch("voice_input.is_recording", return_value=False):
                with patch("voice_input.start_recording") as mock_start:
                    voice_input.toggle_recording()

        mock_start.assert_called_once()

    def test_recording_status_still_stops_recording(self, state_db_env, mock_notify):
        """The guard must not over-block: recording is not busy."""
        with patch("voice_input.is_daemon_ready", return_value=True):
            with patch("voice_input.is_recording", return_value=True):
                with patch("voice_input.stop_recording") as mock_stop:
                    voice_input.toggle_recording()

        mock_stop.assert_called_once()


# ============ 2. The idle write must not clobber a newer session ============

class TestIdleWriteDoesNotClobber:
    """14:03:01 — the polish tail wrote idle over a just-started recording."""

    def test_update_state_if_status_applies_when_expected(self, state_db_env):
        db_path = state_db_env["db_path"]
        state_db.update_state(db_path, status="polishing")

        applied = state_db.update_state_if_status(db_path, ("processing", "polishing"), status="idle")

        assert applied is True
        assert state_db.get_state(db_path)["status"] == "idle"

    def test_update_state_if_status_skips_when_unexpected(self, state_db_env):
        db_path = state_db_env["db_path"]
        state_db.update_state(db_path, status="recording", recording_pid=4242)

        applied = state_db.update_state_if_status(db_path, ("processing", "polishing"), status="idle")

        assert applied is False
        state = state_db.get_state(db_path)
        assert state["status"] == "recording"
        assert state["recording_pid"] == 4242

    def test_stop_recording_does_not_clobber_recording_started_mid_flight(
        self, state_db_env, mock_notify
    ):
        """Replays the exact clobber: a new recording begins while the tail runs."""
        db_path = state_db_env["db_path"]
        audio_file = state_db_env["config_dir"] / "recording_test.wav"
        audio_file.write_bytes(b"RIFF")

        state_db.update_state(
            db_path, status="recording", recording_pid=os.getpid(),
            recording_path=str(audio_file),
        )

        def _start_competing_recording(*args, **kwargs):
            # Stands in for the 14:03:00 toggle that slipped through
            state_db.update_state(
                db_path, status="recording", recording_pid=99001,
                recording_path="/tmp/newer.wav",
            )
            return {"text": "hello"}

        with patch("voice_input.is_recording", return_value=True):
            with patch("voice_input.os.kill"):  # don't SIGTERM the test runner
                with patch("voice_input.is_daemon_running", return_value=True):
                    with patch("voice_input.send_to_daemon", side_effect=_start_competing_recording):
                        with patch("voice_input.type_text"):
                            voice_input.stop_recording()

        state = state_db.get_state(db_path)
        assert state["status"] == "recording", "idle write clobbered the newer recording session"
        assert state["recording_pid"] == 99001


# ============ 3. A live, unreferenced recorder must be reaped ============

class TestOrphanRecorderReaper:
    """14:03:02 — start_recording() overwrote recording_pid, orphaning a live recorder."""

    def test_live_stale_recorder_is_terminated_before_new_start(
        self, state_db_env, mock_notify, spawn_process
    ):
        orphan = spawn_process("pw-record")
        state_db.update_state(
            state_db_env["db_path"], status="idle",  # clobbered to idle, pid left behind
            recording_pid=orphan.pid, recording_path="/tmp/orphan.wav",
        )

        mock_proc = MagicMock()
        mock_proc.pid = 42000
        with patch("voice_input.is_recording", return_value=False):
            with patch("voice_input.subprocess.Popen", return_value=mock_proc):
                voice_input.start_recording()

        assert _wait_until_exited(orphan), "orphan recorder survived start_recording()"
        assert state_db.get_state(state_db_env["db_path"])["recording_pid"] == 42000

    def test_dead_stale_pid_is_ignored(self, state_db_env, mock_notify):
        """A stale PID of an already-exited process must not raise or block."""
        dead = _REAL_POPEN(["true"])
        dead.wait()
        state_db.update_state(
            state_db_env["db_path"], status="idle",
            recording_pid=dead.pid, recording_path="/tmp/dead.wav",
        )

        mock_proc = MagicMock()
        mock_proc.pid = 42001
        with patch("voice_input.is_recording", return_value=False):
            with patch("voice_input.subprocess.Popen", return_value=mock_proc):
                voice_input.start_recording()

        assert state_db.get_state(state_db_env["db_path"])["recording_pid"] == 42001

    def test_non_recorder_pid_is_never_killed(self, state_db_env, mock_notify, spawn_process):
        """PID recycling safety: an unrelated process must survive the reaper."""
        bystander = spawn_process(None)  # plain `sleep`, not a recorder
        state_db.update_state(
            state_db_env["db_path"], status="idle",
            recording_pid=bystander.pid, recording_path="/tmp/stale.wav",
        )

        mock_proc = MagicMock()
        mock_proc.pid = 42002
        with patch("voice_input.is_recording", return_value=False):
            with patch("voice_input.subprocess.Popen", return_value=mock_proc):
                voice_input.start_recording()

        time.sleep(0.3)
        assert _alive(bystander), "reaper killed an unrelated process"

    def test_no_stale_pid_is_a_noop(self, state_db_env, mock_notify):
        mock_proc = MagicMock()
        mock_proc.pid = 42003
        with patch("voice_input.is_recording", return_value=False):
            with patch("voice_input.subprocess.Popen", return_value=mock_proc):
                voice_input.start_recording()

        state = state_db.get_state(state_db_env["db_path"])
        assert state["status"] == "recording"
        assert state["recording_pid"] == 42003


# ============ 4. Full incident replay ============

class TestIncidentReplay:
    """End-to-end replay of 2026-08-15 14:02:51 → 14:03:02 with real processes."""

    def test_double_toggle_during_polish_leaves_no_orphan(
        self, state_db_env, mock_notify, spawn_process
    ):
        db_path = state_db_env["db_path"]
        spawned: list[subprocess.Popen] = []

        def _spawn_recorder(*args, **kwargs):
            proc = spawn_process("pw-record")
            spawned.append(proc)
            return proc

        # 14:02:51-14:02:53 — previous utterance is being polished
        state_db.update_state(db_path, status="polishing")

        with patch("voice_input.is_daemon_ready", return_value=True):
            with patch("voice_input.subprocess.Popen", side_effect=_spawn_recorder):
                # 14:03:00 — hotkey during polish: must be rejected
                voice_input.toggle_recording()
                assert not spawned, "a recorder was spawned during polishing"

                # 14:03:01 — polish tail finishes and releases the pipeline
                state_db.update_state(db_path, status="idle")

                # 14:03:02 — hotkey again: this one legitimately records
                voice_input.toggle_recording()

        assert len(spawned) == 1, "expected exactly one recorder for one accepted toggle"
        state = state_db.get_state(db_path)
        assert state["status"] == "recording"
        assert state["recording_pid"] == spawned[0].pid

        live = [p.pid for p in spawned if _alive(p)]
        assert live == [spawned[0].pid], f"orphaned recorders still running: {live}"
