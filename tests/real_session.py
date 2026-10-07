"""A private desktop session made of the real tools votype talks to, for black-box tests.

    def test_x(real_desktop):          # the shared fixture: one RealSession per test
        subprocess.run([...votype...], env=real_desktop.env)

    with real_session(tmp_path / "session") as session:   # or started by hand
        ...

One session is:
  - Xvfb (a private X display) with metacity (for _NET_ACTIVE_WINDOW), so the real xdotool, xclip
    and xprop type into real windows;
  - a private D-Bus session bus (dbus-daemon) with dunst as the notification server, so the real
    notify-send shows real notifications; dbus-monitor records every Notify call on the bus;
  - PipeWire with WirePlumber, whose default source is a virtual microphone (pw-loopback): whatever
    `play()` plays into the loopback's sink is what the real pw-record (or arecord through PipeWire's
    ALSA plugin) records.

`session.env` holds DISPLAY, DBUS_SESSION_BUS_ADDRESS, XDG_RUNTIME_DIR (PipeWire's socket is there)
and a private HOME/XDG dirs; pass it to every process under test. Nothing reaches the user's display,
bus or audio. Every process runs in its own process group and is gone after the `with` block.
"""

import array
import math
import os
import re
import signal
import subprocess
import time
import uuid
import wave
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

import pytest

STARTUP_TIMEOUT_S = 10.0
MIC_SOURCE = "votype-test-mic"  # the default source: what votype records
MIC_INPUT = "votype-test-mic-input"  # the sink feeding it: where play() plays
NOTIFY_MATCH = "type='method_call',interface='org.freedesktop.Notifications',member='Notify'"
# dbus-monitor prints a Notify call as its arguments, one per line, strings unescaped between quotes
# (a body may span lines): app_name, replaces_id, app_icon, summary, body, actions, hints, expire_timeout.
NOTIFY_CALL = re.compile(
    r'^method call .*member=Notify\n'
    r'   string "(?P<app_name>.*)"\n'
    r'   uint32 \d+\n'
    r'   string ".*"\n'
    r'   string "(?P<summary>.*)"\n'
    r'   string "(?P<body>[\s\S]*?)"\n'
    r'   array \[\n(?:.*\n)*?   \]\n'
    r'   array \[\n(?P<hints>(?:.*\n)*?)   \]\n'
    r'   int32 (?P<expire_timeout>-?\d+)$',
    re.MULTILINE)
URGENCY_HINT = re.compile(r'string "urgency"\n\s+variant\s+byte (\d)')
URGENCY_NAMES = {0: "low", 1: "normal", 2: "critical"}
BARRIER_APP = "votype-test-barrier"  # the app name of the notifications_before_barrier() marker
BARRIER_TIMEOUT_S = 10.0


def wait_for(predicate, timeout_s: float = STARTUP_TIMEOUT_S, interval_s: float = 0.05):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval_s)
    raise AssertionError(f"condition not met within {timeout_s}s")


def x(*argv: str, env: dict | None = None) -> str:
    return subprocess.run(list(argv), capture_output=True, text=True, timeout=5, env=env).stdout.strip()


def stop_process_group(process: subprocess.Popen) -> None:
    """Stop the process and, if it leads its own process group, everything left in that group."""
    group = os.getpgid(process.pid) if process.poll() is None else None
    process.terminate()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=10)
    if group == process.pid:
        for signum in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(group, signum)
            except ProcessLookupError:
                return
            time.sleep(0.1)


def session_processes() -> dict[int, str]:
    """{pid: state} of every process in this container except the test runner itself."""
    processes = {}
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit() and int(entry.name) != os.getpid():
            try:
                processes[int(entry.name)] = (entry / "stat").read_text().rsplit(")", 1)[1].split()[0]
            except OSError:
                pass
    return processes


@dataclass(frozen=True)
class Notification:
    app_name: str
    summary: str
    body: str
    urgency: str  # low, normal or critical
    expire_timeout_ms: int


