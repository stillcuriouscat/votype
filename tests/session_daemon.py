"""The real `votype --root R daemon --no-tray` in a RealSession, driven as the user drives it, for black-box
tests of the hotkey flow and of typing (no votype import).

    def test_x(dictation):
        app = dictation(polished="你好。")   # settings.db, fake services, the GTK paste target, the daemon
        app.toggle_round()                  # toggle, play the fixture into the microphone, toggle, wait idle
        assert app.typed() == ["你好。"]
        app.nothing_reported()              # read after a notification barrier

    def test_y(real_desktop, tmp_path, dictation):
        app = dictation(secondary=False, paste_target=False, trace=ExecTrace(tmp_path / "exec.txt"))
        target = open_gtk_target(real_desktop, tmp_path)
        result = app.dictate("要打出来的文字")  # `votype start`, a tone, `votype stop`, until idle with its row
        assert target.typed() == "要打出来的文字" and result.execs ...

Everything is real except the HTTP services (tests/fake_http.py): the real pw-record records PipeWire's
virtual microphone, the real xclip/xdotool paste into real windows, the real notify-send reaches dunst,
read back from the session bus. The typing targets receive the text only through the real desktop: a GTK
text box (tests/thin/paste_target.py, which can also log every insertion), xfce4-terminal, and a real
Kitty running tests/thin/paste_recorder.py (KittyTarget).

The default settings.db: the primary ASR service answers LONG_PRIMARY, the secondary ASR service is on
and answers "secondary text", Polish is on with the model "test-model" and answers POLISHED, and the API
key file lies outside the root. say() changes what the next dictation produces. The daemon's output goes
to a file outside the root.
"""

import json
import math
import os
import re
import shutil
import signal
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from tests import daemon_protocol, settings_db, votype_cmd
from tests.blackbox_daemon import RECORDER_NAMES, DaemonProcess, daemons, proc_stat  # noqa: F401 - fixture
from tests.exec_trace import ExecCall, ExecTrace
from tests.fake_http import LONG_PRIMARY, FakeService, asr_reply, polish_reply, start_service, stop_service
from tests.real_session import Notification, RealSession, real_desktop, tone_wav, wait_for  # noqa: F401
from tests.transcribe_run import csv_records

SECONDARY_TEXT = "secondary text"
POLISHED = "打好的字。"
MODEL = "test-model"
SYSTEM_PYTHON = "/usr/bin/python3"  # has PyGObject; the test runner's Python does not
THIN = Path(__file__).resolve().parent / "thin"
TARGET_SCRIPT = THIN / "paste_target.py"
TARGET_TITLE = "votype-paste-target"
RECORDER_SCRIPT = THIN / "paste_recorder.py"
RC_GATE_SCRIPT = THIN / "kitty_rc_gate.py"
STATUS_LINE = re.compile(r"votype\.daemon: status: (\w+)$", re.MULTILINE)  # the daemon logs each status change
FIXTURE_S = 1.0
SETTLE_TIMEOUT_S = 20.0
WAV_HEADER_BYTES = 44
SHORT_TRANSCRIPT_CHARS = 15  # a primary text with fewer characters is typed without Polish
LENGTH_GUARD_RATIO = 2  # a Polish output longer than this times the primary text is refused
PRIMARY_CHAR = "这"
TONE_S = 0.5
TONE_AMPLITUDE = 3000
POLL_S = 0.05
IDLE_TIMEOUT_S = 30.0
KITTY_SOCKET = "/tmp/kitty-socket-{pid}"  # where votype (and the user's kitty.conf) put Kitty's socket
RC_PASSWORD = "pw"  # the remote control password of a Kitty started with one
BRACKETED_PASTE = re.compile(re.escape(b"\x1b[200~") + b"(.*?)" + re.escape(b"\x1b[201~"), re.DOTALL)
# The terminal WM_CLASS names votype pastes into with ctrl+shift+v (copied from votype/desktop.py).
# dictation(**TYPING_SETUP, ...) for the typing tests: no secondary ASR service, no default paste target (the
# test opens its own windows), the short tone; say() / dictate(text) set what is typed.
TYPING_SETUP = {"secondary": False, "paste_target": False, "short_tone": True}
TERMINAL_WM_CLASSES = ("kitty", "gnome-terminal", "konsole", "xterm", "alacritty", "tilix", "terminator",
                       "urxvt", "rxvt", "xfce4-terminal", "mate-terminal", "wezterm", "foot")


