"""Install test of a Candidate .deb, run INSIDE the gate container (see scripts/pre-release-check).

    cd /gate && python3 -m tests.gate.desktop_gate CANDIDATE_VERSION PRODUCTION_VERSION

Runs as the container's desktop user, who installs packages the way the user does: `sudo dpkg -i`.
Everything here is the container's own (systemd user manager, D-Bus, dconf, Xvfb + gnome-shell,
/tmp); the only shared things are the host audio sockets and the loopback ports of the three
services. In order:
  - Production as on the user's desktop: /gate/production.deb installed, its votype.service enabled
    and running, Super+R bound to `/usr/bin/votype toggle` in the user's custom0 keybinding;
  - upgrade: `sudo dpkg -i /gate/candidate.deb` -> the running daemon is a new process that reports
    the Candidate's version, and the user's hotkey is unchanged; lintian has no errors or warnings;
  - systemd: the packaged unit, status (root=~/.config/voice-input), the daemon reports that systemd runs it,
    restart (new MainPID);
  - tray: one item registered with GNOME Shell; (Midscene) its menu's Settings... opens the settings
    page in the user's default browser (Google Chrome);
  - hotkey + real microphone: a desktop notification on the user's own desktop asks them to pause
    their audio for about a minute, or to unmute the speaker if it is muted (the gate never unmutes
    it; tests/gate/host_notify.py relays it, a second one says when it is over); once the host
    speaker is unmuted and plays nothing for a few seconds (the microphone hears the room; it is
    measured again right before and after the fixture, RMS only), Super+R (xdotool -> gnome-shell ->
    gsd-media-keys -> votype toggle) starts a Recording, the fixture is played through the host
    speakers (its own paplay stream; the speaker is at 100% only meanwhile, then restored exactly,
    unless the user had to unmute it: then it plays at the user's volume),
    Super+R stops it, and the text appears in the focused Kitty window: 1 Polish call;
  - the settings page flow (tests/gui/settings-page.test.mjs) on the installed launcher;
  - error notification: primary ASR on an unused port -> errors.log + (Midscene) GNOME Shell shows it;
  - recorder failures with the real recorder: a private PipeWire in the container (pipewire, wireplumber,
    a pw-loopback virtual microphone that plays nothing) and a drop-in after 50-gate-host-pipewire.conf
    that points the daemon at it. A dead microphone (digital zero) -> nothing typed; the recorder's
    PipeWire server stops mid-Recording -> "Recording interrupted" with pw-record's own error, and what
    it recorded is processed (one Training data row); both: errors.log and a Votype notification sent
    to the session's notification daemon;
  - clipboard paste into GUI windows that are not Kitty, a GTK text box (tests/thin/paste_target.py)
    and Google Chrome: Super+R with the fixture played into the private virtual microphone and Polish
    off (no Polish call), the text must arrive in the window (regression: every paste into
    Chrome/Obsidian timed out on 2026-10-02);
  - `sudo dpkg -r votype` stops the daemon and removes the files, `sudo dpkg -P votype` removes the
    enable link; the user's config root is untouched by both;
  - fresh install on a desktop that never had votype: `sudo dpkg -i` enables and starts the daemon,
    which binds Super+R next to the user's own binding, and Super+R starts a Recording;
  - downgrade (rollback) to the Production .deb with `sudo dpkg -i`: the Production daemon runs (restarted
    by hand when that package has no maintainer scripts, as the README says), Settings and Training data
    are unchanged, and Super+R starts a Recording.
votype runs as the installed package (tests/votype_cmd.candidate_argv of "/": /usr/bin/votype); the daemon's
status reply is read with the socket protocol written down in tests/daemon_protocol.py.
Results (JSON, logs, screenshots): /tmp/gate-results, copied out by scripts/pre-release-check.
"""

import csv
import hashlib
import json
import math
import os
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import time
import wave
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from tests import daemon_protocol, settings_db, virtual_microphone
from tests.quota import is_quota_error
from tests.virtual_microphone import MIC_SOURCE, PLAY_TIMEOUT_S, loopback_argv, recorded_samples, recorder_output
from tests.votype_cmd import candidate_argv

RESULTS = Path("/tmp/gate-results")
# A writable copy of tests/ (the GUI scripts need node_modules next to them): tests/gui/votype.mjs
# finds the checkout two levels above itself and runs tests.drivers.setup_driver from there.
GUI_REPO = Path("/tmp/gate-repo")
GUI_DIR = GUI_REPO / "tests" / "gui"
GUI_MODULES = Path("/opt/gate-gui/node_modules")
FIXTURE = Path("/gate/fixture.wav")
PULSE_SERVER = "unix:/run/host-audio/pulse-native"
PROD_ROOT = Path.home() / ".config/voice-input"
# `votype status` of the Production .deb: releases before 2026-10-06 also print "channel=production".
PRODUCTION_STATUS_LINE = re.compile(rf"root={re.escape(str(PROD_ROOT))} (channel=production )?socket=@votype-")
CANDIDATE_DEB = "/gate/candidate.deb"
PRODUCTION_DEB = "/gate/production.deb"
UNIT_FILE = "/usr/lib/systemd/user/votype.service"
HOTKEY_COMMAND = "'/usr/bin/votype toggle'"
ENABLE_LINK = Path("/etc/systemd/user/graphical-session.target.wants/votype.service")
# Where the old Deploy script enabled it on the user's desktop (systemctl --user enable).
USER_ENABLE_LINK = Path.home() / ".config/systemd/user/graphical-session.target.wants/votype.service"
MEDIA_KEYS = "org.gnome.settings-daemon.plugins.media-keys"
CUSTOM_DIR = "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/"
USER_HOTKEY = f"{CUSTOM_DIR}custom0/"
VOTYPE_HOTKEY = f"{CUSTOM_DIR}votype/"  # the one the daemon adds (votype/hotkey.py)
INSTALLED_ROOT = Path("/")  # votype_cmd.candidate_argv of the installed package: /usr/bin/votype
PASTE_TARGET = Path("/gate/tests/thin/paste_target.py")
PASTE_TITLE = "gate-paste-target"
PASTE_OUT = Path("/tmp/gate-paste.txt")
# The recorder-failure and paste steps record from a private PipeWire: its socket directory (short, not
# /run/user/61003, where the user's own would be), and a drop-in that sorts after the image's
# 50-gate-host-pipewire.conf, so its PIPEWIRE_REMOTE wins.
PRIVATE_AUDIO = Path("/tmp/gate-mic")
PRIVATE_REMOTE = PRIVATE_AUDIO / "pipewire-0"
PRIVATE_DROPIN = Path.home() / ".config/systemd/user/votype.service.d/60-gate-private-mic.conf"
RECORDERS = ("pw-record", "arecord")
# pw-record's whole stderr (stripped; a regular expression that must match all of it) when its PipeWire
# server stops mid-Recording after a tone was played into the private microphone (recorder_died), by the
# libpipewire version pw-record links. Measured 2026-10-07 with private_pipewire() and votype's
# pw-record argv, the server stopped 0.5-5 s after the start with SIGTERM or SIGKILL, the same in 6 of 6
# runs each: 1.0.5 in the gate image (votype-gate:6e327fde6b1b, outside a gate run), 1.4.2 in the
# sandbox image (checked on every sandbox run by tests/blackbox/test_release_scripts.py). Only 1.4.2's
# node id varies (46 alone, 48 in the parallel suite). "seq" counts pw-record's messages: without the
# tone it is 37 (1.0.5) / 35 (1.4.2). pw-record keeps running, silent, when only the microphone node or
# the loopback goes away, so the server is what stops.
SERVER_GONE = {
    "1.0.5": r"remote error: id=0 seq:42 res:-32 \(Broken pipe\): connection error",
    "1.4.2": r"remote error: id=0 seq:40 res:-32 \(Broken pipe\): connection error\nstream node \d+ unconnected",
}
TONE = Path("/tmp/gate-tone.wav")  # what the recorder hears before it dies (the old stand-in wrote a tone too)
CHROME_PROFILE = Path("/tmp/gate-chrome")
# The page mirrors its textarea into the window title, which xdotool reads back.
CHROME_PAGE = ("data:text/html;charset=utf-8,<title>empty</title><textarea id=t autofocus "
               "oninput=\"document.title='GOT:'+this.value\" style='width:600px;height:200px'></textarea>"
               "<script>setInterval(()=>{if(!document.title.startsWith('GOT:'))document.title="
               "'FOCUS:'+(document.hasFocus()&&document.activeElement.id==='t')},100)</script>")
