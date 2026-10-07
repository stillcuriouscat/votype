"""The real `votype --root R daemon --no-tray` in a RealSession, driven as the user drives it, for black-box
tests of the hotkey flow (no votype import).

    def test_x(dictation):
        app = dictation(polished="你好。")   # settings.db, fake services, the GTK paste target, the daemon
        app.toggle_round()                  # toggle, play the fixture into the microphone, toggle, wait idle
        assert app.typed() == ["你好。"]
        assert app.notified() == []         # read after a notification barrier

Everything is real except the HTTP services (tests/fake_http.py): the real pw-record records PipeWire's
virtual microphone, the real xclip/xdotool paste into a GTK window (tests/paste_log_target.py logs every
insertion), the real notify-send reaches dunst, read back from the session bus.

settings.db is the old harness's (tests/thin/daemon_harness.py): the primary ASR service answers
LONG_PRIMARY, the secondary ASR service is on and answers "secondary text", Polish is on with the model
"test-model", and the API key file lies outside the root. The daemon's output goes to a file outside the
root.
"""

import array
import csv
import json
import math
import os
import re
import shutil
import signal
import subprocess
import time
import uuid
import wave
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from tests import daemon_protocol, settings_db, votype_cmd
from tests.blackbox_daemon import DaemonProcess, daemons  # noqa: F401 - fixture used by `dictation`
from tests.fake_http import FakeService, asr_reply, polish_reply, start_service, stop_service
from tests.real_session import Notification, RealSession, parse_notifications, real_desktop  # noqa: F401
from tests.real_session import wait_for

LONG_PRIMARY = "这是一句足够长需要润色的主识别文本"  # 17 characters: polished, not a Short Transcript
SECONDARY_TEXT = "secondary text"
POLISHED = "打好的字。"
MODEL = "test-model"
SYSTEM_PYTHON = "/usr/bin/python3"  # has PyGObject; the test runner's Python does not
TARGET_SCRIPT = Path(__file__).with_name("paste_log_target.py")
TARGET_TITLE = "votype-paste-target"
BARRIER_APP = "votype-test-barrier"
STATUS_LINE = re.compile(r"votype\.daemon: status: (\w+)$", re.MULTILINE)  # the daemon logs each status change
RECORDER_NAMES = ("pw-record", "arecord")
SAMPLE_RATE = 16000
FIXTURE_S = 1.0
SETTLE_TIMEOUT_S = 20.0
WAV_HEADER_BYTES = 44


def write_wav(path: Path, samples: list[int]) -> Path:
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(SAMPLE_RATE)
        wav.writeframes(array.array("h", samples).tobytes())
    return path


def tone(seconds: float, amplitude: int = 8000, hz: float = 440) -> list[int]:
    return [int(amplitude * math.sin(2 * math.pi * hz * i / SAMPLE_RATE)) for i in range(int(seconds * SAMPLE_RATE))]