# --- processes ---------------------------------------------------------------------------------------------

def is_alive(pid: int) -> bool:
    """The process exists and is not a zombie (a zombie has exited; its parent has not reaped it yet)."""
    stat = proc_stat(pid)
    return stat is not None and stat[1] != "Z"


def live_recorders(root: Path) -> list[int]:
    """PIDs of live recorder processes (comm pw-record or arecord) whose command line names the root."""
    found = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        stat = proc_stat(int(entry.name))
        if stat is None or stat[0] not in RECORDER_NAMES or stat[1] == "Z":
            continue
        try:
            cmdline = (entry / "cmdline").read_bytes().decode("utf-8", "replace")
        except OSError:
            continue
        if str(root) in cmdline:
            found.append(int(entry.name))
    return sorted(found)


def wait_gone(pid: int, timeout_s: float = 10.0) -> None:
    """Until the process has exited (a zombie counts: its parent reaps it later)."""
    wait_for(lambda: not is_alive(pid), timeout_s=timeout_s)


def release_strace(daemon: DaemonProcess) -> None:
    """Kill the processes strace still follows besides votype: the clipboard owners (xclip forks one per
    paste; it lives until the clipboard changes hands, reparented away from the daemon but still traced).
    strace exits, with votype's exit code, only when every traced process has."""
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit() or int(entry.name) == daemon.pid:
            continue
        try:
            status = (entry / "status").read_text()
        except OSError:
            continue
        if f"\nTracerPid:\t{daemon.process.pid}\n" in status:
            try:
                os.kill(int(entry.name), signal.SIGKILL)
            except ProcessLookupError:
                pass