SESSION_NAMES = ("org.gnome.Shell", "org.kde.StatusNotifierWatcher", "org.gnome.SettingsDaemon.MediaKeys")
# How the tray check knows Votype's item, whatever registers it (libayatana's object path now, another
# path with a Rust SNI crate): its Title, or one of its icons (votype/resources/icons).
TRAY_TITLE = "Votype"
TRAY_ICONS = ("mic-idle", "mic-recording", "mic-processing", "mic-polishing")
KITTY_TITLE = "gate-target"
REPO = Path("/gate")
# What the user answers in `votype setup` (tests/drivers/setup_driver.py): the suggested services
# 8040 / 8050 / 8317 (forwarded into the container) and gpt-5.6-terra; no Phoneme service.
SETUP_ANSWERS = ("primary-asr=@enter", "secondary-asr=@enter", "polishing-endpoint=@enter",
                 "api-key-file=@enter", "polishing-model=gpt-5.6-terra", "phoneme-service=@clear")
VISION_BUDGET = int(os.environ.get("VOTYPE_GATE_VISION_BUDGET", "40"))
PLAY_VOLUME = os.environ.get("VOTYPE_GATE_PLAY_VOLUME", "65536")  # paplay stream volume: 65536 = 100%
PLAY_IDENTITY = "votype-gate-smoke"
FIXTURE_REF = os.environ.get("VOTYPE_GATE_FIXTURE_REF", "")  # what the fixture says
RESTORE_TIMEOUT_S = 2  # PipeWire applies a volume change a moment after pactl returns
# The microphone hears the whole room: anything else the host speaker plays drowns the fixture
# (2026-10-05 22:52: a video playing in the user's browser was typed instead, CER 0.98). Right before
# the fixture, the user is asked on their desktop to pause their audio (about a minute, user
# 2026-10-06), and the smoke waits until the speaker plays nothing for QUIET_STREAK captures in a row.
QUIET_RMS = 30
QUIET_STREAK = 2  # captures of about 1.5 s each
MUTED_POLL_S = 2  # how often a muted speaker is looked at again
HOST_EVENTS = Path("/gate-host")  # shared with the host's notification relay (tests/gate/host_notify.py)
PIPEWIRE_REMOTE = "/run/host-audio/pipewire-0"
CAPTURE_RATE = 16000
CAPTURE_FORMAT = ("--format=s16", f"--rate={CAPTURE_RATE}", "--channels=1")
CAPTURE_BYTES_PER_S = CAPTURE_RATE * 2  # s16 mono
# parecord of the speaker's monitor often delivered nothing within a second (2026-10-05), which
# read as silence; pw-record delivers at once, and a shorter capture is not a measurement.
MIN_CAPTURE_S = 1
QUIET_TIMEOUT_S = int(os.environ.get("VOTYPE_GATE_QUIET_TIMEOUT", "600"))
# Character error rate of the typed text against FIXTURE_REF. A clearly heard fixture types at
# 0.1-0.2; above this the microphone heard fragments or the room, not the fixture.
MAX_SMOKE_CER = 0.5
STARTUP_TIMEOUT_S = 60
PIPELINE_TIMEOUT_S = 120
# cer() ignores punctuation, so a Polish prompt or model that drops it would still pass the smoke.
CHINESE_PUNCTUATION = re.compile(r"[，。？！、；：]")


def copy_gui_scripts(repo: Path, dest: Path) -> Path:
    """Copy repo's tests/ to dest/tests and link the gate's node_modules into its gui/; returns that gui/."""
    ignore = shutil.ignore_patterns("node_modules", "midscene_run", "__pycache__")
    shutil.copytree(repo / "tests", dest / "tests", ignore=ignore)
    gui = dest / "tests" / "gui"
    (gui / "node_modules").symlink_to(GUI_MODULES)
    return gui


class Stop(Exception):
    """A required check failed or a quota limit was hit: skip the remaining steps."""


def run(*argv: str, check: bool = True, timeout: float = 60, **env: str) -> subprocess.CompletedProcess:
    return subprocess.run(list(argv), capture_output=True, text=True, check=check, timeout=timeout,
                          env={**os.environ, **env})


def wait(predicate, timeout_s: float, interval_s: float = 0.25) -> bool:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval_s)
    return False


def has_bus_name(name: str) -> bool:
    out = run("gdbus", "call", "--session", "--dest", "org.freedesktop.DBus", "--object-path",
              "/org/freedesktop/DBus", "--method", "org.freedesktop.DBus.NameHasOwner", name, check=False).stdout
    return "true" in out


def unit_prop_of(unit: str, name: str) -> str:
    return run("systemctl", "--user", "show", "-p", name, "--value", unit, check=False).stdout.strip()


def unit_prop(name: str) -> str:
    return unit_prop_of("votype.service", name)


def votype(*args: str, check: bool = False) -> subprocess.CompletedProcess:
    """The installed votype with these arguments."""
    return run(*candidate_argv(INSTALLED_ROOT, *args), check=check)


def votype_status() -> tuple[str, str]:
    out = votype("status").stdout
    daemon = re.search(r"^Daemon: (\S+)", out, re.M)
    return (out.splitlines()[0] if out else ""), (daemon.group(1) if daemon else "unknown")


def daemon_status_reply() -> dict:
    """The running daemon's raw status reply on the Production root's socket ({} when there is none)."""
    try:
        return daemon_protocol.send(PROD_ROOT, "status")
    except (OSError, ValueError):
        return {}


def daemon_version() -> str:
    """What `votype status` says about the code the running daemon loaded."""
    line = re.search(r"^Daemon version: (.*)$", votype("status").stdout, re.M)
    return line.group(1) if line else ""


def installed_version() -> str:
    return run("dpkg-query", "-W", "-f=${Status} ${Version}", "votype", check=False).stdout.strip()


def sudo_dpkg(*args: str) -> subprocess.CompletedProcess:
    """The user's command; its output is kept with the results."""
    result = run("sudo", "dpkg", *args, check=False, timeout=600)
    with open(RESULTS / "dpkg.log", "a", encoding="utf-8") as log:
        log.write(f"$ sudo dpkg {' '.join(args)}  (exit {result.returncode})\n{result.stdout}{result.stderr}\n")
    return result


def keybinding(path: str) -> tuple[str, ...]:
    schema = f"{MEDIA_KEYS}.custom-keybinding:{path}"
    return tuple(run("gsettings", "get", schema, key).stdout.strip() for key in ("name", "command", "binding"))


def keybinding_paths() -> str:
    return run("gsettings", "get", MEDIA_KEYS, "custom-keybindings").stdout.strip()


def users_own_keybinding(name: str, command: str, binding: str) -> None:
    """The user's custom0 keybinding, the only one in the list (gsettings values: quoted GVariant text)."""
    schema = f"{MEDIA_KEYS}.custom-keybinding:{USER_HOTKEY}"
    for key, value in (("name", name), ("command", command), ("binding", binding)):
        run("gsettings", "set", schema, key, value)
    run("gsettings", "set", MEDIA_KEYS, "custom-keybindings", f"['{USER_HOTKEY}']")


def tree_digest(root: Path) -> str:
    """Names and contents of every file under root: proves dpkg left the user's data alone."""
    digest = hashlib.sha256()
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        digest.update(str(path.relative_to(root)).encode() + b"\0" + path.read_bytes())
    return digest.hexdigest()


def settings_values() -> dict[str, str]:
    """`votype settings show` of the installed version as {key: value}, without its "(default)" marks."""
    out = votype("settings", "show").stdout
    return {key: value.removesuffix(" (default)") for key, value in re.findall(r"^(\S+) = (.*)$", out, re.M)}


def daemon_processes() -> list[str]:
    """Every votype daemon process, of any build ("/usr/bin/python3 -s -P -m votype daemon", "/usr/bin/votype daemon")."""
    return run("pgrep", "-af", "--", "votype daemon", check=False).stdout.splitlines()


def daemon_is(wanted: str, timeout_s: float) -> bool:
    return wait(lambda: votype_status()[1] == wanted, timeout_s, 0.2)


def recorders() -> list[str]:
    """Every recorder process (pw-record or arecord) in the container."""
    return run("pgrep", "-a", "-x", "|".join(RECORDERS), check=False).stdout.splitlines()


def process_table() -> dict[int, tuple[int, str]]:
    """{pid: (ppid, name)} of every process."""
    table = {}
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit():
            try:
                stat = (entry / "stat").read_text()
            except OSError:
                continue
            name, rest = stat[stat.index("(") + 1:stat.rindex(")")], stat[stat.rindex(")") + 2:].split()
            table[int(entry.name)] = (int(rest[1]), name)
    return table


