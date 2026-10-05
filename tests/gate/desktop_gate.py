"""Desktop checks of the installed Candidate, run INSIDE the gate container (see scripts/deploy).

    python3 /gate/tests/gate/desktop_gate.py VERSION

Runs as the container's desktop user after `apt install` of the Candidate. Everything here is the
container's own (systemd user manager, D-Bus, dconf, Xvfb + gnome-shell, /tmp); the only shared
things are the host audio sockets and the loopback ports of the three services. Checks state:
  - the package: dpkg version, the packaged user unit file;
  - systemd: start/status/restart (new MainPID)/stop of the packaged votype.service;
  - tray: one item registered with GNOME Shell; (Midscene) its menu's Settings... opens the dialog;
  - hotkey + real microphone: Super+R (xdotool -> gnome-shell -> gsd-media-keys -> votype toggle)
    starts a Recording, the fixture is played through the host speakers (its own paplay stream; the
    speaker is at 100% only meanwhile, then restored exactly), Super+R stops it, and the text appears in the focused Kitty window: 1 Polish call;
  - the settings dialog flow (tests/gui/settings-dialog.test.mjs) on the installed launcher;
  - error notification: primary ASR on an unused port -> errors.log + (Midscene) GNOME Shell shows it;
  - recorder failures, with tests/thin/fake_recorder.py standing in for pw-record (a drop-in puts it
    first on the service's PATH): a dead microphone (digital zero) and a recorder that dies mid-Recording
    -> nothing typed, errors.log, and a Votype notification sent to the session's notification daemon;
  - clipboard paste into a GUI window that is not Kitty (tests/thin/paste_target.py, a GTK text box):
    Super+R with the stand-in delivering the fixture and Polish off (no Polish call), the text must
    arrive in the window (regression: every paste into Chrome/Obsidian timed out on 2026-10-02).
Results (JSON, logs, screenshots): /tmp/gate-results, copied out by scripts/deploy.
"""

import csv
import json
import math
import os
import re
import shutil
import socket
import sqlite3
import struct
import subprocess
import sys
import time
import wave
from contextlib import contextmanager
from pathlib import Path

RESULTS = Path("/tmp/gate-results")
GUI_SRC = Path("/gate/tests/gui")
GUI_DIR = Path("/tmp/gui")
GUI_MODULES = Path("/opt/gate-gui/node_modules")
FIXTURE = Path("/gate/fixture.wav")
PULSE_SERVER = "unix:/run/host-audio/pulse-native"
PROD_ROOT = Path.home() / ".config/voice-input"
UNIT_FILE = "/usr/lib/systemd/user/votype.service"
HOTKEY_COMMAND = "'/usr/bin/votype toggle'"
# Not under /tmp: the container's /tmp is a noexec tmpfs, and an unexecutable stub is silently
# skipped in favour of the next pw-record on PATH (the real one).
STUB_BIN = Path.home() / ".cache/votype-gate/stub-bin"
FAKE_RECORDER = Path("/gate/tests/thin/fake_recorder.py")
PASTE_TARGET = Path("/gate/tests/thin/paste_target.py")
PASTE_TITLE = "gate-paste-target"
PASTE_OUT = Path("/tmp/gate-paste.txt")
STUB_DROPIN = Path.home() / ".config/systemd/user/votype.service.d/gate-stub-recorder.conf"
CUSTOM0 = ("org.gnome.settings-daemon.plugins.media-keys.custom-keybinding:"
           "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/custom0/")
SESSION_NAMES = ("org.gnome.Shell", "org.kde.StatusNotifierWatcher", "org.gnome.SettingsDaemon.MediaKeys")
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
# Character error rate of the typed text against FIXTURE_REF. A clearly heard fixture types at
# 0.1-0.2; above this the microphone heard fragments or the room, not the fixture.
MAX_SMOKE_CER = 0.5
STARTUP_TIMEOUT_S = 60
PIPELINE_TIMEOUT_S = 120
QUOTA_MARKERS = ("429", "usage_limit_reached")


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


def votype_status() -> tuple[str, str]:
    out = run("votype", "status", check=False).stdout
    daemon = re.search(r"^Daemon: (\S+)", out, re.M)
    return (out.splitlines()[0] if out else ""), (daemon.group(1) if daemon else "unknown")


def daemon_is(wanted: str, timeout_s: float) -> bool:
    return wait(lambda: votype_status()[1] == wanted, timeout_s, 0.2)