def path_without(env: dict, bin_dir: Path, *missing: str) -> dict:
    """env with PATH = bin_dir, which links every executable on env's PATH except `missing` (so a launcher
    script still finds dirname, readlink and the rest)."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    for directory in env["PATH"].split(":"):
        if not Path(directory).is_dir():
            continue
        for program in Path(directory).iterdir():
            link = bin_dir / program.name
            if program.name in missing or link.exists() or link.is_symlink():
                continue
            if program.is_file() and program.stat().st_mode & 0o111:
                link.symlink_to(program)
    return {**env, "PATH": str(bin_dir)}


def path_of_tools(directory: Path, *names: str) -> Path:
    """A PATH directory holding only symbolic links to these real tools."""
    directory.mkdir()
    for name in names:
        found = shutil.which(name)
        assert found, f"{name} is not installed"
        (directory / name).symlink_to(found)
    return directory


def systemctl_calls(log: Path) -> list:
    """The calls the systemctl stand-in (tests/thin/fake_bin/systemd) wrote to its log, in order."""
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def execve_delay(trace_file: Path, xdotool_delay_us: int) -> votype_cmd.Fault:
    """strace delaying every execve of /usr/bin/xdotool by `xdotool_delay_us` (strace starts the daemon)."""
    xdotool = Path("/usr/bin/xdotool")
    assert xdotool.is_file() and not xdotool.is_symlink()  # strace -P matches the path execve gets
    return votype_cmd.Fault("execve", None, trace_file, when="1+", path=xdotool, delay_enter_us=xdotool_delay_us,
                            seccomp_bpf=True)


# --- files -------------------------------------------------------------------------------------------------

def read_jsonl(path: Path) -> list:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def primary_for(text: str) -> str:
    """A fake primary ASR text for which `text` is polished and passes the length guard."""
    return PRIMARY_CHAR * max(SHORT_TRANSCRIPT_CHARS, math.ceil(len(text) / LENGTH_GUARD_RATIO))


# --- the clipboard -----------------------------------------------------------------------------------------

def clipboard(session: RealSession) -> subprocess.CompletedProcess:
    return subprocess.run(["xclip", "-selection", "clipboard", "-o"], env=session.env, capture_output=True,
                          timeout=10)


def clipboard_empty(session: RealSession) -> bool:
    """Nobody holds the CLIPBOARD selection: `xclip -selection clipboard -o` fails."""
    return clipboard(session).returncode != 0


def set_clipboard(session: RealSession, text: str) -> None:
    subprocess.run(["xclip", "-selection", "clipboard"], input=text.encode(), env=session.env, timeout=5,
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


# --- the daemon in the session -----------------------------------------------------------------------------

@dataclass
class Dictation:
    """One Recording made by SessionDaemon.dictate()."""

    recording: Path  # the Recording file `votype start` named
    row: dict  # its row in transcriptions.csv
    execs: list[ExecCall]  # the programs the daemon ran from `votype stop` until idle ([] when not traced)
    t_row: float  # time.monotonic() when the row appeared
    t_arrived: float | None  # when `arrived()` first held (None: never, or not asked)

    @property
    def typing_s(self) -> float:
        return float(self.row["typing_s"])  # strict: an empty value fails


@dataclass
class SessionDaemon:
    """One real daemon on one root, in a RealSession, with its fake services."""

    session: RealSession
    root: Path
    out_dir: Path
    key_file: Path
    primary: FakeService
    secondary: FakeService | None
    polishing: FakeService
    fixture: Path  # what play() plays into the microphone
    typed_log: Path  # the default paste target's insertions
    snapshot_log: Path
    replies: dict  # what the default fake services answer: {"primary": ..., "polished": ...}
    trace: ExecTrace | None = None
    daemon: DaemonProcess | None = None
    env: dict = field(default_factory=dict)

    # --- the daemon -----------------------------------------------------------------------
    def send(self, command: str, timeout: float = daemon_protocol.CLIENT_TIMEOUT_S) -> dict:
        return daemon_protocol.send(self.root, command, timeout)

    def status(self) -> str:
        return self.send("status")["status"]

    def wait_status(self, wanted: str, timeout_s: float = SETTLE_TIMEOUT_S) -> None:
        wait_for(lambda: self.status() == wanted, timeout_s=timeout_s)

    def wait_idle(self, timeout_s: float = SETTLE_TIMEOUT_S) -> None:
        self.wait_status("idle", timeout_s)

    def recorder_pid(self) -> int:
        pid = self.send("status")["recorder_pid"]
        assert isinstance(pid, int), pid
        return pid

    def output(self) -> str:
        """What the daemon wrote to stdout and stderr (its log)."""
        return self.daemon.stdout() + self.daemon.stderr()

    def run(self, *args: str, **run_args) -> subprocess.CompletedProcess:
        """`votype --root R ARGS...` in the session's environment."""
        run_args.setdefault("env", self.session.env)
        return votype_cmd.run("--root", self.root, *args, **run_args)

    def play(self) -> None:
        self.session.play(self.fixture)

    def say(self, text: str, primary: str | None = None) -> None:
        """What the next dictation produces: the Polish output `text`, from the primary ASR text `primary`
        (default: one for which `text` is polished and passes the length guard)."""
        self.replies["polished"] = text
        self.replies["primary"] = primary_for(text) if primary is None else primary

    # --- the hotkey (toggle through the socket) -------------------------------------------
    def toggle_round(self, play: bool = True) -> None:
        """The hotkey twice: toggle (recording), the fixture into the microphone, toggle, wait for idle."""
        assert self.send("toggle")["ok"]
        assert self.status() == "recording"
        if play:
            self.play()
        assert self.send("toggle")["ok"]
        self.wait_idle()

    # --- `votype start` / `votype stop` ---------------------------------------------------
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
        """One Recording: `votype start`, the fixture into the microphone, `votype stop`, until idle with its
        row in transcriptions.csv.

        `arrived` (optional) is polled with the CSV every POLL_S; the wait goes on until it holds or
        `window_s` after the row appeared.
        """
        if text is not None:
            self.say(text)
        rows_before = len(csv_records(self.root))
        recording = self.start_recording()
        # the recorder streams from the microphone (its file grows past the WAV header) before the tone plays
        wait_for(lambda: recording.exists() and recording.stat().st_size > WAV_HEADER_BYTES, timeout_s=10)
        self.play()
        mark = self.trace.position() if self.trace else 0
        self.stop_recording()
        t_row = t_arrived = None
        deadline = time.monotonic() + idle_timeout_s
        idle = False
        while True:
            now = time.monotonic()
            if t_row is None and len(csv_records(self.root)) > rows_before:
                t_row = now
            if arrived is not None and t_arrived is None and arrived():
                t_arrived = now
            idle = idle or self.status() == "idle"
            if idle and t_row is not None and (arrived is None or t_arrived is not None or now > t_row + window_s):
                break
            if now > deadline:
                raise AssertionError(f"not idle with a new row within {idle_timeout_s} s (status {self.status()}, "
                                     f"rows {len(csv_records(self.root))} of {rows_before + 1})\n"
                                     f"{self.daemon.stderr()[-3000:]}")
            time.sleep(POLL_S)
        row = csv_records(self.root)[rows_before]
        assert row["audio_path"] == str(recording), row
        return Dictation(recording, row, self.trace.execs(since=mark) if self.trace else [], t_row, t_arrived)

    # --- what the user sees -----------------------------------------------------------------
    def open_paste_target(self) -> str:
        """Open the default paste target (its insertions logged into typed_log) and focus it."""
        return open_paste_target(self.session, paste_target_argv(self.out_dir, self.typed_log))

    def typed(self) -> list[str]:
        """Every text pasted into the default paste target so far, one entry per paste."""
        return [record["text"] for record in read_jsonl(self.typed_log)]

    def wait_typed(self, expected: list[str], timeout_s: float = 5.0) -> list[str]:
        """typed() once it equals `expected` (a paste reaches the window a moment after xdotool's key press);
        fails with what arrived instead."""
        try:
            wait_for(lambda: self.typed() == expected, timeout_s=timeout_s)
        except AssertionError:
            pass
        assert self.typed() == expected
        return expected

    def nothing_typed(self) -> None:
        """Nothing reached the window, and nothing was handed to the clipboard either (guard: a paste that is
        still on its way would show in the clipboard)."""
        assert self.typed() == []
        assert clipboard_empty(self.session)

    def notified(self) -> list[Notification]:
        """Every notification sent so far (read after a barrier: tests/real_session.py)."""
        return self.session.notifications_before_barrier()

    def errors_log(self) -> str:
        """<root>/errors.log as written ("\r\n" stays "\r\n"), "" when votype has not written it."""
        path = self.root / "errors.log"
        return path.read_bytes().decode("utf-8") if path.exists() else ""

    def only_notification(self) -> Notification:
        """The one notification sent so far; it comes from the app "Votype"."""
        notified = self.notified()
        assert len(notified) == 1, notified
        assert notified[0].app_name == "Votype", notified
        return notified[0]

    def only_report(self) -> str:
        """The one failure reported so far: one urgent notification, its text also in errors.log."""
        notification = self.only_notification()
        assert notification.urgency == "critical", notification
        assert notification.body in self.errors_log()
        return notification.body

    def nothing_reported(self) -> None:
        """No notification (after the barrier), no notify: line in the daemon's log, no errors.log."""
        assert self.notified() == []
        assert "notify:" not in self.output()
        assert not (self.root / "errors.log").exists(), self.errors_log()

    def recordings(self) -> list[Path]:
        return sorted(self.root.glob("recording_*.wav"))