def running(pid: int) -> bool:
    """Whether the process exists and has not exited (a zombie has exited, its parent has not reaped it yet)."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return False
    return stat[stat.rindex(")") + 2:].split()[0] != "Z"


def children_of(pid: int | str) -> list[str]:
    """"PID NAME" of every process whose parent is PID."""
    try:
        parent = int(pid)
    except ValueError:
        return []
    return [f"{child} {name}" for child, (ppid, name) in process_table().items() if ppid == parent and parent > 0]


def recorder_children(pid: int | str) -> list[int]:
    """The recorder processes (pw-record, arecord) PID started."""
    return [int(line.split()[0]) for line in children_of(pid) if line.split(maxsplit=1)[1] in RECORDERS]


def recorders_left(daemon_pid: int | str) -> list[str]:
    """Recorders anywhere, and any process the daemon (DAEMON_PID) started that is still there."""
    return recorders() + children_of(daemon_pid)


def paste_windows() -> list[str]:
    return run("xdotool", "search", "--name", f"^{PASTE_TITLE}$", check=False).stdout.split()


def process_env(pid: int | str, name: str) -> str:
    """NAME in the process's environment ("" when it is not set or the process is gone)."""
    try:
        environ = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
    except OSError:
        return ""
    prefix = f"{name}=".encode()
    return next((v[len(prefix):].decode() for v in environ if v.startswith(prefix)), "")


def daemon_env(name: str) -> str:
    """NAME in the running votype daemon's environment."""
    return process_env(unit_prop("MainPID"), name)


def restart_daemon() -> bool:
    """Reload the units (a drop-in changed) and restart votype; whether it is idle again."""
    run("systemctl", "--user", "daemon-reload")
    run("systemctl", "--user", "restart", "votype")
    return daemon_is("idle", 20)


@dataclass
class PrivateAudio:
    """A private PipeWire server (with WirePlumber and its own D-Bus) whose default source is a virtual
    microphone (pw-loopback) that hears only what play() plays into it: digital zero otherwise."""

    env: dict
    processes: list = field(default_factory=list)
    server: subprocess.Popen | None = None
    mic_delay_s: float = 0.0  # how long the virtual microphone holds the sound before it delivers it

    def start(self, *argv: str, **popen) -> subprocess.Popen:
        popen.setdefault("stdout", subprocess.DEVNULL)
        popen.setdefault("stderr", subprocess.DEVNULL)
        process = subprocess.Popen(list(argv), env=self.env, stdin=subprocess.DEVNULL, start_new_session=True,
                                   **popen)
        self.processes.append(process)
        return process

    def client(self, *argv: str, timeout: float = 30) -> subprocess.CompletedProcess:
        """Run a PipeWire client of this server (exactly this environment) to its end."""
        return subprocess.run(list(argv), env=self.env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              timeout=timeout, check=False)

    def default_source(self) -> str:
        found = re.search(r'node\.name = "([^"]*)"', self.client("wpctl", "inspect", "@DEFAULT_AUDIO_SOURCE@").stdout)
        return found.group(1) if found else ""

    def play(self, wav: Path, into: Path) -> None:
        """Play WAV into the microphone; returns once `into`, the WAV file a recorder is writing from it, holds
        the sound (virtual_microphone.play: pw-play ends before the microphone has delivered it)."""
        virtual_microphone.play(self.env, wav, into, timeout_s=PLAY_TIMEOUT_S + self.mic_delay_s)

    def play_to_recorder(self, wav: Path, recorder: int) -> None:
        """play() into the file that RECORDER (the PID of the daemon's pw-record or arecord) writes, once it
        streams from the microphone (a sound played before that would lose its start)."""
        output = recorder_output(recorder)
        if not wait(lambda: bool(recorded_samples(output)[0]), 10, 0.05):
            raise AssertionError(f"recorder {recorder} wrote no samples to {output} within 10 s")
        self.play(wav, into=output)

    def stop_server(self) -> None:
        """Stop the PipeWire server (SIGTERM): its clients lose their connection."""
        self.server.send_signal(signal.SIGTERM)

    def stop(self) -> None:
        for process in reversed(self.processes):
            if process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=10)


@contextmanager
def private_pipewire(mic_delay_s: float = 0.0):
    """Start a PrivateAudio (user units of PipeWire are masked in this image: plain processes); stop it after.
    `mic_delay_s`: its microphone delivers the sound that late, as on a loaded machine (pw-loopback --delay)."""
    shutil.rmtree(PRIVATE_AUDIO, ignore_errors=True)
    PRIVATE_AUDIO.mkdir(mode=0o700, parents=True)
    env = {key: value for key, value in os.environ.items() if key not in ("PIPEWIRE_REMOTE", "PULSE_SERVER")}
    env.update(PIPEWIRE_RUNTIME_DIR=str(PRIVATE_AUDIO), XDG_STATE_HOME=str(PRIVATE_AUDIO / "state"),
               DBUS_SESSION_BUS_ADDRESS=f"unix:path={PRIVATE_AUDIO / 'bus'}")
    audio = PrivateAudio(env, mic_delay_s=mic_delay_s)
    try:
        bus = audio.start("dbus-daemon", "--session", "--nofork", "--nopidfile",
                          f"--address={env['DBUS_SESSION_BUS_ADDRESS']}", "--print-address=1",
                          stdout=subprocess.PIPE, text=True)
        with bus.stdout:
            bus.stdout.readline()  # printed once it listens
        audio.server = audio.start("pipewire")
        wait(PRIVATE_REMOTE.is_socket, 10, 0.1)
        audio.start("wireplumber")
        audio.start(*loopback_argv(mic_delay_s))
        wait(lambda: audio.default_source() == MIC_SOURCE, 20, 0.2)
        yield audio
    finally:
        audio.stop()


@contextmanager
def notifications_sent():
    """Collect the Notify calls on the session bus (yields a callable returning the monitor's text)."""
    log = RESULTS / f"notify-{time.time_ns()}.log"
    with open(log, "w") as out:
        monitor = subprocess.Popen(["dbus-monitor", "--session",
                                    "type='method_call',interface='org.freedesktop.Notifications',member='Notify'"],
                                   stdout=out, stderr=subprocess.STDOUT)
    time.sleep(0.5)  # the monitor is subscribed before anything is sent
    try:
        yield lambda: text_of(log)
    finally:
        monitor.terminate()
        monitor.wait(timeout=5)


def text_of(path: Path) -> str:
    return path.read_text(encoding="utf-8") if path.exists() else ""


def training_rows() -> list[dict]:
    path = PROD_ROOT / "transcriptions.csv"
    if not path.exists():
        return []
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def pactl(*args: str) -> str:
    return run("pactl", *args, PULSE_SERVER=PULSE_SERVER).stdout.strip()


def sink_state() -> tuple[str, tuple[str, ...], str]:
    """(default sink, raw volume per channel, mute) of the host."""
    sink = pactl("get-default-sink")
    volumes = tuple(re.findall(r"(\d+) /\s*\d+%", pactl("get-sink-volume", sink)))
    return sink, volumes, pactl("get-sink-mute", sink).split()[-1]


@contextmanager
def speaker_at_full_volume(events: Path = HOST_EVENTS):
    """The default speaker at 100% while the fixture plays, then exactly the previous volume again,
    also on failure. The user decided this (voice_input-846.19 notes, "USER DECISION" 2026-10-02); it
    is the gate's only change to a host volume. Mute is never touched (user decision 2026-10-06: only
    the user unmutes the speaker; the 2026-10-02 decision also allowed unmuting).

    The state found is left in EVENTS as speaker-before, and speaker-restored once it is back: if
    the container dies in between, scripts/pre-release-check restores that state, and only then.
    Yields {"before": state}; on exit it also holds "restored", the state read back after the restore."""
    before = sink_state()
    sink, volumes, mute = before
    (events / "speaker-before").write_text(f"{sink}\t{' '.join(volumes)}\t{mute}\n")
    speaker = {"before": before}
    try:
        pactl("set-sink-volume", sink, "100%")
        yield speaker
    finally:
        pactl("set-sink-volume", sink, *volumes)
        wait(lambda: sink_state() == before, RESTORE_TIMEOUT_S, 0.1)
        speaker["restored"] = sink_state()
        if speaker["restored"] == before:
            (events / "speaker-restored").touch()