def parse_notifications(monitor_output: str) -> list[Notification]:
    """Every Notify call in dbus-monitor's output, in order."""
    found = []
    for call in NOTIFY_CALL.finditer(monitor_output):
        urgency = URGENCY_HINT.search(call["hints"])
        found.append(Notification(call["app_name"], call["summary"], call["body"],
                                  URGENCY_NAMES[int(urgency[1])] if urgency else "normal",
                                  int(call["expire_timeout"])))
    return found


@dataclass
class RealSession:
    env: dict
    notify_log: Path
    processes: list = field(default_factory=list)

    def start(self, argv: list[str], **popen) -> subprocess.Popen:
        """Start a process in this session, in its own process group (stopped with the session)."""
        popen.setdefault("stdout", subprocess.DEVNULL)
        popen.setdefault("stderr", subprocess.DEVNULL)
        popen.setdefault("env", self.env)
        process = subprocess.Popen(argv, start_new_session=True, **popen)
        self.processes.append(process)
        return process

    def run(self, *argv: str) -> str:
        return x(*argv, env=self.env)

    def open_focused(self, argv: list[str], title: str) -> str:
        """Start an application, wait for its window and focus it; returns the X window id."""
        self.start(argv)
        window = wait_for(lambda: self.run("xdotool", "search", "--name", f"^{title}$")).split()[0]
        self.run("xdotool", "windowactivate", "--sync", window)
        wait_for(lambda: self.run("xdotool", "getactivewindow") == window)
        return window

    def play(self, wav: Path) -> None:
        """Play a WAV file into the microphone; returns once it has been played."""
        subprocess.run(["pw-play", "--target", MIC_INPUT, str(wav)], env=self.env, check=True, timeout=60,
                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)

    def notifications(self) -> list[Notification]:
        return parse_notifications(self.notify_log.read_text(encoding="utf-8", errors="replace"))

    def notify_call_lines(self) -> list[str]:
        """The raw "member=Notify" lines of dbus-monitor's log, one per Notify call, however it is formatted."""
        return [line for line in self.notify_log.read_text(encoding="utf-8", errors="replace").splitlines()
                if "member=Notify" in line]

    # --- the audio stack, for recorder faults ---------------------------------------------------
    def audio_process(self, name: str) -> subprocess.Popen:
        """The running process this session started as `name` (pipewire, wireplumber, pw-loopback)."""
        running = [p for p in self.processes if Path(p.args[0]).name == name and p.poll() is None]
        assert running, f"no {name} is running in this session"
        return running[-1]

    def signal_audio_server(self, signum: int) -> None:
        """Send a signal to PipeWire (SIGSTOP freezes it, SIGCONT thaws it, SIGKILL crashes it)."""
        server = self.audio_process("pipewire")
        os.kill(server.pid, signum)
        if signum == signal.SIGKILL:
            server.wait(timeout=10)

    def unplug_microphone(self) -> None:
        """Stop the virtual microphone (pw-loopback); returns once PipeWire has no default source any more."""
        stop_process_group(self.audio_process("pw-loopback"))
        wait_for(lambda: subprocess.run(["wpctl", "inspect", "@DEFAULT_AUDIO_SOURCE@"], env=self.env,
                                        capture_output=True, timeout=5).returncode != 0)

    def restart_audio(self) -> None:
        """After PipeWire was killed: stop what is left of the audio stack and start it again (PipeWire,
        WirePlumber, the virtual microphone as the default source)."""
        for name in ("pw-loopback", "wireplumber", "pipewire"):
            for process in [p for p in self.processes if Path(p.args[0]).name == name and p.poll() is None]:
                stop_process_group(process)
        runtime = Path(self.env["XDG_RUNTIME_DIR"])
        for stale in runtime.glob("pipewire-0*"):  # the killed server's socket and lock
            stale.unlink()
        _start_audio(self)

    def notifications_before_barrier(self, timeout_s: float = BARRIER_TIMEOUT_S) -> list[Notification]:
        """Every notification sent before this call (earlier barriers left out), once all of them are surely
        in the log.

        Sends a barrier notification with the real notify-send and waits until dbus-monitor has recorded
        it: the bus delivers messages in order, so every Notify call that was sent before (e.g. by a
        votype process that has exited) is in the log above it. Checks that the parser found every
        Notify call above the barrier (a call it skipped would make an `== []` check pass for nothing).
        """
        marker = f"{BARRIER_APP} {uuid.uuid4().hex}"
        subprocess.run(["notify-send", "-a", BARRIER_APP, BARRIER_APP, marker], env=self.env, check=True,
                       timeout=timeout_s, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)

        def barrier_call():
            log = self.notify_log.read_text(encoding="utf-8", errors="replace")
            for call in NOTIFY_CALL.finditer(log):
                if call["body"] == marker:
                    return log[:call.start()]
            return None

        before = wait_for(barrier_call, timeout_s=timeout_s)
        found = parse_notifications(before)
        raw_calls = sum(1 for line in before.splitlines() if "member=Notify" in line)
        assert raw_calls == len(found), (
            f"{raw_calls} Notify calls in the dbus-monitor log, but {len(found)} parsed:\n{before}")
        return [notification for notification in found if notification.app_name != BARRIER_APP]

    def notifications_after_barrier(self) -> list[Notification]:
        """Every notification sent on this session's bus before this call (the barriers excluded).

        For "what did votype report" once votype has exited: a real notify-send returns after the server
        answered, but dbus-monitor may not have written the call yet. So this sends a barrier notification
        and waits until the monitor logged it: the bus delivers to the monitor in order, so everything sent
        before is in the log too. Every raw Notify call in the log must have been parsed: a call the parser
        cannot read would vanish, and `== []` would pass for nothing.
        """
        token = f"barrier-{time.monotonic_ns()}"
        subprocess.run(["notify-send", f"--app-name={BARRIER_APP}", token, token], env=self.env, check=True,
                       timeout=10, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        log = wait_for(lambda: (text := self.notify_log.read_text(encoding="utf-8", errors="replace"))
                       and any(n.summary == token for n in parse_notifications(text)) and text)
        parsed = parse_notifications(log)
        raw = sum(1 for line in log.splitlines() if line.startswith("method call ") and "member=Notify" in line)
        assert raw == len(parsed), f"{raw} Notify calls on the bus, {len(parsed)} parsed:\n{log}"
        before = parsed[:next(i for i, n in enumerate(parsed) if n.summary == token)]
        return [n for n in before if n.app_name != BARRIER_APP]



def tone_wav(path: Path, seconds: float = 1.0, hz: int = 440, amplitude: int = 8000, rate: int = 16000) -> Path:
    """A mono 16-bit WAV of a sine tone, for play()."""
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(array.array("h", (int(amplitude * math.sin(2 * math.pi * hz * i / rate))
                                          for i in range(int(seconds * rate)))).tobytes())
    return path


def session_env(home: Path) -> dict:
    runtime = home / "run"
    runtime.mkdir(parents=True, mode=0o700)
    env = {k: v for k, v in os.environ.items()
           if k not in ("DBUS_SESSION_BUS_ADDRESS", "WAYLAND_DISPLAY", "PULSE_SERVER", "PIPEWIRE_REMOTE")}
    env.update(HOME=str(home), XDG_RUNTIME_DIR=str(runtime), XDG_CONFIG_HOME=str(home / ".config"),
               XDG_CACHE_HOME=str(home / ".cache"), XDG_DATA_HOME=str(home / ".local/share"),
               XDG_STATE_HOME=str(home / ".local/state"),
               NO_AT_BRIDGE="1")  # GTK: no accessibility bus to activate
    return env


def _start_display(session: RealSession) -> None:
    read_fd, write_fd = os.pipe()
    session.start(["Xvfb", "-displayfd", str(write_fd), "-screen", "0", "800x600x24", "-nolisten", "tcp"],
                  pass_fds=(write_fd,))
    os.close(write_fd)
    with os.fdopen(read_fd) as displayfd:
        session.env["DISPLAY"] = f":{displayfd.readline().strip()}"


def _start_bus(session: RealSession) -> None:
    address = f"unix:path={session.env['XDG_RUNTIME_DIR']}/bus"
    bus = session.start(["dbus-daemon", "--session", "--nofork", "--nopidfile", f"--address={address}",
                         "--print-address=1"], stdout=subprocess.PIPE, text=True)
    with bus.stdout:
        bus.stdout.readline()  # printed once it listens
    session.env["DBUS_SESSION_BUS_ADDRESS"] = address


def _has_owner(session: RealSession, name: str) -> bool:
    return "true" in session.run("gdbus", "call", "--session", "--dest", "org.freedesktop.DBus",
                                 "--object-path", "/org/freedesktop/DBus",
                                 "--method", "org.freedesktop.DBus.NameHasOwner", name)


def _start_notifications(session: RealSession) -> None:
    with open(session.notify_log, "w") as log:
        session.start(["dbus-monitor", "--session", NOTIFY_MATCH], stdout=log, stderr=subprocess.STDOUT)
    wait_for(lambda: "member=NameLost" in session.notify_log.read_text())  # it became a monitor
    session.start(["dunst"])
    wait_for(lambda: _has_owner(session, "org.freedesktop.Notifications"))


def _start_audio(session: RealSession) -> None:
    session.start(["pipewire"])
    wait_for(lambda: Path(session.env["XDG_RUNTIME_DIR"], "pipewire-0").is_socket())
    session.start(["wireplumber"])
    session.start(["pw-loopback",
                   f"--capture-props=media.class=Audio/Sink node.name={MIC_INPUT} audio.position=[MONO]",
                   f"--playback-props=media.class=Audio/Source node.name={MIC_SOURCE} audio.position=[MONO]"])
    wait_for(lambda: f'node.name = "{MIC_SOURCE}"' in session.run("wpctl", "inspect", "@DEFAULT_AUDIO_SOURCE@"))


def start_pulse(session: RealSession) -> str:
    """Start pipewire-pulse (PipeWire's PulseAudio server) in the session, so the real pactl works there;
    returns its PULSE_SERVER address. Not part of every session: votype itself does not use it."""
    native = Path(session.env["XDG_RUNTIME_DIR"], "pulse", "native")
    session.start(["pipewire-pulse"])
    wait_for(native.is_socket)
    return f"unix:{native}"


def notify_fence(session: RealSession) -> None:
    """Send a notification of the app "probe" and wait until dbus-monitor logged it: every Notify call
    made before has been logged too."""
    subprocess.run(["notify-send", "--app-name=probe", "probe", "fence"], env=session.env, check=True, timeout=10)
    wait_for(lambda: any(n.app_name == "probe" for n in session.notifications()))


@contextmanager
def real_session(home: Path):
    """Start a RealSession under `home` (a new directory); everything it started is stopped afterwards."""
    session = RealSession(session_env(home), home / "notifications.log")
    try:
        _start_display(session)
        _start_bus(session)
        session.start(["metacity", "--no-composite"])
        wait_for(lambda: session.run("xprop", "-root", "_NET_SUPPORTING_WM_CHECK")
                 .startswith("_NET_SUPPORTING_WM_CHECK(WINDOW)"))
        _start_notifications(session)
        _start_audio(session)
        yield session
    finally:
        for process in reversed(session.processes):
            stop_process_group(process)


@pytest.fixture
def real_desktop(tmp_path):
    """A RealSession for this test, under tmp_path/session; stopped afterwards."""
    with real_session(tmp_path / "session") as session:
        yield session