def paste_target_argv(out_dir: Path, typed_log: Path, status_source: Path | None = None,
                      snapshot_log: Path | None = None) -> list[str]:
    """The default paste target: mirrored into out_dir/typed.txt, every insertion logged into typed_log."""
    argv = [SYSTEM_PYTHON, str(TARGET_SCRIPT), TARGET_TITLE, str(out_dir / "typed.txt"), str(typed_log)]
    if status_source is not None:
        argv += [str(status_source), str(snapshot_log)]
    return argv


def open_paste_target(session: RealSession, argv: list[str]) -> str:
    """Open the paste target and focus it (one at a time: the window title is fixed)."""
    assert not session.run("xdotool", "search", "--name", f"^{TARGET_TITLE}$"), "a paste target is already open"
    return session.open_focused(argv, TARGET_TITLE)


@pytest.fixture
def fixture_wav(tmp_path) -> Path:
    """One second of a 440 Hz tone: what the tests play into the microphone."""
    return tone_wav(tmp_path / "fixture.wav", FIXTURE_S)


@pytest.fixture
def dictation(request, daemons, tmp_path):  # noqa: F811 - pytest fixtures
    """Factory: dictation(**options) -> a SessionDaemon whose daemon answers; every one is stopped afterwards
    (the `daemons` fixture checks its exit).

    Options: session (default: the test's real_desktop), polished, primary_reply, secondary_reply,
    polish_reply_fn (replace a service's reply), secondary (False: the secondary ASR service is off),
    primary_delay_s, polish_delay_s, held_primary, held_polish (requests wait for .release()), root,
    settings (False: no settings.db; a dict: rows on top of the default ones), paste_target (False: no
    window), env (the daemon's whole environment; default the session's), extra_env (set on top of it),
    fault (a votype_cmd.Fault / ExitTrace: the daemon runs under strace), trace (an ExecTrace: the same,
    and dictate() returns the programs it ran), snapshots (the paste target records the daemon's statuses
    at each paste), short_tone (the fixture played is a TONE_S tone of amplitude TONE_AMPLITUDE instead of
    one second at 8000).
    """
    services: list[FakeService] = []

    def service(respond, delay_s=0.0, held=False) -> FakeService:
        services.append(start_service(respond, delay_s, held))
        return services[-1]

    made: list[SessionDaemon] = []

    def make(*, session: RealSession | None = None, polished: str = POLISHED, primary_reply=None,
             secondary_reply=None, polish_reply_fn=None, secondary: bool = True, primary_delay_s: float = 0.0,
             polish_delay_s: float = 0.0, held_primary: bool = False, held_polish: bool = False,
             root: Path | None = None, settings: bool | dict = True, paste_target: bool = True,
             env: dict | None = None, extra_env: dict | None = None, fault=None, trace: ExecTrace | None = None,
             snapshots: bool = False, short_tone: bool = False) -> SessionDaemon:
        session = session or request.getfixturevalue("real_desktop")
        number = len(made) + 1
        out_dir = tmp_path / f"dictation-{number}"
        out_dir.mkdir()
        root = root or tmp_path / f"root-{number}"
        key_file = out_dir / "client_api_key"
        key_file.write_text("test-key\n")
        replies = {"primary": LONG_PRIMARY, "polished": polished}
        fixture = (tone_wav(out_dir / "tone.wav", TONE_S, amplitude=TONE_AMPLITUDE) if short_tone
                   else tone_wav(out_dir / "fixture.wav", FIXTURE_S))
        app = SessionDaemon(
            session=session, root=root, out_dir=out_dir, key_file=key_file,
            primary=service(primary_reply or (lambda request: asr_reply(replies["primary"])(request)),
                            primary_delay_s, held_primary),
            secondary=service(secondary_reply or asr_reply(SECONDARY_TEXT)) if secondary else None,
            polishing=service(polish_reply_fn or (lambda request: polish_reply(replies["polished"])(request)),
                              polish_delay_s, held_polish),
            fixture=fixture, typed_log=out_dir / "typed.jsonl", snapshot_log=out_dir / "snapshots.jsonl",
            replies=replies, trace=trace,
            env={**(env if env is not None else session.env), **(extra_env or {})})
        if settings is not False:
            if secondary:
                rows = settings_db.all_on_rows(app.primary.base_url, app.secondary.base_url,
                                               app.polishing.base_url, key_file, MODEL)
            else:
                rows = settings_db.full_rows({settings_db.POLISH: settings_db.ON}, primary_asr=app.primary.base_url,
                                             polishing_endpoint=app.polishing.base_url, polishing_model=MODEL,
                                             api_key_file=str(key_file))
            settings_db.write_rows(root, {**rows, **(settings if isinstance(settings, dict) else {})})
        if paste_target:
            daemon_stderr = out_dir / "daemon-0" / "daemon.stderr"
            open_paste_target(session, paste_target_argv(out_dir, app.typed_log, daemon_stderr if snapshots else None,
                                                         app.snapshot_log))
        made.append(app)
        app.daemon = daemons(root, out_dir=out_dir / "daemon-0", env=app.env, fault=trace or fault)
        return app

    yield make
    for app in made:
        if app.daemon is not None and app.daemon.pid != app.daemon.process.pid:  # under strace
            release_strace(app.daemon)
    for fake in services:
        stop_service(fake)


