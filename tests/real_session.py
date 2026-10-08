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

`session.env` holds DISPLAY, DBUS_SESSION_BUS_ADDRESS, XDG_RUNTIME_DIR (a short directory of its own: the
bus and PipeWire sockets are there) and a private HOME/XDG dirs; pass it to every process under test. Nothing reaches the user's display,
bus or audio. Every process runs in its own process group and is gone after the `with` block.
"""

import array
import math
import os
import re
import shutil
import signal
import struct
import subprocess
import tempfile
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
BARRIER_APP = "votype-test-barrier"  # the app name of notifications_before_barrier()'s own notifications
BARRIER_TIMEOUT_S = 10.0
PLAY_TIMEOUT_S = 10.0  # play(): how long the recorder may take to hold the sound, past the microphone's delay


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
    mic_delay_s: float = 0.0  # how long the virtual microphone holds the sound before it delivers it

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

    def play(self, wav: Path, into: Path) -> None:
        """Play a WAV file into the microphone; returns once `into`, the WAV file a recorder is writing from the
        microphone, holds it (holds_all_of).

        pw-play ends when PipeWire has taken the sound, not when the microphone has delivered it: the
        sound still goes through the virtual microphone and the recorder's buffers. On a loaded machine
        that took longer than the sound, so a Recording stopped right after pw-play held none of it
        ("Microphone delivered no signal", nothing typed: flaky test_kitty_chunks, 2026-10-07).
        Under heavy CPU load the sandbox's PipeWire (no realtime priority) can also drop the start of a
        sound; when it dropped all of it, this fails and says so.
        """
        subprocess.run(["pw-play", "--target", MIC_INPUT, str(wav)], env=self.env, check=True, timeout=60,
                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        timeout_s = PLAY_TIMEOUT_S + self.mic_delay_s
        try:
            wait_for(lambda: holds_all_of(into, wav), timeout_s=timeout_s)
        except AssertionError:
            samples, rate = recorded_samples(into)
            raise AssertionError(
                f"the microphone did not deliver {wav.name} into {into} within {timeout_s:g} s after pw-play ended: "
                f"{len(samples) / rate:.2f} s recorded, loudest sample {max(map(abs, samples), default=0)}") from None

    def notify_log_text(self) -> str:
        """dbus-monitor's log as it is: bytes decoded as UTF-8 (a byte that is not, e.g. a path cut short,
        becomes U+FFFD) and no newline translation, so a body's "\r\n" stays "\r\n"."""
        return self.notify_log.read_bytes().decode("utf-8", errors="replace")

    def notifications(self) -> list[Notification]:
        """Every notification dbus-monitor has logged so far (a call still in flight may be missing: to read
        what an exited process sent, use notifications_before_barrier())."""
        return parse_notifications(self.notify_log_text())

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
            log = self.notify_log_text()
            for call in NOTIFY_CALL.finditer(log):
                if call["body"] == marker:
                    return log[:call.start()]
            return None

        before = wait_for(barrier_call, timeout_s=timeout_s)
        found = parse_notifications(before)
        raw_calls = sum(1 for line in before.split("\n") if line.startswith("method call ") and "member=Notify" in line)
        assert raw_calls == len(found), (
            f"{raw_calls} Notify calls in the dbus-monitor log, but {len(found)} parsed:\n{before}")
        return [notification for notification in found if notification.app_name != BARRIER_APP]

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
        _start_pipewire(self)()
        _start_microphone(self)()


SAMPLE_RATE = 16000


def tone(seconds: float, amplitude: int = 8000, hz: float = 440, rate: int = SAMPLE_RATE) -> list[int]:
    """The samples of a sine tone."""
    return [int(amplitude * math.sin(2 * math.pi * hz * i / rate)) for i in range(int(seconds * rate))]


