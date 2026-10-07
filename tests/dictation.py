"""Dictation into a RealSession, black-box: the real `votype daemon` with fake HTTP services (no votype import).

    votype = start_votype(real_desktop, tmp_path, daemons, fake_service, trace=ExecTrace(...))
    result = votype.dictate("要打出来的文字")    # start, play a tone into the microphone, stop, wait until idle

Settings: the primary ASR service and the Polishing endpoint on (fakes), the secondary ASR service and the
Phoneme service off. The fake Polishing endpoint returns the dictated text; the fake primary ASR text is
long enough that the text is polished (at least SHORT_TRANSCRIPT_CHARS characters) and passes the length
guard (the Polish output is at most twice as long as the primary text).

Typing targets that receive the text only through the real desktop: a GTK text box (paste_target.py),
xfce4-terminal, and a real Kitty running paste_recorder.py (KittyTarget).
"""

import array
import csv
import json
import math
import os
import re
import signal
import subprocess
import time
import wave
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from tests import settings_db, votype_cmd
from tests.blackbox_daemon import DaemonProcess, wait_until
from tests.exec_trace import Exec, ExecTrace
from tests.fake_http import FakeService
from tests.real_session import Notification, RealSession, wait_for

THIN = Path(__file__).resolve().parent / "thin"
TARGET_SCRIPT = THIN / "paste_target.py"
RECORDER_SCRIPT = THIN / "paste_recorder.py"
RC_GATE_SCRIPT = THIN / "kitty_rc_gate.py"
SYSTEM_PYTHON = "/usr/bin/python3"  # has PyGObject; the test runner's Python does not
SHORT_TRANSCRIPT_CHARS = 15  # a primary text with fewer characters is typed without Polish
LENGTH_GUARD_RATIO = 2  # a Polish output longer than this times the primary text is refused
PRIMARY_CHAR = "这"
TONE_S = 0.5
SAMPLE_RATE = 16000
POLL_S = 0.05
WAV_HEADER_BYTES = 44
IDLE_TIMEOUT_S = 30.0
KITTY_SOCKET = "/tmp/kitty-socket-{pid}"  # where votype (and the user's kitty.conf) put Kitty's socket
CANARY = "votype-test-canary"
RC_PASSWORD = "pw"  # the remote control password of a Kitty started with one
BRACKETED_PASTE = re.compile(re.escape(b"\x1b[200~") + b"(.*?)" + re.escape(b"\x1b[201~"), re.DOTALL)
# The terminal WM_CLASS names votype pastes into with ctrl+shift+v (copied from votype/desktop.py).
TERMINAL_WM_CLASSES = ("kitty", "gnome-terminal", "konsole", "xterm", "alacritty", "tilix", "terminator",
                       "urxvt", "rxvt", "xfce4-terminal", "mate-terminal", "wezterm", "foot")


def primary_for(text: str) -> str:
    """A fake primary ASR text for which `text` is polished and passes the length guard."""
    return PRIMARY_CHAR * max(SHORT_TRANSCRIPT_CHARS, math.ceil(len(text) / LENGTH_GUARD_RATIO))


def write_tone(path: Path, seconds: float = TONE_S) -> Path:
    samples = array.array("h", (int(3000 * math.sin(2 * math.pi * 440 * i / SAMPLE_RATE))
                                for i in range(int(seconds * SAMPLE_RATE))))
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(SAMPLE_RATE)
        wav.writeframes(samples.tobytes())
    return path


@dataclass
class Dictation:
    recording: Path  # the Recording file `votype start` named
    row: dict  # its row in transcriptions.csv
    execs: list[Exec]  # the programs the daemon ran from `votype stop` until idle ([] when not traced)
    t_row: float  # time.monotonic() when the row appeared
    t_arrived: float | None  # when `arrived()` first held (None: never, or not asked)

    @property
    def typing_s(self) -> float:
        return float(self.row["typing_s"])  # strict: an empty value fails