# --- recorder faults and Recording files ---------------------------------------------------

SIGTERM_BIT = 1 << (signal.SIGTERM - 1)  # in /proc/PID/status ShdPnd
STOP_TIMEOUT_S = 3.0  # the product's wait for a recorder to answer SIGTERM, before SIGKILL
GIB = 1024 ** 3
CAP_BYTES = 10 * GIB  # the documented retention cap: Recordings are kept until their total exceeds it


def recording_path(reply: dict) -> Path:
    """The Recording file a toggle that started recording names ("recording to <path>")."""
    assert reply["ok"] and reply["message"].startswith("recording to "), reply
    return Path(reply["message"].removeprefix("recording to "))


def sparse_recording(path: Path, size: int, mtime: int) -> Path:
    """A file of `size` bytes that takes no space (all of it a hole), with this modification time."""
    with open(path, "wb") as f:
        f.truncate(size)
    os.utime(path, (mtime, mtime))
    return path


def last_stderr_line(pid: int) -> str:
    """The last line a process wrote to its stderr (a file: votype gives its recorder an anonymous file)."""
    lines = Path(f"/proc/{pid}/fd/2").read_text(encoding="utf-8", errors="replace").strip().splitlines()
    assert lines, "the recorder wrote nothing to stderr"
    return lines[-1].strip()