def pcm_rms(pcm: bytes) -> int:
    """RMS of 16-bit little-endian mono samples (a trailing odd byte is ignored)."""
    samples = struct.unpack(f"<{len(pcm) // 2}h", pcm[:len(pcm) // 2 * 2])
    return round(math.sqrt(sum(s * s for s in samples) / max(1, len(samples))))


def is_silent(pcm: bytes) -> bool:
    """At least MIN_CAPTURE_S of (nearly) digital zero. A capture that delivered less proves nothing."""
    return len(pcm) >= MIN_CAPTURE_S * CAPTURE_BYTES_PER_S and pcm_rms(pcm) <= QUIET_RMS


def other_streams() -> list[str]:
    """The applications with a playback stream on the host, other than the gate's own."""
    apps = re.findall(r'application\.name = "([^"]*)"', pactl("list", "sink-inputs"))
    return sorted(set(apps) - {PLAY_IDENTITY})


def speaker_sound() -> bytes:
    """A bit more than MIN_CAPTURE_S of what the host's default speaker plays (the mix of all its
    streams). The sound stays in this process; only its length and RMS are reported."""
    sink = pactl("get-default-sink")
    return subprocess.run(["timeout", str(MIN_CAPTURE_S + 0.5), "pw-record", "--target", sink,
                           "-P", "stream.capture.sink=true", *CAPTURE_FORMAT, "-"],
                          capture_output=True, timeout=30,
                          env={**os.environ, "PIPEWIRE_REMOTE": PIPEWIRE_REMOTE}).stdout


def speaker_muted() -> bool:
    return sink_state()[2] == "yes"


def wait_for_speaker(measure: Callable[[], bytes], is_muted: Callable[[], bool], timeout_s: float,
                     streak: int = QUIET_STREAK, muted_poll_s: float = MUTED_POLL_S) -> tuple[bool, bool, bytes]:
    """Wait until the speaker is not muted and STREAK captures of it in a row are silent:
    (True, False, last capture). After timeout_s: (False, whether it is still muted, last capture).
    Only the user unmutes it (decision 2026-10-06): this only looks."""
    deadline = time.monotonic() + timeout_s
    silent_in_a_row, sound, was = 0, b"", "silent"
    while True:
        muted = is_muted()
        if muted:
            silent_in_a_row, now = 0, "muted"
            time.sleep(muted_poll_s)
        else:
            sound = measure()
            silent_in_a_row = silent_in_a_row + 1 if is_silent(sound) else 0
            if silent_in_a_row >= streak:
                return True, False, sound
            now = "silent" if silent_in_a_row else "loud"
        if now != was:  # one line per change, not one per capture
            print(f"waiting for the host speaker before the smoke: {now}"
                  + (f", {len(sound)} bytes, RMS {pcm_rms(sound)}" if now == "loud" else ""), flush=True)
            was = now
        if time.monotonic() >= deadline:
            return False, muted, sound


@contextmanager
def speaker_as_set():
    """The speaker exactly as the user set it: nothing is changed, nothing is left to restore.
    Yields {"before": state}; on exit it also holds "restored", the state read back then."""
    speaker = {"before": sink_state()}
    try:
        yield speaker
    finally:
        speaker["restored"] = sink_state()


def fixture_volume(muted_when_needed: bool, events: Path = HOST_EVENTS):
    """The volume the fixture plays at. A speaker that was muted when the smoke needed it was
    unmuted by the user for it: their volume, untouched (decision 2026-10-06). Otherwise 100%, then
    restored exactly (decision 2026-10-02)."""
    return speaker_as_set() if muted_when_needed else speaker_at_full_volume(events)


def tell_host(event: str, directory: Path = HOST_EVENTS) -> None:
    """Ask the host's relay to show EVENT's desktop notification (once per event)."""
    (directory / event).touch()


def cer(ref: str, out: str) -> float:
    """Character error rate, ignoring whitespace, punctuation and case (1.0 when ref is empty)."""
    a, b = (re.sub(r"[\s\W_]+", "", text.lower()) for text in (ref, out))
    if not a:
        return 1.0
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1] / len(a)


def write_tone(path: Path, seconds: float = 1.0, hz: float = 440.0, amplitude: int = 3000) -> Path:
    """A 16 kHz mono 16-bit WAV of a sine tone."""
    frames = int(seconds * CAPTURE_RATE)
    samples = (round(amplitude * math.sin(2 * math.pi * hz * i / CAPTURE_RATE)) for i in range(frames))
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(CAPTURE_RATE)
        wav.writeframes(struct.pack(f"<{frames}h", *samples))
    return path


def pipewire_version() -> str:
    """The libpipewire version pw-record links ("" when unknown)."""
    found = re.search(r"^Linked with libpipewire (\S+)$", run("pw-record", "--version", check=False).stdout, re.M)
    return found.group(1) if found else ""


def interrupted_message(recorder_stderr: str) -> re.Pattern:
    """What votype reports when pw-record died mid-Recording and the Recording holds audio; RECORDER_STDERR
    is a SERVER_GONE pattern."""
    return re.compile(re.escape("Recording interrupted: pw-record stopped while recording (exit code 1): ")
                      + recorder_stderr + re.escape(". Typing what was recorded."))


def wav_rms(path: Path) -> int | None:
    """RMS of a 16-bit WAV (how loud the microphone heard the fixture), None if unreadable."""
    try:
        with wave.open(str(path)) as w:
            frames = w.readframes(w.getnframes())
    except (OSError, wave.Error):
        return None
    return pcm_rms(frames)


def store_primary_asr(url: str) -> str:
    """Write the primary ASR URL straight into the Production settings.db; returns the old one."""
    old = (settings_db.read_rows(PROD_ROOT) or {})[settings_db.PRIMARY_ASR]
    settings_db.update_rows(PROD_ROOT, {settings_db.PRIMARY_ASR: url})
    return old


def tray_items() -> list[str]:
    """Every item registered with the session's StatusNotifierWatcher ("BUSNAME[/PATH]"), of any application."""
    out = run("gdbus", "call", "--session", "--dest", "org.kde.StatusNotifierWatcher", "--object-path",
              "/StatusNotifierWatcher", "--method", "org.freedesktop.DBus.Properties.Get",
              "org.kde.StatusNotifierWatcher", "RegisteredStatusNotifierItems", check=False).stdout
    return re.findall(r"'([^']+)'", out)


def tray_item_address(item: str) -> tuple[str, str]:
    """(bus name, object path) of a registered item: "BUSNAME/PATH", or a bare bus name serving the
    default path /StatusNotifierItem."""
    bus_name, slash, path = item.partition("/")
    return bus_name, f"/{path}" if slash else "/StatusNotifierItem"


def tray_item_texts(item: str) -> dict[str, str]:
    """The string properties of a registered item ({} when it does not answer: gone, or not an item)."""
    bus_name, path = tray_item_address(item)
    out = run("gdbus", "call", "--session", "--dest", bus_name, "--object-path", path, "--method",
              "org.freedesktop.DBus.Properties.GetAll", "org.kde.StatusNotifierItem", check=False, timeout=10).stdout
    return dict(re.findall(r"'(\w+)': <'((?:[^'\\]|\\.)*)'>", out))


def is_votype_item(texts: dict[str, str]) -> bool:
    """Votype's item, of any build: its Title or its IconName says so. An item that does not answer counts
    too: it may be a Votype item left behind by an earlier daemon."""
    return not texts or texts.get("Title") == TRAY_TITLE or texts.get("IconName") in TRAY_ICONS


def bus_name_pid(name: str) -> str:
    """PID of the process owning NAME on the session bus ("" when unknown)."""
    out = run("gdbus", "call", "--session", "--dest", "org.freedesktop.DBus", "--object-path", "/org/freedesktop/DBus",
              "--method", "org.freedesktop.DBus.GetConnectionUnixProcessID", name, check=False).stdout
    found = re.search(r"uint32 (\d+)", out)
    return found.group(1) if found else ""


def votype_tray_items() -> dict[str, dict[str, str]]:
    """{item: its string properties} of every registered item that is (or may be) Votype's."""
    found = {item: tray_item_texts(item) for item in tray_items()}
    return {item: texts for item, texts in found.items() if is_votype_item(texts)}


def unused_port_url() -> str:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{probe.getsockname()[1]}/v1"


class Gate:
    def __init__(self, version: str, production_version: str) -> None:
        self.version = version
        self.production_version = production_version
        self.results: dict[str, tuple[bool, str]] = {}
        self.vision_calls = 0
        self.kitty_socket = ""
        self.speaker: dict = {}
        self.other_sound: dict[str, bytes] = {}  # what the speaker played around the fixture

    def check(self, name: str, ok: bool, detail: str = "", required: bool = False) -> None:
        self.results[name] = (bool(ok), str(detail)[:300])
        print(f"{'PASS' if ok else 'FAIL'}  {name}: {str(detail)[:200]}", flush=True)
        if required and not ok:
            raise Stop(name)

    def screenshot(self, name: str) -> None:
        run("import", "-window", "root", str(RESULTS / "shots" / f"{name}.png"), check=False)

    def midscene(self, name: str, *argv: str, **env: str) -> tuple[bool, str]:
        left = VISION_BUDGET - self.vision_calls
        if left <= 0:
            raise Stop("Midscene vision call budget spent")
        result = subprocess.run(["node", *argv], cwd=GUI_DIR, capture_output=True, text=True, timeout=900,
                                env={**os.environ, "VOTYPE_GUI_MODEL_BUDGET": str(left),
                                     "VOTYPE_GATE_SHOTS": str(RESULTS / "shots"),
                                     "MIDSCENE_RUN_DIR": str(RESULTS / "midscene"), **env})
        output = result.stdout + result.stderr
        (RESULTS / f"midscene-{name}.log").write_text(output)
        calls = re.findall(r"model calls: (\d+)", output)
        self.vision_calls += int(calls[-1]) if calls else 0
        if "quota guard" in output:
            raise Stop(f"Midscene stopped by the model quota guard during {name}")
        return result.returncode == 0, output

    # --- steps ----------------------------------------------------------------------------------

    def desktop(self) -> None:
        run("systemctl", "--user", "start", "gate-desktop.target")
        up = wait(lambda: all(has_bus_name(name) for name in SESSION_NAMES), STARTUP_TIMEOUT_S, 0.5)
        self.check("virtual_gnome_session_up", up, ", ".join(SESSION_NAMES), required=True)
        time.sleep(2)
        run("xdotool", "key", "Escape")  # gnome-shell starts in the overview

    def install_production(self) -> None:
        """The user's desktop before the upgrade: the old Deploy script installed Production, enabled
        and restarted its unit in the user's systemd config, and pointed custom0 (Super+R) at it."""
        users_own_keybinding("'voice input'", "'/usr/bin/votype toggle'", "'<Super>r'")
        installed = sudo_dpkg("-i", PRODUCTION_DEB)
        run("systemctl", "--user", "daemon-reload", check=False)
        run("systemctl", "--user", "enable", "votype", check=False)
        run("systemctl", "--user", "restart", "votype", check=False)
        idle = daemon_is("idle", 20)
        self.check("production_installed_and_running",
                   installed.returncode == 0 and installed_version() == f"install ok installed {self.production_version}"
                   and idle and USER_ENABLE_LINK.is_symlink(), f"{installed_version()} idle={idle}", required=True)

    def upgrade(self) -> None:
        """`sudo dpkg -i` of the Candidate over the running Production, exactly as the user upgrades."""
        pid, hotkeys = unit_prop("MainPID"), (keybinding_paths(), keybinding(USER_HOTKEY))
        upgraded = sudo_dpkg("-i", CANDIDATE_DEB)
        self.check("sudo_dpkg_i_upgrades_production",
                   upgraded.returncode == 0 and installed_version() == f"install ok installed {self.version}",
                   f"{installed_version()} {(upgraded.stdout + upgraded.stderr)[-200:]}", required=True)
        installed = run("dpkg-query", "-W", "-f=${Version}", "votype", check=False).stdout
        self.check("apt_installed_candidate_version", installed == self.version, installed, required=True)
        self.check("packaged_user_unit_present", Path(UNIT_FILE).is_file(), UNIT_FILE, required=True)
        restarted = wait(lambda: unit_prop("MainPID") not in ("", "0", pid), 20) and daemon_is("idle", 20)
        self.check("upgrade_restarted_the_running_daemon", restarted, f"MainPID {pid} -> {unit_prop('MainPID')}")
        self.check("running_daemon_reports_candidate_version", daemon_version() == self.version,
                   f"Daemon version: {daemon_version()!r}, Candidate {self.version}", required=True)
        self.check("upgrade_kept_users_hotkey", (keybinding_paths(), keybinding(USER_HOTKEY)) == hotkeys,
                   f"{keybinding_paths()} {keybinding(USER_HOTKEY)}", required=True)
        _name, hotkey, binding = keybinding(USER_HOTKEY)
        self.check("hotkey_custom0_is_installed_toggle", hotkey == HOTKEY_COMMAND and binding == "'<Super>r'",
                   f"{binding} -> {hotkey}", required=True)

    def lintian(self) -> None:
        result = run("lintian", "--fail-on", "error,warning", CANDIDATE_DEB, check=False, timeout=600)
        self.check("lintian_no_errors_or_warnings", result.returncode == 0, (result.stdout + result.stderr).strip())

    def systemd_start_restart(self) -> None:
        started = run("systemctl", "--user", "start", "votype", check=False)
        idle = daemon_is("idle", 20)
        first, daemon = votype_status()
        self.check("systemd_start_packaged_unit", started.returncode == 0 and unit_prop("FragmentPath") == UNIT_FILE
                   and unit_prop("ActiveState") == "active", f"{unit_prop('FragmentPath')} {unit_prop('ActiveState')}",
                   required=True)
        self.check("status_production_root_idle",
                   idle and first.startswith(f"root={PROD_ROOT} socket=@votype-"), f"{first} / {daemon}",
                   required=True)
        reply = daemon_status_reply()
        self.check("daemon_reports_systemd_runs_it", reply.get("systemd_managed") is True and "channel" not in reply,
                   str(reply))
        pid = unit_prop("MainPID")
        run("systemctl", "--user", "restart", "votype")
        idle = daemon_is("idle", 20)
        new_pid = unit_prop("MainPID")
        self.check("systemd_restart_new_pid_idle", idle and new_pid not in ("", "0", pid),
                   f"MainPID {pid} -> {new_pid}", required=True)

    def setup(self) -> None:
        """A fresh install has no Settings: run `votype setup` like the user, through a pty."""
        answers = [arg for answer in SETUP_ANSWERS for arg in ("--answer", answer)]
        result = subprocess.run(
            [sys.executable, "-m", "tests.drivers.setup_driver", "--votype", "/usr/bin/votype",
             "--root", str(PROD_ROOT), *answers],
            cwd=REPO, capture_output=True, text=True, timeout=300)
        (RESULTS / "setup.log").write_text(result.stdout + result.stderr)
        shown = votype("settings", "show").stdout
        self.check("setup_driver_fills_settings",
                   result.returncode == 0 and "polishing-model = gpt-5.6-terra" in shown
                   and "primary-asr = http://127.0.0.1:8040/v1" in shown, shown.replace("\n", "; ")[:300],
                   required=True)

    def tray(self) -> None:
        # The restarted daemon's old item goes away asynchronously.
        wait(lambda: len(votype_tray_items()) == 1, 20, 0.5)
        time.sleep(2)
        self.screenshot("desktop")
        ours, main_pid = votype_tray_items(), unit_prop("MainPID")
        owners = {item: bus_name_pid(tray_item_address(item)[0]) for item in ours}
        titles = [texts.get("Title") for texts in ours.values()]
        self.check("tray_one_item_registered_with_gnome_shell",
                   len(ours) == 1 and titles == [TRAY_TITLE] and list(owners.values()) == [main_pid],
                   f"Votype items {ours} owned by PIDs {owners}, daemon MainPID {main_pid}; "
                   f"all registered items {tray_items()}")
        ok, output = self.midscene("tray-page", "desktop-session.mjs", "tray-page")
        self.check("tray_menu_settings_opens_settings_page", ok, "Midscene: Settings... opens the page in a browser")
        # The user's browser (the default profile) is the only Chrome running now; close it, so the
        # settings page flow finds only its own window.
        run("pkill", "-x", "chrome", check=False)
        wait(lambda: not run("pgrep", "-x", "chrome", check=False).stdout, 20)

    def kitty(self) -> None:
        # The Candidate types into the focused Kitty through /tmp/kitty-socket-<pid>: the container's own /tmp.
        run("systemd-run", "--user", "--unit", "gate-kitty", "--", "kitty", "--title", KITTY_TITLE,
            "-o", "allow_remote_control=yes", "-o", "listen_on=unix:/tmp/kitty-socket-{kitty_pid}",
            "-o", "confirm_os_window_close=0", "cat")
        pid = ""
        if wait(lambda: unit_prop_of("gate-kitty", "MainPID") not in ("", "0"), 20):
            pid = unit_prop_of("gate-kitty", "MainPID")
        sock = Path(f"/tmp/kitty-socket-{pid}")
        self.check("kitty_target_window_ready", bool(pid) and wait(sock.is_socket, 20), sock, required=True)
        self.kitty_socket = f"unix:{sock}"

    def focus_kitty(self) -> bool:
        run("xdotool", "search", "--name", f"^{KITTY_TITLE}$", "windowactivate", "--sync", check=False)
        return run("xdotool", "getactivewindow", "getwindowname", check=False).stdout.strip() == KITTY_TITLE

    def kitty_text_after(self, marker: str) -> str:
        text = run("kitty", "@", "--to", self.kitty_socket, "get-text", "--extent", "all").stdout
        return "".join(text.rsplit(marker, 1)[-1].split()) if marker in text else ""

    def hotkey_recording(self, marker: str, play: bool, muted_when_needed: bool = False,
                         while_recording: Callable[[], None] | None = None) -> dict:
        """Super+R, optionally the fixture through the host speakers (fixture_volume), Super+R; wait for idle.
        WHILE_RECORDING runs once the daemon records (before the fixture)."""
        self.check(f"focused_kitty_{marker}", self.focus_kitty(), KITTY_TITLE, required=True)
        run("kitty", "@", "--to", self.kitty_socket, "send-text", "--", f"\n{marker}\n")
        errors_before, rows_before = len(text_of(PROD_ROOT / "errors.log")), len(training_rows())
        run("xdotool", "key", "super+r")
        recording = daemon_is("recording", 10)
        recorder = recorders()
        time.sleep(0.5)
        if while_recording is not None:
            while_recording()
        if play:
            with fixture_volume(muted_when_needed) as speaker:
                self.speaker = speaker
                # The microphone hears whatever else the speaker plays, and the user may start a video
                # at any time: the speaker is measured again right before and right after the fixture.
                self.other_sound = {"before the fixture": speaker_sound()}
                # Its own stream identity: the host's WirePlumber remembers stream volumes per
                # application, so this stream can never change how the user's own paplay sounds.
                run("paplay", f"--volume={PLAY_VOLUME}", f"--property=application.name={PLAY_IDENTITY}",
                    f"--property=media.name={PLAY_IDENTITY}", str(FIXTURE), timeout=120, PULSE_SERVER=PULSE_SERVER)
                self.other_sound["after the fixture"] = speaker_sound()
            tell_host("speaker-done")
        time.sleep(1.0)
        run("xdotool", "key", "super+r")
        idle = daemon_is("idle", PIPELINE_TIMEOUT_S)
        time.sleep(0.5)
        errors = text_of(PROD_ROOT / "errors.log")[errors_before:].strip()
        if is_quota_error(errors):
            raise Stop(f"Polishing endpoint quota: {errors[:200]}")
        return {"recording": recording, "recorder": recorder, "idle": idle, "errors": errors,
                "rows": training_rows()[rows_before:], "typed": self.kitty_text_after(marker),
                "orphans": recorders()}

    def speaker_ready_for_smoke(self, muted_when_needed: bool) -> bool:
        """Wait until the host speaker is unmuted (by the user) and plays nothing for a few seconds;
        False after QUIET_TIMEOUT_S."""
        started = time.monotonic()
        ready, muted, sound = wait_for_speaker(speaker_sound, speaker_muted, QUIET_TIMEOUT_S)
        asked = "unmute the speaker" if muted_when_needed else "pause audio"
        if ready:
            detail = f"{'unmuted by the user and ' if muted_when_needed else ''}silent after {time.monotonic() - started:.0f} s"
        elif muted:
            detail = (f"the default speaker was still muted {QUIET_TIMEOUT_S} s after the desktop notification "
                      f"asked to {asked}; the gate never unmutes it, and the fixture was not played")
        else:
            detail = (f"the host speaker still played sound {QUIET_TIMEOUT_S} s after the desktop notification "
                      f"asked to {asked} ({len(sound)} bytes, RMS {pcm_rms(sound)}, max {QUIET_RMS}; "
                      f"playback streams: {other_streams()}); the fixture was not played")
        self.check("host_speaker_silent_before_smoke", ready, detail)
        return ready

    def real_mic_smoke(self) -> None:
        muted_when_needed = speaker_muted()
        tell_host("speaker-muted" if muted_when_needed else "speaker-needed")
        try:
            if not self.speaker_ready_for_smoke(muted_when_needed):
                return  # muted, or the fixture would be typed together with the other sound
            r = self.hotkey_recording("<<GATE-SMOKE>>", play=True, muted_when_needed=muted_when_needed)
        finally:
            tell_host("speaker-done")  # once, normally right after the fixture (hotkey_recording)
        self.check("hotkey_super_r_starts_recording", r["recording"] and len(r["recorder"]) == 1, r["recorder"])
        self.check("hotkey_super_r_stops_back_to_idle_no_orphan", r["idle"] and not r["orphans"], r["orphans"])
        row = r["rows"][-1] if r["rows"] else {}
        self.check("speaker_silent_around_the_fixture",
                   len(self.other_sound) == 2 and all(is_silent(pcm) for pcm in self.other_sound.values()),
                   ", ".join(f"{when}: {len(pcm)} bytes, RMS {pcm_rms(pcm)}" for when, pcm in self.other_sound.items())
                   + f" (max {QUIET_RMS}); playback streams: {other_streams()}")
        before, restored, now = self.speaker.get("before"), self.speaker.get("restored"), sink_state()
        self.check("speaker_restored_after_smoke", before is not None and before == restored == now,
                   f"before {before}; read back after the restore {restored}; at the end of the smoke {now}")
        error_rate = cer(FIXTURE_REF, r["typed"])
        self.check("real_mic_fixture_text_typed_into_kitty", bool(FIXTURE_REF) and error_rate <= MAX_SMOKE_CER,
                   f"CER={error_rate:.2f} (max {MAX_SMOKE_CER}) typed={r['typed'][:100]!r} "
                   f"recording RMS={wav_rms(Path(row.get('audio_path', '')))}")
        self.check("real_mic_typed_text_has_chinese_punctuation", bool(CHINESE_PUNCTUATION.search(r["typed"])),
                   f"typed={r['typed'][:100]!r}")
        self.check("training_row_matches_typed_text",
                   len(r["rows"]) == 1 and "".join(row.get("polished", "").split()) == r["typed"],
                   f"polished={row.get('polished', '')[:80]!r}")
        self.check("no_failure_reported", not r["errors"], r["errors"][:160])

    def error_notification(self) -> None:
        # Stored directly: `votype settings set` refuses a primary ASR service that fails its check.
        good = store_primary_asr(unused_port_url())
        try:
            with notifications_sent() as sent:
                r = self.hotkey_recording("<<GATE-FAIL>>", play=False)
                wait(lambda: "primary ASR service failed" in sent(), 5)
                notified = sent()
        finally:
            store_primary_asr(good)
        self.check("primary_down_logged_nothing_typed",
                   r["idle"] and "primary ASR service failed" in r["errors"] and not r["typed"], r["errors"][:160])
        self.check("error_notification_sent_as_votype",
                   '"Votype"' in notified and "primary ASR service failed" in notified, notified[-300:])
        ok, _ = self.midscene("notification", "desktop-session.mjs", "notification")
        self.check("error_notification_shown_by_gnome_shell", ok, "Midscene aiAssert")

    @contextmanager
    def private_microphone(self, step: str):
        """The daemon restarted to record from a PrivateAudio (a drop-in after 50-gate-host-pipewire.conf);
        afterwards the drop-in is gone and the daemon records from the host's PipeWire again."""
        with private_pipewire() as audio:
            source = audio.default_source()
            self.check(f"{step}_private_microphone_ready", source == MIC_SOURCE,
                       f"default source of the private PipeWire: {source!r}", required=True)
            PRIVATE_DROPIN.parent.mkdir(parents=True, exist_ok=True)
            PRIVATE_DROPIN.write_text(f"[Service]\nEnvironment=PIPEWIRE_REMOTE={PRIVATE_REMOTE}\n")
            try:
                idle = restart_daemon()
                remote = daemon_env("PIPEWIRE_REMOTE")
                self.check(f"{step}_daemon_records_private_pipewire", idle and remote == str(PRIVATE_REMOTE),
                           f"idle={idle}, daemon PIPEWIRE_REMOTE={remote!r}", required=True)
                yield audio
            finally:
                PRIVATE_DROPIN.unlink(missing_ok=True)
                restart_daemon()
        idle, remote = daemon_is("idle", 20), daemon_env("PIPEWIRE_REMOTE")
        self.check(f"{step}_daemon_back_on_host_pipewire", idle and remote == PIPEWIRE_REMOTE,
                   f"idle={idle}, daemon PIPEWIRE_REMOTE={remote!r}", required=True)

    def private_mic_recording(self, step: str, marker: str,
                              fault: Callable[[PrivateAudio, list[int]], None] | None = None) -> tuple[dict, str]:
        """Super+R twice on the silent private microphone; FAULT(audio, recorder PIDs) runs while recording.
        The daemon must record with exactly one real recorder, connected to the private PipeWire."""
        with self.private_microphone(step) as audio, notifications_sent() as sent:
            def while_recording() -> None:
                found = recorder_children(unit_prop("MainPID"))
                remotes = [process_env(pid, "PIPEWIRE_REMOTE") for pid in found]
                self.check(f"{step}_one_recorder_on_private_pipewire",
                           len(found) == 1 and remotes == [str(PRIVATE_REMOTE)],
                           f"recorders started by the daemon {found}, their PIPEWIRE_REMOTE {remotes}", required=True)
                if fault is not None:
                    fault(audio, found)

            r = self.hotkey_recording(marker, play=False, while_recording=while_recording)
            wait(lambda: '"Votype"' in sent(), 5)
            notified = sent()
        r["orphans"] = r["orphans"] + recorders()
        return r, notified

    def dead_microphone(self) -> None:
        r, notified = self.private_mic_recording("dead_mic", "<<GATE-NO-SIGNAL>>")
        message = "Microphone delivered no signal"
        row = r["rows"][-1] if r["rows"] else {}
        self.check("dead_mic_reported_nothing_typed",
                   r["idle"] and message in r["errors"] and not r["typed"] and not r["orphans"],
                   f"{r['errors'][:160]} typed={r['typed'][:40]!r} orphans={r['orphans']}")
        self.check("dead_mic_training_row_no_signal", row.get("failed_step") == "no_signal", row.get("failed_step"))
        self.check("dead_mic_notification_sent", message in notified and '"Votype"' in notified, notified[-300:])

    def recorder_died(self) -> None:
        version = pipewire_version()
        reason = SERVER_GONE.get(version)
        self.check("recorder_died_stderr_measured_for_this_pipewire", reason is not None,
                   f"pw-record links libpipewire {version!r}; SERVER_GONE is measured for {sorted(SERVER_GONE)}")
        if reason is None:
            return
        tone = write_tone(TONE)

        def server_stops(audio: PrivateAudio, found: list[int]) -> None:
            audio.play_to_recorder(tone, found[0])  # the Recording holds sound when its recorder dies
            audio.stop_server()
            wait(lambda: not any(running(pid) for pid in found), 10, 0.1)  # it exits; the daemon reaps it later

        r, notified = self.private_mic_recording("recorder_died", "<<GATE-RECORDER-DIED>>", server_stops)
        message = interrupted_message(reason)
        row = r["rows"][-1] if r["rows"] else {}
        # Decision 8a (approved 2026-10-05): what was recorded is transcribed as usual, so the Recording
        # gets its Training data row; what it types depends on the ASR services, so it is not checked.
        self.check("recorder_death_reported_with_its_stderr",
                   r["idle"] and message.search(r["errors"]) is not None and not r["orphans"] and len(r["rows"]) == 1
                   and row.get("failed_step") != "no_signal",
                   f"want {message.pattern!r}; got {r['errors'][:240]!r} typed={r['typed'][:40]!r} "
                   f"rows={len(r['rows'])} failed_step={row.get('failed_step')!r} orphans={r['orphans']}")
        self.check("recorder_death_notification_sent",
                   re.search(reason, notified) is not None and '"Votype"' in notified, notified[-300:])

    def paste_by_hotkey(self, step: str, focus_check: str, focus) -> dict:
        """Super+R twice into the window FOCUS activates, with Polish off and the fixture played into the
        private microphone: the text goes through SenseVoice and the clipboard (Ctrl+V), no Polish call."""
        polish = re.search(r"^polish = (\w+)", votype("settings", "show", check=True).stdout, re.M)
        votype("settings", "set", "polish", "off", check=True)
        try:
            with self.private_microphone(step) as audio:
                focused, detail = focus()
                self.check(focus_check, focused, detail, required=True)
                errors_before, rows_before = len(text_of(PROD_ROOT / "errors.log")), len(training_rows())
                run("xdotool", "key", "super+r")
                recording = daemon_is("recording", 10)
                found = recorder_children(unit_prop("MainPID"))
                self.check(f"{step}_one_recorder_on_private_pipewire", len(found) == 1,
                           f"recorders started by the daemon {found}", required=True)
                audio.play_to_recorder(FIXTURE, found[0])
                run("xdotool", "key", "super+r")
                idle = daemon_is("idle", PIPELINE_TIMEOUT_S)
                time.sleep(1.0)
                errors = text_of(PROD_ROOT / "errors.log")[errors_before:].strip()
        finally:
            votype("settings", "set", "polish", polish.group(1) if polish else "on", check=True)
        return {"recording": recording, "idle": idle, "errors": errors, "rows": training_rows()[rows_before:]}

    def gui_paste(self) -> None:
        """A GTK text box: the text arrives through the clipboard and Ctrl+V."""
        run("systemd-run", "--user", "--unit", "gate-paste-target", "--",
            "python3", str(PASTE_TARGET), PASTE_TITLE, str(PASTE_OUT))
        found = wait(lambda: bool(paste_windows()), 20)
        window = paste_windows()
        self.check("gui_paste_target_window_ready", found and bool(window), window, required=True)

        def focus() -> tuple[bool, str]:
            run("xdotool", "windowactivate", "--sync", window[0], check=False)
            focused = run("xdotool", "getactivewindow", "getwindowname", check=False).stdout.strip()
            return focused == PASTE_TITLE, focused

        try:
            r = self.paste_by_hotkey("gui_paste", "focused_gui_paste_target", focus)
        finally:
            run("systemctl", "--user", "stop", "gate-paste-target", check=False)
        typed = text_of(PASTE_OUT)
        error_rate = cer(FIXTURE_REF, typed)
        self.check("gui_window_receives_pasted_text",
                   r["recording"] and r["idle"] and not r["errors"] and error_rate <= MAX_SMOKE_CER,
                   f"CER={error_rate:.2f} typed={typed[:80]!r} errors={r['errors'][:160]!r}")

    def chrome_paste(self) -> None:
        """Google Chrome, where dictation failed on 2026-10-02: the textarea must hold exactly the
        text Votype typed (its training row), not a stale clipboard or a part of it."""
        # --simulate-outdated-no-au: a fresh profile otherwise shows a "can't update" bubble that takes the focus.
        run("systemd-run", "--user", "--unit", "gate-chrome", "--", "google-chrome",
            f"--user-data-dir={CHROME_PROFILE}", "--no-first-run", "--no-default-browser-check", "--disable-gpu",
            "--disable-dev-shm-usage", "--password-store=basic", "--disable-features=Translate",
            "--simulate-outdated-no-au=Tue, 31 Dec 2099 23:59:59 GMT", f"--app={CHROME_PAGE}")

        def chrome_windows() -> list[str]:
            return run("xdotool", "search", "--name", "^(empty|FOCUS:.*|GOT:.*)$", check=False).stdout.split()

        found = wait(lambda: bool(chrome_windows()), 30)
        window = chrome_windows()[0] if found else ""
        self.check("chrome_window_ready", bool(window), window, required=True)

        def title() -> str:
            return run("xdotool", "getwindowname", window, check=False).stdout.strip()

        def focus() -> tuple[bool, str]:
            run("xdotool", "windowactivate", "--sync", window, check=False)
            for _ in range(30):  # click into the textarea until the page itself reports the focus
                run("xdotool", "mousemove", "--window", window, "100", "100", "click", "1", check=False)
                time.sleep(0.3)
                if title() == "FOCUS:true":
                    return True, title()
            return False, title()

        try:
            r = self.paste_by_hotkey("chrome_paste", "focused_chrome_textarea", focus)
            wait(lambda: title().startswith("GOT:"), 5)
            final_title = title()
            got = final_title.removeprefix("GOT:") if final_title.startswith("GOT:") else ""
        finally:
            run("systemctl", "--user", "stop", "gate-chrome", check=False)
            self.screenshot("chrome")
        typed = r["rows"][-1].get("polished", "") if len(r["rows"]) == 1 else ""
        self.check("chrome_receives_exactly_the_typed_text",
                   r["recording"] and r["idle"] and not r["errors"] and bool(typed) and got == typed,
                   f"chrome={got[:80]!r} typed={typed[:80]!r} errors={r['errors'][:160]!r}")

    def settings_page(self) -> None:
        work = Path("/tmp/gui-work")
        work.mkdir(exist_ok=True)
        ok, output = self.midscene("settings-page", "settings-page.test.mjs",
                                   VOTYPE_GUI_WORK=str(work), VOTYPE_GUI_VOTYPE="/usr/bin/votype")
        steps = len(re.findall(r"^PASS ", output, re.M))
        self.check("settings_page_flow", ok and "RESULT: PASS" in output, f"{steps} steps passed")

    def systemd_stop(self) -> None:
        pid = unit_prop("MainPID")
        stopped = run("systemctl", "--user", "stop", "votype", check=False)
        state, daemon, left = unit_prop("ActiveState"), votype_status()[1], recorders_left(pid)
        self.check("systemd_stop_daemon_gone",
                   stopped.returncode == 0 and state == "inactive" and daemon == "not" and not left,
                   f"{state} daemon={daemon} recorders and children of MainPID {pid} left: {left}")

    def remove(self) -> None:
        run("systemctl", "--user", "start", "votype")  # dpkg -r must stop a running daemon
        daemon_is("idle", 20)
        data, pid = tree_digest(PROD_ROOT), unit_prop("MainPID")
        removed = sudo_dpkg("-r", "votype")
        stopped = wait(lambda: not Path(f"/proc/{pid}").exists() and not daemon_processes(), 20)
        left = recorders_left(pid)
        self.check("sudo_dpkg_r_stops_daemon_and_removes_files",
                   removed.returncode == 0 and pid not in ("", "0") and stopped and not left
                   and not installed_version().startswith("install ok installed")
                   and not Path("/usr/bin/votype").exists() and not Path("/usr/share/votype").exists(),
                   f"{installed_version()} MainPID was {pid} (gone: {not Path(f'/proc/{pid}').exists()}), "
                   f"daemons left {daemon_processes()}, recorders and children left {left}")
        self.check("sudo_dpkg_r_keeps_user_data", tree_digest(PROD_ROOT) == data, PROD_ROOT)

    def purge(self) -> None:
        data = tree_digest(PROD_ROOT)
        purged = sudo_dpkg("-P", "votype")
        self.check("sudo_dpkg_p_removes_enable_link",
                   purged.returncode == 0 and installed_version() == ""  # dpkg no longer knows the package
                   and not ENABLE_LINK.exists() and not ENABLE_LINK.is_symlink(),
                   f"{installed_version()!r} link={ENABLE_LINK.is_symlink()}")
        self.check("sudo_dpkg_p_keeps_user_data", tree_digest(PROD_ROOT) == data, PROD_ROOT)

    def fresh_install(self) -> None:
        """A desktop that never had votype: no enable link of the user's own, no votype hotkey, and an
        unrelated binding of the user's that must survive."""
        USER_ENABLE_LINK.unlink(missing_ok=True)
        run("systemctl", "--user", "daemon-reload")
        run("dconf", "reset", "-f", "/org/gnome/settings-daemon/plugins/media-keys/")
        users_own_keybinding("'terminal'", "'kitty'", "'<Super>t'")
        installed = sudo_dpkg("-i", CANDIDATE_DEB)
        running = daemon_is("idle", 20)
        enabled = run("systemctl", "--user", "is-enabled", "votype", check=False).stdout.strip()
        self.check("fresh_install_enables_and_starts_daemon",
                   installed.returncode == 0 and running and enabled == "enabled" and ENABLE_LINK.is_symlink()
                   and daemon_version() == self.version,
                   f"{installed_version()} enabled={enabled} running={running} version={daemon_version()!r}",
                   required=True)
        added = wait(lambda: keybinding_paths() == f"['{USER_HOTKEY}', '{VOTYPE_HOTKEY}']", 10)
        self.check("daemon_binds_super_r_beside_users_binding",
                   added and keybinding(VOTYPE_HOTKEY) == ("'Votype'", HOTKEY_COMMAND, "'<Super>r'")
                   and keybinding(USER_HOTKEY) == ("'terminal'", "'kitty'", "'<Super>t'"),
                   f"{keybinding_paths()} {keybinding(VOTYPE_HOTKEY)} {keybinding(USER_HOTKEY)}", required=True)
        votype("settings", "set", "polish", "off", check=True)  # the room sound needs no Polish call
        self.focus_kitty()
        run("xdotool", "key", "super+r")
        recording = daemon_is("recording", 10)
        time.sleep(1.0)
        run("xdotool", "key", "super+r")
        idle = daemon_is("idle", PIPELINE_TIMEOUT_S)
        left = recorders_left(unit_prop("MainPID"))
        self.check("fresh_install_super_r_records", recording and idle and not left,
                   f"recording={recording} idle={idle} recorders and daemon children left {left}")

    def downgrade(self) -> None:
        """Rollback: `sudo dpkg -i` of the Production .deb over the Candidate, as the user undoes a release.
        A Production package without maintainer scripts (2.0.0~git20261002152536.f3632e2) leaves the
        Candidate's daemon running; the README tells the user to restart it, and so does this step."""
        data, settings, pid = tree_digest(PROD_ROOT), settings_values(), unit_prop("MainPID")
        downgraded = sudo_dpkg("-i", PRODUCTION_DEB)
        data_after_dpkg, version = tree_digest(PROD_ROOT), installed_version()
        self.check("sudo_dpkg_i_downgrades_to_production",
                   downgraded.returncode == 0 and version == f"install ok installed {self.production_version}",
                   f"{version} {(downgraded.stdout + downgraded.stderr)[-200:]}", required=True)
        by_package = wait(lambda: unit_prop("MainPID") not in ("", "0", pid), 10)
        if not by_package:
            run("systemctl", "--user", "restart", "votype", check=False)
        running = daemon_is("idle", 20)
        first, _daemon = votype_status()
        new_pid = unit_prop("MainPID")
        self.check("production_daemon_runs_after_downgrade",
                   running and new_pid not in ("", "0", pid) and PRODUCTION_STATUS_LINE.match(first) is not None,
                   f"MainPID {pid} -> {new_pid}, "
                   f"{'restarted by the package' if by_package else 'restarted by hand (no maintainer scripts)'}; "
                   f"{first}", required=True)
        after = settings_values()
        kept = {key: (settings[key], after[key]) for key in settings.keys() & after.keys() if settings[key] != after[key]}
        self.check("downgrade_keeps_settings", bool(after) and not kept and "polish" in after,
                   f"changed {kept}; Production shows {after}")
        data_after_start = tree_digest(PROD_ROOT)
        self.check("downgrade_keeps_user_data", data_after_dpkg == data and data_after_start == data,
                   f"{PROD_ROOT} unchanged by dpkg: {data_after_dpkg == data}, by the Production daemon's start: "
                   f"{data_after_start == data}")
        self.focus_kitty()
        run("xdotool", "key", "super+r")  # Polish is still off (fresh_install): the room sound costs no quota
        recording = daemon_is("recording", 10)
        time.sleep(1.0)
        run("xdotool", "key", "super+r")
        idle = daemon_is("idle", PIPELINE_TIMEOUT_S)
        left = recorders_left(unit_prop("MainPID"))
        self.check("downgrade_super_r_records", recording and idle and not left,
                   f"recording={recording} idle={idle} recorders and daemon children left {left}")

    # --- run --------------------------------------------------------------------------------------

    def run(self) -> int:
        (RESULTS / "shots").mkdir(parents=True, exist_ok=True)
        copy_gui_scripts(REPO, GUI_REPO)
        started = time.time()
        try:
            self.desktop()
            self.install_production()
            self.upgrade()
            self.lintian()
            self.systemd_start_restart()
            self.setup()
            self.kitty()
            self.tray()
            self.real_mic_smoke()
            self.settings_page()
            self.error_notification()  # last visual step: a critical notification stays on screen
            self.dead_microphone()
            self.recorder_died()
            self.gui_paste()
            self.chrome_paste()
            self.systemd_stop()
            self.remove()
            self.purge()
            self.fresh_install()
            self.downgrade()
        except Stop as exc:
            self.check("completed", False, f"stopped: {exc}")
            self.screenshot("stopped")
        except Exception as exc:  # report it like a failed check
            self.check("completed", False, f"{type(exc).__name__}: {exc}")
            self.screenshot("crashed")
        polish = sum(1 for row in training_rows() if row.get("polish") not in ("off", "short")
                     and any(char.isalnum() for char in row.get("primary_asr", "")))
        for path in (PROD_ROOT / "errors.log", PROD_ROOT / "transcriptions.csv", *PROD_ROOT.glob("recording_*.wav")):
            if path.exists():
                shutil.copy(path, RESULTS / f"candidate-{path.name}")
        passed = all(ok for ok, _ in self.results.values())
        summary = {"version": self.version, "passed": passed, "runtime_s": round(time.time() - started),
                   "vision_calls": self.vision_calls, "polish_calls": polish,
                   "checks": {k: {"passes": ok, "detail": d} for k, (ok, d) in self.results.items()}}
        (RESULTS / "desktop_results.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1))
        print(f"vision calls: {self.vision_calls}/{VISION_BUDGET}, polish calls: {polish}, "
              f"runtime: {summary['runtime_s']}s")
        print("DESKTOP RESULT: PASS" if passed else "DESKTOP RESULT: FAIL")
        return 0 if passed else 1


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit("usage: desktop_gate.py CANDIDATE_VERSION PRODUCTION_VERSION")
    sys.exit(Gate(sys.argv[1], sys.argv[2]).run())
