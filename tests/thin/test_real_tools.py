"""Black-box proof tests: votype run as a subprocess against the real desktop tools (see real_session.py).

The only stand-ins are the HTTP services (ASR, Polish). The recorder is the real pw-record (or arecord)
recording PipeWire's virtual microphone, typing is the real xdotool/xclip into a GTK window,
notifications are the real notify-send to dunst, read back from the session bus.
"""

import array
import math
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import wave
from datetime import datetime
from pathlib import Path

import pytest

from tests.thin.conftest import LONG_PRIMARY, asr_reply, polish_reply, tone, write_wav
from tests.real_session import real_session, session_processes, wait_for

REPO_ROOT = Path(__file__).resolve().parents[2]
TARGET_SCRIPT = Path(__file__).with_name("paste_target.py")
SYSTEM_PYTHON = "/usr/bin/python3"  # has PyGObject; the test runner's Python does not
TARGET_TITLE = "votype-paste-target"
FIXTURE_S = 1.0
FIXTURE_HZ = 440
FIXTURE_AMPLITUDE = 8000
SETTLE_TIMEOUT_S = 15.0


@pytest.fixture
def session(real_desktop):
    return real_desktop


@pytest.fixture
def fixture_wav(tmp_path) -> Path:
    return write_wav(tmp_path / "fixture.wav", tone(FIXTURE_S, FIXTURE_AMPLITUDE))  # 440 Hz


def store_settings(root: Path, **rows: str) -> None:
    """Write settings.db the way any votype build reads it: one row per key."""
    root.mkdir(parents=True, exist_ok=True)
    now = datetime.now().isoformat(timespec="seconds")
    with sqlite3.connect(root / "settings.db") as db:
        db.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL, "
                   "updated_at TEXT NOT NULL)")
        db.executemany("INSERT OR REPLACE INTO settings VALUES (?, ?, ?)", [(k, v, now) for k, v in rows.items()])
    db.close()