def square(seconds: float, amplitude: int, rate: int = SAMPLE_RATE) -> list[int]:
    """The samples of a square wave of 1 kHz (8 samples high, 8 low at 16 kHz)."""
    return [amplitude if (i // 8) % 2 == 0 else -amplitude for i in range(int(seconds * rate))]


def tone_power(samples: list[int], hz: float, rate: int = SAMPLE_RATE) -> float:
    """The power of one frequency in the samples (Goertzel)."""
    coefficient = 2 * math.cos(2 * math.pi * hz / rate)
    previous = before = 0.0
    for sample in samples:
        previous, before = sample + coefficient * previous - before, previous
    return previous * previous + before * before - coefficient * previous * before


def samples_of(wav_path: Path) -> list[int]:
    """The samples of a Recording (mono 16-bit at 16 kHz, as votype records)."""
    with wave.open(str(wav_path)) as wav:
        assert (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) == (1, 2, SAMPLE_RATE)
        return list(array.array("h", wav.readframes(wav.getnframes())))


def sounding_seconds(samples: list[int], threshold: int = 1000, window: int = 160) -> float:
    """Seconds of 10 ms windows whose peak is above `threshold` (at 16 kHz)."""
    windows = [samples[i:i + window] for i in range(0, len(samples), window)]
    return sum(1 for w in windows if max(map(abs, w)) > threshold) * window / SAMPLE_RATE


def write_wav(path: Path, samples: list[int], rate: int = SAMPLE_RATE) -> Path:
    """A mono 16-bit WAV of these samples."""
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(array.array("h", samples).tobytes())
    return path


def recorded_samples(path: Path) -> tuple[list[int], int]:
    """The samples a recorder (pw-record, arecord: mono 16-bit WAV) has written to `path` so far, and their rate;
    readable while it records (its header's sizes are not final yet)."""
    data = path.read_bytes() if path.exists() else b""
    fmt, chunk = data.find(b"fmt "), data.find(b"data")
    if fmt < 0 or chunk < 0:
        return [], SAMPLE_RATE
    channels, rate = struct.unpack_from("<HI", data, fmt + 10)
    bits = struct.unpack_from("<H", data, fmt + 22)[0]
    assert (channels, bits) == (1, 16), (path, channels, bits)
    body = data[chunk + 8:]
    return list(array.array("h", body[:len(body) - len(body) % 2])), rate


def holds_all_of(recording: Path, sound: Path) -> bool:
    """`recording` holds the whole of `sound`: from the sound's first loud sample on (a quarter of its peak), as
    much recorded time as the sound has from there to its end."""
    with wave.open(str(sound)) as wav:
        played, played_rate = array.array("h", wav.readframes(wav.getnframes())), wav.getframerate()
    threshold = max(map(abs, played)) // 4
    played_onset = next(i for i, sample in enumerate(played) if abs(sample) >= threshold)
    samples, rate = recorded_samples(recording)
    onset = next((i for i, sample in enumerate(samples) if abs(sample) >= threshold), None)
    needed = math.ceil((len(played) - played_onset) * rate / played_rate)
    return onset is not None and len(samples) - onset >= needed


def recorder_output(pid: int) -> Path:
    """The file a recorder (pw-record or arecord, as votype runs them: the path is the last argument) writes."""
    return Path(os.fsdecode(Path(f"/proc/{pid}/cmdline").read_bytes().rstrip(b"\0").split(b"\0")[-1]))


def tone_wav(path: Path, seconds: float = 1.0, hz: float = 440, amplitude: int = 8000,
             rate: int = SAMPLE_RATE) -> Path:
    """A mono 16-bit WAV of a sine tone, for play()."""
    return write_wav(path, tone(seconds, amplitude, hz, rate), rate)


def session_env(home: Path) -> dict:
    """The session's environment: HOME and the XDG dirs under `home` (created), XDG_RUNTIME_DIR a new short
    directory of its own under the temporary directory, as /run/user/UID is: the bus, PipeWire and Pulse
    sockets live there, and a socket path has at most 107 bytes (a test's tmp_path, with a Chinese name in
    it, can be longer). real_session() removes it."""
    home.mkdir(parents=True, exist_ok=True)
    runtime = Path(tempfile.mkdtemp(prefix="votype-run-"))
    env = {k: v for k, v in os.environ.items()
           if k not in ("DBUS_SESSION_BUS_ADDRESS", "WAYLAND_DISPLAY", "PULSE_SERVER", "PIPEWIRE_REMOTE")}
    env.update(HOME=str(home), XDG_RUNTIME_DIR=str(runtime), XDG_CONFIG_HOME=str(home / ".config"),
               XDG_CACHE_HOME=str(home / ".cache"), XDG_DATA_HOME=str(home / ".local/share"),
               XDG_STATE_HOME=str(home / ".local/state"),
               NO_AT_BRIDGE="1")  # GTK: no accessibility bus to activate
    return env


def xvfb_argv(displayfd: int) -> list[str]:
    """Xvfb on a free display number, which it writes to `displayfd` once it listens.

    -noreset: by default Xvfb resets ("regenerates") when its last client disconnects, and a reset drops
    every connection still in its setup. Starting a session, the only client is often the xprop polling
    for the window manager; when it disconnected just as metacity connected, metacity died with "Unable
    to open X display" (flaky full runs, 2026-10-07). A real desktop never has zero clients; the gate's
    Xvfb runs with -noreset too.
    """
    return ["Xvfb", "-displayfd", str(displayfd), "-screen", "0", "800x600x24", "-nolisten", "tcp", "-noreset"]


def _start_display(session: RealSession) -> None:
    read_fd, write_fd = os.pipe()
    session.start(xvfb_argv(write_fd), pass_fds=(write_fd,))
    os.close(write_fd)
    with os.fdopen(read_fd) as displayfd:
        session.env["DISPLAY"] = f":{displayfd.readline().strip()}"


def dbus_address_value(text: str) -> str:
    """`text` escaped for a D-Bus address: every byte outside [-0-9A-Za-z_/.\\*] as %XX (UTF-8). Unescaped, a
    path with other bytes (a Chinese directory name) is an invalid address: clients refuse to connect."""
    return "".join(chr(byte) if re.fullmatch(rb"[-0-9A-Za-z_/.\\*]", bytes([byte])) else f"%{byte:02x}"
                   for byte in text.encode())


def _start_bus(session: RealSession) -> None:
    address = f"unix:path={dbus_address_value(session.env['XDG_RUNTIME_DIR'] + '/bus')}"
    bus = session.start(["dbus-daemon", "--session", "--nofork", "--nopidfile", f"--address={address}",
                         "--print-address=1"], stdout=subprocess.PIPE, text=True)
    with bus.stdout:
        bus.stdout.readline()  # printed once it listens
    session.env["DBUS_SESSION_BUS_ADDRESS"] = address


def _has_owner(session: RealSession, name: str) -> bool:
    return "true" in session.run("gdbus", "call", "--session", "--dest", "org.freedesktop.DBus",
                                 "--object-path", "/org/freedesktop/DBus",
                                 "--method", "org.freedesktop.DBus.NameHasOwner", name)


def _start_window_manager(session: RealSession):
    """Start metacity; returns the wait until it manages the display."""
    session.start(["metacity", "--no-composite"])
    return lambda: wait_for(lambda: session.run("xprop", "-root", "_NET_SUPPORTING_WM_CHECK")
                            .startswith("_NET_SUPPORTING_WM_CHECK(WINDOW)"))


def _start_monitor(session: RealSession):
    """Start dbus-monitor; returns the wait until it monitors the bus."""
    with open(session.notify_log, "w") as log:
        session.start(["dbus-monitor", "--session", NOTIFY_MATCH], stdout=log, stderr=subprocess.STDOUT)
    return lambda: wait_for(lambda: b"member=NameLost" in session.notify_log.read_bytes())  # it became a monitor


def _start_notification_server(session: RealSession):
    """Start dunst (after dbus-monitor monitors, so every Notify call is logged); returns the wait until it
    owns the notification service."""
    session.start(["dunst"])
    return lambda: wait_for(lambda: _has_owner(session, "org.freedesktop.Notifications"))


def _start_pipewire(session: RealSession):
    """Start PipeWire; returns the wait until it listens."""
    session.start(["pipewire"])
    return lambda: wait_for(lambda: Path(session.env["XDG_RUNTIME_DIR"], "pipewire-0").is_socket())


def _start_microphone(session: RealSession):
    """Start WirePlumber and the virtual microphone (PipeWire listens); returns the wait until the microphone
    is the default source."""
    session.start(["wireplumber"])
    delay = [f"--delay={session.mic_delay_s}"] if session.mic_delay_s else []
    session.start(["pw-loopback", *delay,
                   f"--capture-props=media.class=Audio/Sink node.name={MIC_INPUT} audio.position=[MONO]",
                   f"--playback-props=media.class=Audio/Source node.name={MIC_SOURCE} audio.position=[MONO]"])
    return lambda: wait_for(lambda: f'node.name = "{MIC_SOURCE}"' in session.run("wpctl", "inspect",
                                                                                  "@DEFAULT_AUDIO_SOURCE@"))


def start_pulse(session: RealSession) -> str:
    """Start pipewire-pulse (PipeWire's PulseAudio server) in the session, so the real pactl works there;
    returns its PULSE_SERVER address. Not part of every session: votype itself does not use it."""
    native = Path(session.env["XDG_RUNTIME_DIR"], "pulse", "native")
    session.start(["pipewire-pulse"])
    wait_for(native.is_socket)
    return f"unix:{native}"


@contextmanager
def real_session(home: Path, mic_delay_s: float = 0.0):
    """Start a RealSession under `home` (a new directory); everything it started is stopped afterwards.
    `mic_delay_s`: the microphone delivers the sound that late, as on a loaded machine (pw-loopback --delay)."""
    session = RealSession(session_env(home), home / "notifications.log", mic_delay_s=mic_delay_s)
    try:
        _start_display(session)
        _start_bus(session)
        # The window manager, the notifications and the audio stack each need only the display and the bus:
        # they start together (each part still after what it needs), so the session is ready after the
        # slowest part instead of after all of them one by one (measured 2026-10-07: 0.30 s -> 0.14 s).
        window_manager = _start_window_manager(session)
        monitor = _start_monitor(session)
        pipewire = _start_pipewire(session)
        monitor()
        notification_server = _start_notification_server(session)
        pipewire()
        microphone = _start_microphone(session)
        for ready in (window_manager, notification_server, microphone):
            ready()
        yield session
    finally:
        for process in reversed(session.processes):
            stop_process_group(process)
        shutil.rmtree(session.env["XDG_RUNTIME_DIR"], ignore_errors=True)


@pytest.fixture
def real_desktop(tmp_path):
    """A RealSession for this test, under tmp_path/session; stopped afterwards."""
    with real_session(tmp_path / "session") as session:
        yield session