@dataclass
class Votype:
    session: RealSession
    root: Path
    daemon: DaemonProcess
    asr: FakeService
    polish: FakeService
    tone: Path
    trace: ExecTrace | None
    replies: dict = field(default_factory=dict)

    @property
    def env(self) -> dict:
        return self.daemon.env

    def say(self, text: str, primary: str | None = None) -> None:
        """What the next dictation produces: the Polish output `text`, from the primary ASR text `primary`."""
        self.replies["polished"] = text
        self.replies["primary"] = primary_for(text) if primary is None else primary

    def run(self, *args: str, **run_args) -> subprocess.CompletedProcess:
        run_args.setdefault("env", self.session.env)
        return votype_cmd.run("--root", self.root, *args, **run_args)

    def status(self) -> str:
        return self.daemon.send("status")["status"]

    def rows(self) -> list[dict]:
        path = self.root / "transcriptions.csv"
        if not path.exists():
            return []
        with open(path, newline="", encoding="utf-8") as f:
            return list(csv.DictReader(f))

    def start_recording(self) -> Path:
        started = self.run("start")
        assert started.returncode == 0, (started.stdout, started.stderr)
        found = re.fullmatch(r"recording to (.+)\n", started.stdout)
        assert found, started.stdout
        return Path(found[1])

    def stop_recording(self) -> None:
        stopped = self.run("stop")
        assert (stopped.returncode, stopped.stdout) == (0, "recording stopped, processing\n"), (
            stopped.stdout, stopped.stderr)

    def dictate(self, text: str | None = None, *, arrived=None, window_s: float = 2.0,
                idle_timeout_s: float = IDLE_TIMEOUT_S) -> Dictation:
        """One Recording: `votype start`, the tone into the microphone, `votype stop`, until idle.

        `arrived` (optional) is polled with the CSV every POLL_S; the wait goes on until it holds or
        `window_s` after the row appeared.
        """
        if text is not None:
            self.say(text)
        rows_before = len(self.rows())
        recording = self.start_recording()
        # the recorder streams from the microphone (its file grows past the WAV header) before the tone plays
        wait_for(lambda: recording.exists() and recording.stat().st_size > WAV_HEADER_BYTES, timeout_s=10)
        self.session.play(self.tone)
        mark = self.trace.position() if self.trace else 0
        self.stop_recording()
        t_row = t_arrived = None
        deadline = time.monotonic() + idle_timeout_s
        idle = False
        while True:
            now = time.monotonic()
            if t_row is None and len(self.rows()) > rows_before:
                t_row = now
            if arrived is not None and t_arrived is None and arrived():
                t_arrived = now
            idle = idle or self.status() == "idle"
            if idle and t_row is not None and (arrived is None or t_arrived is not None or now > t_row + window_s):
                break
            if now > deadline:
                raise AssertionError(f"not idle with a new row within {idle_timeout_s} s (status {self.status()}, "
                                     f"rows {len(self.rows())} of {rows_before + 1})\n{self.daemon.stderr()[-3000:]}")
            time.sleep(POLL_S)
        row = self.rows()[rows_before]
        assert row["audio_path"] == str(recording), row
        return Dictation(recording, row, self.trace.execs(since=mark) if self.trace else [], t_row, t_arrived)

    def stop(self) -> None:
        """SIGTERM the daemon. Under strace, also end the clipboard owner it left (xclip's child serves the
        selection until another program takes it): strace follows it and exits only when it is gone."""
        if self.daemon.process.poll() is not None:
            return
        try:
            os.kill(self.daemon.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        if self.trace is not None:
            wait_for(lambda: not Path(f"/proc/{self.daemon.pid}").exists(), timeout_s=10)
            set_clipboard(self.session, "")
        self.daemon.process.wait(timeout=10)

    def errors_log(self) -> str | None:
        path = self.root / "errors.log"
        return path.read_text(encoding="utf-8") if path.exists() else None


def configure(root: Path, asr: FakeService, polish: FakeService, key_file: Path) -> None:
    key_file.parent.mkdir(parents=True, exist_ok=True)
    key_file.write_text("test-secret-key\n")
    settings_db.write_rows(root, {settings_db.POLISH: settings_db.ON}, primary_asr=asr.base_url,
                           polishing_endpoint=polish.base_url, polishing_model="test-model",
                           api_key_file=str(key_file))


def start_votype(session: RealSession, tmp_path: Path, daemons, fake_service, *, trace: ExecTrace | None = None,
                 env: dict | None = None, name: str = "votype") -> Votype:
    """The daemon on a new root under tmp_path/name, in `session` (env: its whole environment, default
    session.env), set up with a fake primary ASR service and Polishing endpoint; under strace with `trace`."""
    replies = {"primary": primary_for(""), "polished": ""}
    asr = fake_service(lambda _request: (200, {"text": replies["primary"]}))
    polish = fake_service(lambda _request: (200, {"choices": [
        {"message": {"role": "assistant", "content": replies["polished"]}, "finish_reason": "stop"}]}))
    root = tmp_path / name / "root"
    configure(root, asr, polish, tmp_path / name / "api-key")
    daemon = daemons(root, env=session.env if env is None else env, fault=trace, out_dir=tmp_path / name / "out")
    tone = write_tone(tmp_path / name / "tone.wav")
    return Votype(session, root, daemon, asr, polish, tone, trace, replies)


@pytest.fixture
def votypes(tmp_path, daemons, fake_service):
    """Factory: votypes(session, **start_votype_args) -> a Votype (see start_votype); each is stopped
    afterwards (Votype.stop), before the `daemons` fixture checks its exit."""
    started: list[Votype] = []

    def start(session: RealSession, **start_args) -> Votype:
        start_args.setdefault("name", f"votype-{len(started)}" if started else "votype")
        started.append(start_votype(session, tmp_path, daemons, fake_service, **start_args))
        return started[-1]

    yield start
    for votype in started:
        votype.stop()


def notify_calls(session: RealSession) -> int:
    """How many Notify calls dbus-monitor saw (each one parsed or not)."""
    return session.notify_log.read_text(encoding="utf-8", errors="replace").count("member=Notify\n")


def notifications_after_canary(session: RealSession) -> list[Notification]:
    """Every notification sent so far, read once a canary notification sent now has arrived: what votype
    sent before is on the bus by then. Every Notify call must parse (none hidden from the checks)."""
    subprocess.run(["notify-send", "-a", CANARY, CANARY, CANARY], env=session.env, check=True, timeout=10)
    found = wait_for(lambda: [n for n in session.notifications() if n.app_name == CANARY] and session.notifications())
    assert notify_calls(session) == len(found), session.notify_log.read_text()
    assert found[-1].app_name == CANARY, found
    return found[:-1]


def assert_nothing_reported(votype: Votype) -> None:
    """No notification on the bus and no errors.log."""
    assert notifications_after_canary(votype.session) == []
    assert votype.errors_log() is None, votype.errors_log()


def only_notification(votype: Votype) -> Notification:
    """The one notification votype sent (from app "Votype")."""
    sent = notifications_after_canary(votype.session)
    assert len(sent) == 1, sent
    assert sent[0].app_name == "Votype", sent
    return sent[0]


# --- typing targets --------------------------------------------------------------------------------------


@dataclass
class TextTarget:
    """A window that writes what it received into a file."""

    window: str  # X window id, decimal
    file: Path

    def typed(self) -> str:
        return self.file.read_text(encoding="utf-8") if self.file.exists() else ""


def open_gtk_target(session: RealSession, tmp_path: Path, title: str = "votype-paste-target") -> TextTarget:
    """A focused GTK text box (a non-terminal application: text arrives only by pasting)."""
    target = tmp_path / f"{title}.txt"
    window = session.open_focused([SYSTEM_PYTHON, str(TARGET_SCRIPT), title, str(target)], title)
    return TextTarget(window, target)


def open_terminal_target(session: RealSession, tmp_path: Path, title: str = "votype-terminal-target") -> TextTarget:
    """A focused xfce4-terminal running `cat` into a file, the tty in non-canonical mode so each pasted byte
    reaches the file at once. Its WM_CLASS is a terminal's, not Kitty's."""
    target = tmp_path / f"{title}.txt"
    reader = f"stty -icanon; exec cat > '{target}'"
    window = session.open_focused(["xfce4-terminal", "--disable-server", "--title", title, "-x", "sh", "-c", reader],
                                  title)
    wm_class = session.run("xprop", "-id", window, "WM_CLASS").lower()
    assert "kitty" not in wm_class and any(name in wm_class for name in TERMINAL_WM_CLASSES), wm_class
    wait_for(target.exists)  # cat is reading
    return TextTarget(window, target)


def clipboard(session: RealSession) -> subprocess.CompletedProcess:
    return subprocess.run(["xclip", "-selection", "clipboard", "-o"], env=session.env, capture_output=True,
                          timeout=5)


def set_clipboard(session: RealSession, text: str) -> None:
    subprocess.run(["xclip", "-selection", "clipboard"], input=text.encode(), env=session.env, timeout=5,
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def split_pastes(received: bytes) -> tuple[list[bytes], bytes]:
    """The contents of each bracketed paste, and every byte outside a complete paste."""
    return BRACKETED_PASTE.findall(received), BRACKETED_PASTE.sub(b"", received)


def recorder_command(received: Path, bracketed_paste: bool, public_key_file: Path | None = None) -> list[str]:
    """paste_recorder.py writing to `received`; first saving $KITTY_PUBLIC_KEY when asked."""
    recorder = f"exec {SYSTEM_PYTHON} '{RECORDER_SCRIPT}' '{received}'{' --bracketed-paste' if bracketed_paste else ''}"
    if public_key_file is not None:
        recorder = f"printf %s \"$KITTY_PUBLIC_KEY\" > '{public_key_file}'; {recorder}"
    return ["sh", "-c", recorder]


@dataclass
class KittyWindow:
    id: int | None  # Kitty's window id (None: not read, for a Kitty without remote control)
    received: Path  # what its program got

    def received_bytes(self) -> bytes:
        return self.received.read_bytes() if self.received.exists() else b""

    def pastes(self) -> list[bytes]:
        """The non-empty bracketed pastes received so far (send-text ends each call with an empty one)."""
        return [paste for paste in split_pastes(self.received_bytes())[0] if paste]


@dataclass
class KittyTarget:
    """A real Kitty in a RealSession whose window runs paste_recorder.py."""

    session: RealSession
    process: subprocess.Popen
    os_window: str  # X window id of its first OS window, decimal
    first: KittyWindow
    public_key: str | None  # $KITTY_PUBLIC_KEY of a Kitty with a remote control password
    env: dict

    @property
    def pid(self) -> int:
        return self.process.pid

    @property
    def socket(self) -> str:
        return KITTY_SOCKET.format(pid=self.pid)

    def remote(self, *args: str, input: bytes | None = None, env: dict | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(["kitty", "@", "--to", f"unix:{self.socket}", *args], env=env or self.session.env,
                              input=input, capture_output=True, timeout=20)

    def rc_env(self) -> dict:
        """The environment a remote control client needs for this Kitty (its password, if it has one)."""
        if self.public_key is None:
            return self.session.env
        return {**self.session.env, "KITTY_RC_PASSWORD": RC_PASSWORD, "KITTY_PUBLIC_KEY": self.public_key}

    def active_window(self, os_window: str | int | None = None) -> int:
        """Kitty's id of the active window in the active tab of an OS window (default: the first one), from ls."""
        wanted = int(os_window if os_window is not None else self.os_window)
        for listed in self.ls(env=self.rc_env()):
            if listed["platform_window_id"] == wanted:
                tab = next(tab for tab in listed["tabs"] if tab["is_active"])
                return next(window["id"] for window in tab["windows"] if window["is_active"])
        raise AssertionError(f"no OS window {wanted} in kitty @ ls")

    def ls(self, env: dict | None = None) -> list:
        listed = self.remote("ls", env=env)
        assert listed.returncode == 0, listed.stderr
        return json.loads(listed.stdout)

    def launch(self, received: Path, *launch_args: str, bracketed_paste: bool = True) -> KittyWindow:
        """`kitty @ launch` of a new window running paste_recorder.py; returns it once its program is ready."""
        launched = self.remote("launch", *launch_args, *recorder_command(received, bracketed_paste))
        assert launched.returncode == 0, launched.stderr
        wait_for(Path(f"{received}.ready").exists, timeout_s=30)
        return KittyWindow(int(launched.stdout), received)


def start_kitty(session: RealSession, tmp_path: Path, name: str, *, bracketed_paste: bool = True,
                options: tuple[str, ...] = ("allow_remote_control=yes", f"listen_on=unix:{KITTY_SOCKET.format(pid='{kitty_pid}')}"),
                kitty_env: dict | None = None, save_public_key: bool = False, focus: bool = True) -> KittyTarget:
    """A real Kitty (software OpenGL) whose window runs paste_recorder.py into tmp_path/<name>.bin; by default
    with remote control on its socket /tmp/kitty-socket-<pid>, as the user's own Kitty."""
    received = tmp_path / f"{name}.bin"
    key_file = tmp_path / f"{name}.public-key" if save_public_key else None
    env = {**session.env, "LIBGL_ALWAYS_SOFTWARE": "1", **(kitty_env or {})}
    argv = ["kitty", "--config", "NONE", "--title", name, "-o", "confirm_os_window_close=0",
            *[arg for option in options for arg in ("-o", option)],
            *recorder_command(received, bracketed_paste, key_file)]
    process = session.start(argv, env=env)
    wait_for(Path(f"{received}.ready").exists, timeout_s=30)
    window = wait_for(lambda: session.run("xdotool", "search", "--name", f"^{name}$")).split()[0]
    if focus:
        focus_window(session, window)
    public_key = key_file.read_text() if key_file is not None else None
    return KittyTarget(session, process, window, KittyWindow(None, received), public_key, env)


def rc_gate_kitty(session: RealSession, tmp_path: Path, name: str, cut_on: str, **start_args) -> "KittyTarget":
    """A Kitty whose remote control needs the password RC_PASSWORD and whose socket path disappears on the
    first `cut_on` command (kitty_rc_gate.py); its public key is saved for the clients."""
    options = ("allow_remote_control=password", f"remote_control_password={RC_PASSWORD} {RC_GATE_SCRIPT}",
               f"listen_on=unix:{KITTY_SOCKET.format(pid='{kitty_pid}')}", *start_args.pop("options", ()))
    return start_kitty(session, tmp_path, name, options=options, kitty_env={"RC_GATE_CUT_ON": cut_on},
                       save_public_key=True, **start_args)


def focus_window(session: RealSession, window: str | int) -> None:
    session.run("xdotool", "windowactivate", "--sync", str(window))
    wait_for(lambda: session.run("xdotool", "getactivewindow") == str(window))


def received_in_full(window: KittyWindow, expected: bytes, timeout_s: float = 15.0) -> bytes:
    """What the program got, once the text without paste brackets is as long as `expected` (or the timeout)."""
    def unbracketed_length() -> int:
        pastes, outside = split_pastes(window.received_bytes())
        return sum(map(len, pastes)) + len(outside)

    try:
        wait_for(lambda: unbracketed_length() >= len(expected), timeout_s=timeout_s)
    except AssertionError:
        pass  # compare what did arrive
    time.sleep(0.5)
    return window.received_bytes()


def path_without(session_env: dict, bin_dir: Path, *missing: str) -> dict:
    """session_env with PATH = bin_dir, which links every executable on the session's PATH except `missing`
    (so a launcher script still finds dirname, readlink and the rest)."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    for directory in session_env["PATH"].split(":"):
        if not Path(directory).is_dir():
            continue
        for program in Path(directory).iterdir():
            link = bin_dir / program.name
            if program.name in missing or link.exists() or link.is_symlink():
                continue
            if program.is_file() and program.stat().st_mode & 0o111:
                link.symlink_to(program)
    return {**session_env, "PATH": str(bin_dir)}


def wait_idle(votype: Votype, timeout_s: float = IDLE_TIMEOUT_S) -> None:
    wait_until(lambda: votype.status() == "idle", timeout_s, "daemon idle")