class Votype:
    """A votype build on one config root, run as a subprocess inside the session."""

    def __init__(self, session, root: Path, env: dict | None = None) -> None:
        self.session, self.root = session, root
        self.env = env or session.env
        self.daemon: subprocess.Popen | None = None

    def argv(self, *args: str) -> list[str]:
        return [sys.executable, "-m", "votype", "--root", str(self.root), *args]

    def __call__(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(self.argv(*args), cwd=REPO_ROOT, env=self.env, capture_output=True, text=True,
                              timeout=30)

    def start_daemon(self) -> None:
        self.daemon = self.session.start(self.argv("daemon", "--no-tray"), cwd=REPO_ROOT, env=self.env,
                                         stdout=open(self.root.parent / "daemon.log", "w"), stderr=subprocess.STDOUT)
        wait_for(lambda: self.status() == "idle")

    def status(self) -> str | None:
        for line in self("status").stdout.splitlines():
            if line.startswith("Daemon: "):
                return line.removeprefix("Daemon: ")
        return None

    def toggle(self) -> str:
        result = self("toggle")
        assert result.returncode == 0, (result.stdout, result.stderr)
        return result.stdout.strip()

    def wait_idle(self) -> None:
        wait_for(lambda: self.status() == "idle", timeout_s=SETTLE_TIMEOUT_S)

    def recorder_pids(self) -> list[int]:
        """PIDs of the daemon's child processes running a recorder."""
        pids = []
        for entry in Path("/proc").iterdir():
            try:
                stat = (entry / "stat").read_text()
            except OSError:
                continue
            name, rest = stat[stat.index("(") + 1:stat.rindex(")")], stat[stat.rindex(")") + 2:].split()
            if int(rest[1]) == self.daemon.pid and name in ("pw-record", "arecord"):
                pids.append(int(entry.name))
        return pids


@pytest.fixture
def votype(session, fake_service, tmp_path):
    """Factory: votype(env=None) -> Votype with fake ASR + Polish services stored in its settings."""

    def make(polished: str = "打好的字。", env: dict | None = None) -> Votype:
        primary = fake_service(asr_reply(LONG_PRIMARY))
        polishing = fake_service(polish_reply(polished))
        api_key_file = tmp_path / "api_key"
        api_key_file.write_text("test-key\n")
        root = tmp_path / "root"
        store_settings(root, **{
            "primary-asr": primary.base_url, "secondary-asr-state": "off",
            "polishing-endpoint": polishing.base_url, "polish": "on", "polishing-model": "test-model",
            "api-key-file": str(api_key_file), "phoneme-service-state": "off", "single-asr": "primary-asr",
        })
        return Votype(session, root, env)

    return make


def samples_of(wav_path: Path) -> list[int]:
    with wave.open(str(wav_path)) as wav:
        assert (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) == (1, 2, 16000)
        return list(array.array("h", wav.readframes(wav.getnframes())))


def goertzel_power(samples: list[int], hz: float, rate: int = 16000) -> float:
    coefficient = 2 * math.cos(2 * math.pi * hz / rate)
    previous = before = 0.0
    for sample in samples:
        previous, before = sample + coefficient * previous - before, previous
    return previous * previous + before * before - coefficient * previous * before


def sounding_seconds(samples: list[int], threshold: int = 1000, window: int = 160) -> float:
    """Seconds of 10 ms windows whose peak is above `threshold`."""
    windows = [samples[i:i + window] for i in range(0, len(samples), window)]
    return sum(1 for w in windows if max(map(abs, w)) > threshold) * window / 16000


def test_dictation_is_typed_into_a_gtk_window(session, votype, fixture_wav, tmp_path):
    """Hotkey twice: the real pw-record records the microphone, the final text is pasted with the real
    xclip/xdotool and arrives in the focused GTK window."""
    typed_file = tmp_path / "typed.txt"
    session.open_focused([SYSTEM_PYTHON, str(TARGET_SCRIPT), TARGET_TITLE, str(typed_file)], TARGET_TITLE)
    app = votype(polished="你好，真实的桌面。")
    app.start_daemon()

    assert app.toggle().startswith("recording to")
    session.play(fixture_wav)
    app.toggle()
    app.wait_idle()

    assert wait_for(lambda: typed_file.exists() and typed_file.read_text(encoding="utf-8") == "你好，真实的桌面。",
                    timeout_s=5.0)
    assert session.notifications() == []


def test_killed_recorder_is_reported_with_a_desktop_notification(session, votype, fixture_wav):
    """The real pw-record dies (killed from outside) while recording: the next toggle reports it in a
    critical notification that dunst received, with the same text in errors.log."""
    app = votype()
    app.start_daemon()
    app.toggle()
    session.play(fixture_wav)
    [recorder] = app.recorder_pids()

    os.kill(recorder, signal.SIGKILL)
    app.toggle()
    app.wait_idle()

    notifications = wait_for(session.notifications, timeout_s=5.0)
    first = notifications[0]
    assert (first.app_name, first.summary, first.urgency) == ("Votype", "Votype", "critical")
    assert first.body.startswith("Recording interrupted: pw-record stopped while recording (exit code -9)")
    assert first.body in (app.root / "errors.log").read_text(encoding="utf-8")


@pytest.mark.parametrize("recorder", ["pw-record", "arecord"])
def test_the_recording_holds_the_microphone_audio(session, votype, fixture_wav, tmp_path, recorder):
    """The Recording in the config root is what the microphone heard: the fixture tone, as long as it was
    played. arecord records only when pw-record is not installed, through PipeWire's ALSA plugin. The text
    is typed into a focused window: with none, typing fails and is reported."""
    session.open_focused([SYSTEM_PYTHON, str(TARGET_SCRIPT), TARGET_TITLE, str(tmp_path / "typed.txt")],
                         TARGET_TITLE)
    env = dict(session.env)
    if recorder == "arecord":
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        for tool in ("arecord", "notify-send", "xdotool", "xclip", "xprop"):
            (bin_dir / tool).symlink_to(shutil.which(tool))
        env["PATH"] = str(bin_dir)
    app = votype(env=env)
    app.start_daemon()

    app.toggle()
    assert app.recorder_pids() and Path(f"/proc/{app.recorder_pids()[0]}/comm").read_text().strip() == recorder
    session.play(fixture_wav)
    app.toggle()
    app.wait_idle()

    [recording] = sorted(app.root.glob("recording_*.wav"))
    samples = samples_of(recording)
    assert abs(sounding_seconds(samples) - FIXTURE_S) <= 0.1, sounding_seconds(samples)
    assert goertzel_power(samples, FIXTURE_HZ) > 100 * goertzel_power(samples, 1000)
    assert session.notifications() == []


@pytest.mark.alone  # it looks at every process in the sandbox
def test_real_session_leaves_no_process_behind(fake_service, fixture_wav, tmp_path):
    """Like test_private_desktop_leaves_no_process_behind: after a Recording whose recorder was killed (a
    notification) and a typed text, nothing the session or votype started is left running or as a zombie
    (the sandbox has a process limit)."""
    before = set(session_processes())

    with real_session(tmp_path / "session") as session:
        app = Votype(session, tmp_path / "root")
        store_settings(app.root, **{"primary-asr": fake_service(asr_reply("短")).base_url, "polish": "off",
                                    "secondary-asr-state": "off", "phoneme-service-state": "off"})
        session.open_focused([SYSTEM_PYTHON, str(TARGET_SCRIPT), TARGET_TITLE, str(tmp_path / "typed.txt")],
                             TARGET_TITLE)
        app.start_daemon()
        app.toggle()
        session.play(fixture_wav)
        os.kill(app.recorder_pids()[0], signal.SIGKILL)
        app.toggle()
        app.wait_idle()
        assert wait_for(session.notifications, timeout_s=5.0)

    def left_behind() -> dict[int, str]:
        return {pid: state for pid, state in session_processes().items() if pid not in before}

    try:
        wait_for(lambda: not left_behind(), timeout_s=5.0)
    except AssertionError:
        names = {pid: Path(f"/proc/{pid}/comm").read_text().strip() for pid in left_behind()}
        pytest.fail(f"left behind (pid: name state): {[(pid, names[pid], s) for pid, s in left_behind().items()]}")