def fail_recorder_as_it_is_stopped(app: SessionDaemon) -> tuple[subprocess.CompletedProcess, str]:
    """The arecord of a running Recording freezes (SIGSTOP); the hotkey (`votype toggle`, in the background)
    stops it; while its SIGTERM is still pending, it is killed (SIGKILL), within the product's 3 s stop
    timeout: it fails in the very moment it is stopped. Returns the finished `votype toggle` and the last
    line arecord had written to stderr."""
    reply = app.send("toggle")
    assert reply["ok"] and app.status() == "recording"
    recorder = app.recorder_pid()
    assert proc_stat(recorder)[0] == "arecord"
    app.play()
    os.kill(recorder, signal.SIGSTOP)
    stopping = votype_cmd.popen("--root", app.root, "toggle", env=app.env, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True)

    def sigterm_pending() -> bool:
        status = Path(f"/proc/{recorder}/status").read_text()
        return bool(int(re.search(r"^ShdPnd:\s*([0-9a-f]+)$", status, re.MULTILINE)[1], 16) & SIGTERM_BIT)

    started = time.monotonic()
    wait_for(sigterm_pending, timeout_s=STOP_TIMEOUT_S)
    line = last_stderr_line(recorder)
    os.kill(recorder, signal.SIGKILL)
    assert time.monotonic() - started < STOP_TIMEOUT_S  # killed before the product would have killed it
    out, err = stopping.communicate(timeout=30)
    votype_cmd.assert_no_crash(stopping.returncode, err, "votype toggle")
    app.wait_idle()
    return subprocess.CompletedProcess(stopping.args, stopping.returncode, out, err), line


# --- typing targets --------------------------------------------------------------------------------------

@dataclass
class TextTarget:
    """A window that writes what it received into a file."""

    window: str  # X window id, decimal
    file: Path

    def typed(self) -> str:
        return self.file.read_text(encoding="utf-8") if self.file.exists() else ""


def open_gtk_target(session: RealSession, tmp_path: Path, title: str = TARGET_TITLE) -> TextTarget:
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


def remote_calls(execs: list[ExecCall]) -> list[tuple[str, ...]]:
    """The argv of every `kitty @ ...` call."""
    return [call.argv for call in execs if call.argv[:2] == ("kitty", "@")]


def send_texts(execs: list[ExecCall]) -> list[tuple[str, ...]]:
    """The argv of every `kitty @ ... send-text ...` call."""
    return [argv for argv in remote_calls(execs) if "send-text" in argv]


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
                options: tuple[str, ...] = ("allow_remote_control=yes",
                                            f"listen_on=unix:{KITTY_SOCKET.format(pid='{kitty_pid}')}"),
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


def rc_gate_kitty(session: RealSession, tmp_path: Path, name: str, cut_on: str, **start_args) -> KittyTarget:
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