def proc_stat(pid: int) -> tuple[str, str, int] | None:
    """(comm, state, parent pid) from /proc, or None when the process is gone."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    rest = stat[stat.rindex(")") + 2:].split()
    return stat[stat.index("(") + 1:stat.rindex(")")], rest[0], int(rest[1])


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


def training_rows(root: Path) -> list[dict]:
    with open(root / "transcriptions.csv", newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def read_jsonl(path: Path) -> list:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def settled_notifications(session: RealSession) -> list[Notification]:
    """Every notification sent so far, read after a barrier: the test's own notification, sent now, is in the
    log, so everything the daemon sent before it is too (each notify-send waits for the bus's answer). The
    barrier is left out. Guard: the parser read every Notify call in the log."""
    token = uuid.uuid4().hex
    subprocess.run(["notify-send", "-a", BARRIER_APP, token], env=session.env, check=True, timeout=10,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    wait_for(lambda: token in session.notify_log.read_text(encoding="utf-8", errors="replace"))
    log = session.notify_log.read_text(encoding="utf-8", errors="replace")
    parsed = parse_notifications(log)
    calls = sum(1 for line in log.splitlines() if "member=Notify" in line)
    assert calls == len(parsed), f"{calls} Notify calls in the log, {len(parsed)} parsed:\n{log}"
    return [n for n in parsed if n.app_name != BARRIER_APP]


def clipboard_empty(env: dict) -> bool:
    """Nobody holds the CLIPBOARD selection: `xclip -selection clipboard -o` fails."""
    return subprocess.run(["xclip", "-selection", "clipboard", "-o"], env=env, capture_output=True,
                          timeout=10).returncode != 0


def execve_delay(xdotool_delay_us: int) -> "StraceWrap":
    """strace delaying every execve of /usr/bin/xdotool by `xdotool_delay_us` (strace starts the daemon)."""
    xdotool = Path("/usr/bin/xdotool")
    assert xdotool.is_file() and not xdotool.is_symlink()  # strace -P matches the path execve gets
    return StraceWrap(["-e", "trace=execve", "-e", f"inject=execve:delay_enter={xdotool_delay_us}",
                       "-P", "/usr/bin/xdotool"])


@dataclass(frozen=True)
class StraceWrap:
    """`strace -f --seccomp-bpf [-o LOG] OPTIONS -- argv`; passed where blackbox_daemon takes a Fault."""

    options: list
    log: Path | None = None

    def wrap(self, argv: list[str]) -> list[str]:
        strace = shutil.which("strace")
        assert strace, "strace is not installed"
        output = ["-o", str(self.log)] if self.log is not None else []
        return [strace, "-f", "--seccomp-bpf", *output, *self.options, "--", *argv]


@dataclass
class Dictation:
    """One real daemon on one root, in a RealSession, with its fake services."""

    session: RealSession
    root: Path
    out_dir: Path
    key_file: Path
    primary: FakeService
    secondary: FakeService
    polishing: FakeService
    fixture: Path
    typed_log: Path
    snapshot_log: Path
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

    def play(self) -> None:
        self.session.play(self.fixture)

    def toggle_round(self, play: bool = True) -> None:
        """The hotkey twice: toggle (recording), the fixture into the microphone, toggle, wait for idle."""
        assert self.send("toggle")["ok"]
        assert self.status() == "recording"
        if play:
            self.play()
        assert self.send("toggle")["ok"]
        self.wait_idle()

    # --- what the user sees -----------------------------------------------------------------
    def typed(self) -> list[str]:
        """Every text pasted into the GTK window so far, one entry per paste."""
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
        assert clipboard_empty(self.session.env)

    def notified(self) -> list[Notification]:
        return settled_notifications(self.session)

    def errors_log(self) -> str:
        path = self.root / "errors.log"
        return path.read_text(encoding="utf-8") if path.exists() else ""

    def only_report(self) -> str:
        """The one failure reported so far: one urgent notification, its text also in errors.log."""
        notified = self.notified()
        assert len(notified) == 1, notified
        assert notified[0].urgency == "critical", notified[0]
        assert notified[0].body in self.errors_log()
        return notified[0].body

    def nothing_reported(self) -> None:
        """No notification (after the barrier), no notify: line in the daemon's log, no errors.log."""
        assert self.notified() == []
        assert "notify:" not in self.output()
        assert not (self.root / "errors.log").exists()

    def recordings(self) -> list[Path]:
        return sorted(self.root.glob("recording_*.wav"))


@pytest.fixture
def fixture_wav(tmp_path) -> Path:
    """One second of a 440 Hz tone: what the tests play into the microphone."""
    return write_wav(tmp_path / "fixture.wav", tone(FIXTURE_S))


@pytest.fixture
def dictation(real_desktop, daemons, fixture_wav, tmp_path):  # noqa: F811 - pytest fixtures
    """Factory: dictation(**options) -> a Dictation whose daemon answers.

    Options: polished, primary_reply, secondary_reply, polish_reply_fn (replace the Polish reply),
    primary_delay_s, polish_delay_s, held_primary, held_polish (requests wait for .release()), root,
    settings (False: no settings.db; a dict: rows on top of the harness's), paste_target (False: no window),
    env (the daemon's whole environment; default the session's), extra_env (set on top of it),
    fault (a StraceWrap / Fault: the daemon runs under strace), snapshots (the paste target records the
    daemon's statuses at each paste).
    """
    services: list[FakeService] = []

    def service(respond, delay_s=0.0, held=False) -> FakeService:
        services.append(start_service(respond, delay_s, held))
        return services[-1]

    count = 0
    made: list[Dictation] = []

    def make(*, polished: str = POLISHED, primary_reply=None, secondary_reply=None, polish_reply_fn=None,
             primary_delay_s: float = 0.0, polish_delay_s: float = 0.0, held_primary: bool = False,
             held_polish: bool = False, root: Path | None = None, settings: bool | dict = True,
             paste_target: bool = True, env: dict | None = None, extra_env: dict | None = None, fault=None,
             snapshots: bool = False) -> Dictation:
        nonlocal count
        count += 1
        out_dir = tmp_path / f"dictation-{count}"
        out_dir.mkdir()
        root = root or tmp_path / f"root-{count}"
        key_file = out_dir / "client_api_key"
        key_file.write_text("test-key\n")
        app = Dictation(
            session=real_desktop, root=root, out_dir=out_dir, key_file=key_file,
            primary=service(primary_reply or asr_reply(LONG_PRIMARY), primary_delay_s, held_primary),
            secondary=service(secondary_reply or asr_reply(SECONDARY_TEXT)),
            polishing=service(polish_reply_fn or polish_reply(polished), polish_delay_s, held_polish),
            fixture=fixture_wav, typed_log=out_dir / "typed.jsonl", snapshot_log=out_dir / "snapshots.jsonl",
            env={**(env if env is not None else real_desktop.env), **(extra_env or {})})
        if settings is not False:
            rows = settings_db.all_on_rows(app.primary.base_url, app.secondary.base_url, app.polishing.base_url,
                                           key_file, MODEL)
            settings_db.write_rows(root, {**rows, **(settings if isinstance(settings, dict) else {})})
        if paste_target:
            argv = [SYSTEM_PYTHON, str(TARGET_SCRIPT), TARGET_TITLE, str(app.typed_log)]
            if snapshots:
                argv += [str(out_dir / "daemon-0" / "daemon.stderr"), str(app.snapshot_log)]
            open_paste_target(real_desktop, argv)
        made.append(app)
        app.daemon = daemons(root, out_dir=out_dir / "daemon-0", env=app.env, fault=fault)
        return app

    yield make
    for app in made:
        if app.daemon is not None and app.daemon.pid != app.daemon.process.pid:  # under strace
            release_strace(app.daemon)
    for fake in services:
        stop_service(fake)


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


def open_paste_target(session: RealSession, argv: list[str]) -> str:
    """Open the paste target and focus it (one at a time: the window title is fixed)."""
    assert not session.run("xdotool", "search", "--name", f"^{TARGET_TITLE}$"), "a paste target is already open"
    return session.open_focused(argv, TARGET_TITLE)


def wait_gone(pid: int, timeout_s: float = 10.0) -> None:
    """Until the process has exited (a zombie counts: its parent reaps it later)."""
    wait_for(lambda: not is_alive(pid), timeout_s=timeout_s)


def wait_file_over(path: Path, size: int, timeout_s: float) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if path.exists() and path.stat().st_size > size:
            return True
        time.sleep(0.05)
    return False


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


def path_without_pw_record(directory: Path) -> str:
    """A PATH of one directory: a symlink to every program in /usr/bin except pw-record, so votype records
    with the real arecord (through PipeWire's ALSA plugin)."""
    directory.mkdir()
    for program in Path("/usr/bin").iterdir():
        if program.name != "pw-record":
            (directory / program.name).symlink_to(program)
    return str(directory)


def last_stderr_line(pid: int) -> str:
    """The last line a process wrote to its stderr (a file: votype gives its recorder an anonymous file)."""
    lines = Path(f"/proc/{pid}/fd/2").read_text(encoding="utf-8", errors="replace").strip().splitlines()
    assert lines, "the recorder wrote nothing to stderr"
    return lines[-1].strip()


def fail_recorder_as_it_is_stopped(app: Dictation) -> tuple[subprocess.CompletedProcess, str]:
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