def recorders() -> list[str]:
    return run("pgrep", "-a", "pw-record", check=False).stdout.splitlines()


def stub_recorders() -> list[str]:
    return run("pgrep", "-af", FAKE_RECORDER.name, check=False).stdout.splitlines()


def paste_windows() -> list[str]:
    return run("xdotool", "search", "--name", f"^{PASTE_TITLE}$", check=False).stdout.split()


@contextmanager
def stub_recorder(mode: str, source: Path | None = None):
    """Restart votype with a pw-record stand-in (fake_recorder.py in MODE) first on its PATH; undo after.

    A drop-in sets the service's own PATH (the user manager's environment does not reach it).
    """
    STUB_BIN.mkdir(parents=True, exist_ok=True)
    stub = STUB_BIN / "pw-record"
    source_arg = f"--source {source} " if source else ""
    stub.write_text(f'#!/bin/sh\nfor arg; do out="$arg"; done\n'
                    f'exec python3 {FAKE_RECORDER} --mode {mode} {source_arg}"$out"\n')
    stub.chmod(0o755)
    STUB_DROPIN.parent.mkdir(parents=True, exist_ok=True)
    STUB_DROPIN.write_text(f"[Service]\nEnvironment=PATH={STUB_BIN}:/usr/local/bin:/usr/bin:/bin\n")
    run("systemctl", "--user", "daemon-reload")
    run("systemctl", "--user", "restart", "votype")
    try:
        yield (daemon_is("idle", 20) and service_path().startswith(f"{STUB_BIN}:")
               and os.access(stub, os.X_OK))
    finally:
        STUB_DROPIN.unlink()
        run("systemctl", "--user", "daemon-reload")
        run("systemctl", "--user", "restart", "votype")
        daemon_is("idle", 20)


def service_path() -> str:
    """PATH of the running votype daemon, read from its process environment."""
    pid = unit_prop("MainPID")
    try:
        environ = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
    except OSError:
        return ""
    return next((v[5:].decode() for v in environ if v.startswith(b"PATH=")), "")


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
def speaker_at_full_volume():
    """The default speaker at 100% and unmuted while the fixture plays, then exactly the previous
    volume and mute again, also on failure. The user decided this (voice_input-846.19 notes,
    "USER DECISION" 2026-10-02); it is the gate's only change to a host volume."""
    before = sink_state()
    sink, volumes, mute = before
    try:
        pactl("set-sink-mute", sink, "0")
        pactl("set-sink-volume", sink, "100%")
        yield before
    finally:
        pactl("set-sink-volume", sink, *volumes)
        pactl("set-sink-mute", sink, "1" if mute == "yes" else "0")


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


def wav_rms(path: Path) -> int | None:
    """RMS of a 16-bit WAV (how loud the microphone heard the fixture), None if unreadable."""
    try:
        with wave.open(str(path)) as w:
            frames = w.readframes(w.getnframes())
    except (OSError, wave.Error):
        return None
    samples = struct.unpack(f"<{len(frames) // 2}h", frames)
    return round(math.sqrt(sum(s * s for s in samples) / max(1, len(samples))))


def store_primary_asr(url: str) -> str:
    """Write the primary ASR URL straight into the Production settings.db; returns the old one."""
    with sqlite3.connect(PROD_ROOT / "settings.db") as db:
        (old,) = db.execute("SELECT value FROM settings WHERE key = 'primary-asr'").fetchone()
        db.execute("UPDATE settings SET value = ? WHERE key = 'primary-asr'", (url,))
    return old


def unused_port_url() -> str:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{probe.getsockname()[1]}/v1"


class Gate:
    def __init__(self, version: str) -> None:
        self.version = version
        self.results: dict[str, tuple[bool, str]] = {}
        self.vision_calls = 0
        self.kitty_socket = ""
        self.speaker: tuple = ()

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

    def package(self) -> None:
        installed = run("dpkg-query", "-W", "-f=${Version}", "votype", check=False).stdout
        self.check("apt_installed_candidate_version", installed == self.version, installed, required=True)
        self.check("packaged_user_unit_present", Path(UNIT_FILE).is_file(), UNIT_FILE, required=True)

    def desktop(self) -> None:
        run("systemctl", "--user", "start", "gate-desktop.target")
        up = wait(lambda: all(has_bus_name(name) for name in SESSION_NAMES), STARTUP_TIMEOUT_S, 0.5)
        self.check("virtual_gnome_session_up", up, ", ".join(SESSION_NAMES), required=True)
        time.sleep(2)
        run("xdotool", "key", "Escape")  # gnome-shell starts in the overview
        hotkey = run("gsettings", "get", CUSTOM0, "command").stdout.strip()
        binding = run("gsettings", "get", CUSTOM0, "binding").stdout.strip()
        self.check("hotkey_custom0_is_installed_toggle", hotkey == HOTKEY_COMMAND and binding == "'<Super>r'",
                   f"{binding} -> {hotkey}", required=True)

    def systemd_start_restart(self) -> None:
        started = run("systemctl", "--user", "start", "votype", check=False)
        idle = daemon_is("idle", 20)
        first, daemon = votype_status()
        self.check("systemd_start_packaged_unit", started.returncode == 0 and unit_prop("FragmentPath") == UNIT_FILE
                   and unit_prop("ActiveState") == "active", f"{unit_prop('FragmentPath')} {unit_prop('ActiveState')}",
                   required=True)
        self.check("status_production_channel_idle",
                   idle and first.startswith(f"root={PROD_ROOT} channel=production "), f"{first} / {daemon}",
                   required=True)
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
        shown = run("votype", "settings", "show", check=False).stdout
        self.check("setup_driver_fills_settings",
                   result.returncode == 0 and "polishing-model = gpt-5.6-terra" in shown
                   and "primary-asr = http://127.0.0.1:8040/v1" in shown, shown.replace("\n", "; ")[:300],
                   required=True)

    def tray(self) -> None:
        def items() -> list[str]:
            out = run("gdbus", "call", "--session", "--dest", "org.kde.StatusNotifierWatcher", "--object-path",
                      "/StatusNotifierWatcher", "--method", "org.freedesktop.DBus.Properties.Get",
                      "org.kde.StatusNotifierWatcher", "RegisteredStatusNotifierItems", check=False).stdout
            return re.findall(r"'([^']*/org/ayatana/NotificationItem/[^']*)'", out)

        wait(lambda: len(items()) == 1, 20, 0.5)  # the restarted daemon's old item goes away asynchronously
        time.sleep(2)
        self.screenshot("desktop")
        self.check("tray_one_item_registered_with_gnome_shell", len(items()) == 1, items())
        ok, output = self.midscene("tray", "desktop-session.mjs", "tray")
        pids = re.search(r"^dialog pids: ([\d ]*)$", output, re.M)
        pids = pids.group(1).split() if pids else []
        main_pid = unit_prop("MainPID")
        self.check("tray_menu_settings_opens_dialog_of_daemon", ok and main_pid in pids,
                   f"dialog pids {pids}, MainPID {main_pid}")  # awaiting the user's approval to retire
        ok, output = self.midscene("tray-page", "desktop-session.mjs", "tray-page")
        self.check("tray_menu_settings_opens_settings_page", ok, "Midscene: Settings... opens the page in a browser")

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

    def hotkey_recording(self, marker: str, play: bool) -> dict:
        """Super+R, optionally the fixture through the host speakers, Super+R; wait for idle."""
        self.check(f"focused_kitty_{marker}", self.focus_kitty(), KITTY_TITLE, required=True)
        run("kitty", "@", "--to", self.kitty_socket, "send-text", "--", f"\n{marker}\n")
        errors_before, rows_before = len(text_of(PROD_ROOT / "errors.log")), len(training_rows())
        run("xdotool", "key", "super+r")
        recording = daemon_is("recording", 10)
        recorder = recorders()
        time.sleep(0.5)
        if play:
            with speaker_at_full_volume() as before:
                self.speaker = before
                # Its own stream identity: the host's WirePlumber remembers stream volumes per
                # application, so this stream can never change how the user's own paplay sounds.
                run("paplay", f"--volume={PLAY_VOLUME}", f"--property=application.name={PLAY_IDENTITY}",
                    f"--property=media.name={PLAY_IDENTITY}", str(FIXTURE), timeout=120, PULSE_SERVER=PULSE_SERVER)
        time.sleep(1.0)
        run("xdotool", "key", "super+r")
        idle = daemon_is("idle", PIPELINE_TIMEOUT_S)
        time.sleep(0.5)
        errors = text_of(PROD_ROOT / "errors.log")[errors_before:].strip()
        if any(m in errors for m in QUOTA_MARKERS):
            raise Stop(f"Polishing endpoint quota: {errors[:200]}")
        return {"recording": recording, "recorder": recorder, "idle": idle, "errors": errors,
                "rows": training_rows()[rows_before:], "typed": self.kitty_text_after(marker),
                "orphans": recorders()}

    def real_mic_smoke(self) -> None:
        r = self.hotkey_recording("<<GATE-SMOKE>>", play=True)
        self.check("hotkey_super_r_starts_recording", r["recording"] and len(r["recorder"]) == 1, r["recorder"])
        self.check("hotkey_super_r_stops_back_to_idle_no_orphan", r["idle"] and not r["orphans"], r["orphans"])
        row = r["rows"][-1] if r["rows"] else {}
        self.check("speaker_restored_after_smoke", bool(self.speaker) and sink_state() == self.speaker,
                   f"{self.speaker}")
        error_rate = cer(FIXTURE_REF, r["typed"])
        self.check("real_mic_fixture_text_typed_into_kitty", bool(FIXTURE_REF) and error_rate <= MAX_SMOKE_CER,
                   f"CER={error_rate:.2f} (max {MAX_SMOKE_CER}) typed={r['typed'][:100]!r} "
                   f"recording RMS={wav_rms(Path(row.get('audio_path', '')))}")
        self.check("training_row_matches_typed_text",
                   len(r["rows"]) == 1 and "".join(row.get("polished", "").split()) == r["typed"],
                   f"polished={row.get('polished', '')[:80]!r}")
        self.check("no_failure_reported", not r["errors"], r["errors"][:160])

    def error_notification(self) -> None:
        # Stored directly: `votype settings set` refuses a primary ASR service that fails its check.
        good = store_primary_asr(unused_port_url())
        try:
            r = self.hotkey_recording("<<GATE-FAIL>>", play=False)
        finally:
            store_primary_asr(good)
        self.check("primary_down_logged_nothing_typed",
                   r["idle"] and "primary ASR service failed" in r["errors"] and not r["typed"], r["errors"][:160])
        ok, _ = self.midscene("notification", "desktop-session.mjs", "notification")
        self.check("error_notification_shown_by_gnome_shell", ok, "Midscene aiAssert")

    def stub_recording(self, mode: str, marker: str) -> tuple[dict, str]:
        with stub_recorder(mode) as idle, notifications_sent() as sent:
            self.check(f"stub_recorder_{mode}_on_daemon_path", idle, service_path(), required=True)
            r = self.hotkey_recording(marker, play=False)
            self.check(f"stub_recorder_{mode}_recorded_not_pw_record", not r["recorder"], r["recorder"],
                       required=True)
            wait(lambda: '"Votype"' in sent(), 5)
            notified = sent()
        r["orphans"] = stub_recorders()
        return r, notified

    def dead_microphone(self) -> None:
        r, notified = self.stub_recording("zeros", "<<GATE-NO-SIGNAL>>")
        message = "Microphone delivered no signal"
        row = r["rows"][-1] if r["rows"] else {}
        self.check("dead_mic_reported_nothing_typed",
                   r["idle"] and message in r["errors"] and not r["typed"] and not r["orphans"],
                   f"{r['errors'][:160]} typed={r['typed'][:40]!r} orphans={r['orphans']}")
        self.check("dead_mic_training_row_no_signal", row.get("failed_step") == "no_signal", row.get("failed_step"))
        self.check("dead_mic_notification_sent", message in notified and '"Votype"' in notified, notified[-300:])

    def recorder_died(self) -> None:
        r, notified = self.stub_recording("dies", "<<GATE-RECORDER-DIED>>")
        reason = "device disappeared"
        self.check("recorder_death_reported_with_its_stderr",
                   r["idle"] and "stopped while recording" in r["errors"] and reason in r["errors"]
                   and not r["typed"] and not r["orphans"] and not r["rows"],
                   f"{r['errors'][:160]} typed={r['typed'][:40]!r} rows={len(r['rows'])}")
        self.check("recorder_death_notification_sent", reason in notified, notified[-300:])

    def gui_paste(self) -> None:
        """Super+R into a focused GTK window: the text arrives through the clipboard and Ctrl+V."""
        run("systemd-run", "--user", "--unit", "gate-paste-target", "--",
            "python3", str(PASTE_TARGET), PASTE_TITLE, str(PASTE_OUT))
        found = wait(lambda: bool(paste_windows()), 20)
        window = paste_windows()
        self.check("gui_paste_target_window_ready", found and bool(window), window, required=True)
        polish = re.search(r"^polish = (\w+)", run("votype", "settings", "show").stdout, re.M)
        run("votype", "settings", "set", "polish", "off")
        try:
            with stub_recorder("copy", FIXTURE) as ready:
                self.check("stub_recorder_copy_on_daemon_path", ready, service_path(), required=True)
                run("xdotool", "windowactivate", "--sync", window[0], check=False)
                focused = run("xdotool", "getactivewindow", "getwindowname", check=False).stdout.strip()
                self.check("focused_gui_paste_target", focused == PASTE_TITLE, focused, required=True)
                errors_before = len(text_of(PROD_ROOT / "errors.log"))
                run("xdotool", "key", "super+r")
                recording = daemon_is("recording", 10)
                time.sleep(1.0)
                run("xdotool", "key", "super+r")
                idle = daemon_is("idle", PIPELINE_TIMEOUT_S)
                time.sleep(1.0)
                errors = text_of(PROD_ROOT / "errors.log")[errors_before:].strip()
        finally:
            run("votype", "settings", "set", "polish", polish.group(1) if polish else "on")
            run("systemctl", "--user", "stop", "gate-paste-target", check=False)
        typed = text_of(PASTE_OUT)
        error_rate = cer(FIXTURE_REF, typed)
        self.check("gui_window_receives_pasted_text",
                   recording and idle and not errors and error_rate <= MAX_SMOKE_CER,
                   f"CER={error_rate:.2f} typed={typed[:80]!r} errors={errors[:160]!r}")

    def settings_dialog(self) -> None:
        work = Path("/tmp/gui-work")
        work.mkdir(exist_ok=True)
        ok, output = self.midscene("settings-dialog", "settings-dialog.test.mjs",
                                   VOTYPE_GUI_WORK=str(work), VOTYPE_GUI_VOTYPE="/usr/bin/votype")
        steps = len(re.findall(r"^PASS ", output, re.M))
        self.check("settings_dialog_flow", ok and "RESULT: PASS" in output, f"{steps} steps passed")

    def settings_page(self) -> None:
        work = Path("/tmp/gui-work")
        work.mkdir(exist_ok=True)
        ok, output = self.midscene("settings-page", "settings-page.test.mjs",
                                   VOTYPE_GUI_WORK=str(work), VOTYPE_GUI_VOTYPE="/usr/bin/votype")
        steps = len(re.findall(r"^PASS ", output, re.M))
        self.check("settings_page_flow", ok and "RESULT: PASS" in output, f"{steps} steps passed")

    def systemd_stop(self) -> None:
        stopped = run("systemctl", "--user", "stop", "votype", check=False)
        self.check("systemd_stop_daemon_gone",
                   stopped.returncode == 0 and unit_prop("ActiveState") == "inactive"
                   and votype_status()[1] == "not" and not recorders(),
                   f"{unit_prop('ActiveState')} daemon={votype_status()[1]}")

    # --- run --------------------------------------------------------------------------------------

    def run(self) -> int:
        (RESULTS / "shots").mkdir(parents=True, exist_ok=True)
        shutil.copytree(GUI_SRC, GUI_DIR, ignore=shutil.ignore_patterns("node_modules", "midscene_run"))
        (GUI_DIR / "node_modules").symlink_to(GUI_MODULES)
        started = time.time()
        try:
            self.package()
            self.desktop()
            self.systemd_start_restart()
            self.setup()
            self.kitty()
            self.tray()
            self.real_mic_smoke()
            self.settings_dialog()  # awaiting the user's approval to retire
            self.settings_page()
            self.error_notification()  # last visual step: a critical notification stays on screen
            self.dead_microphone()
            self.recorder_died()
            self.gui_paste()
            self.systemd_stop()
        except Stop as exc:
            self.check("completed", False, f"stopped: {exc}")
            self.screenshot("stopped")
        except Exception as exc:  # report it like a failed check
            self.check("completed", False, f"{type(exc).__name__}: {exc}")
            self.screenshot("crashed")
        polish = sum(1 for row in training_rows() if row.get("polish") != "off" and row.get("primary_asr", "").strip())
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
    if len(sys.argv) != 2:
        sys.exit("usage: desktop_gate.py VERSION")
    sys.exit(Gate(sys.argv[1]).run())
