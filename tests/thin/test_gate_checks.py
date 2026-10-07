"""The pre-release check's own logic (tests/gate/desktop_gate.py, tests/quota.py), on the real inputs that broke it.

Regressions from the pre-release check of 8090b59 (2026-10-05 22:52):
  - the gate stopped with "Polishing endpoint quota" because the expected primary-ASR failure named an
    unused port, 42923, that contains "429";
  - the settings page flow could not start `votype setup`: the gate copied tests/gui alone, so the
    checkout that tests/gui/votype.mjs derives from its own path (two levels up) had no tests/drivers.

The desktop notifications and the speaker run on real tools in a RealSession (tests/real_session.py): the
real notify-send to dunst (read back from the bus), and the real pactl on a PipeWire null sink named like
the user's speaker (pipewire-pulse). Which pactl commands ran is read from an strace execve trace.
"""

import array
import json
import math
import os
import re
import subprocess
import sys
import time
import wave
from pathlib import Path

import pytest

from tests import settings_db, votype_cmd
from tests.fake_http import asr_reply
from tests.gate import desktop_gate, host_notify
from tests.quota import is_quota_error
from tests.real_session import RealSession, notify_fence, start_pulse, stop_process_group, wait_for

REPO_ROOT = Path(__file__).resolve().parents[2]
# errors.log of that run, verbatim: the primary ASR service stored on an unused port.
PORT_42923 = ("2026-10-05 15:08:57 primary ASR service failed: request to "
              "http://127.0.0.1:42923/v1/audio/transcriptions failed: <urlopen error [Errno 111] "
              "Connection refused>. Nothing was typed.")
# How votype reports a quota error (votype/http_client.py: "HTTP <code> from <url>: <body>").
HTTP_429 = ('2026-10-05 15:08:57 Polishing endpoint failed: HTTP 429 from http://127.0.0.1:8317/v1/chat/completions: '
            '{"error":{"type":"usage_limit_reached","message":"The usage limit has been reached"}}. '
            'The primary ASR text was typed.')


def test_port_number_containing_429_is_not_a_quota_error():
    assert not is_quota_error(PORT_42923)


def test_recording_name_containing_429_is_not_a_quota_error():
    assert not is_quota_error("Recording failed: /home/u/.config/voice-input/recording_20261005_142901.wav is empty")


def test_http_429_is_a_quota_error():
    assert is_quota_error(HTTP_429)


LONG_PRIMARY = "这是一句足够长需要润色的主识别文本"  # 17 characters: polished, not a Short Transcript


def write_tone(path: Path, seconds: float = 0.5, rate: int = 16000) -> Path:
    samples = array.array("h", (int(3000 * math.sin(2 * math.pi * 440 * i / rate)) for i in range(int(seconds * rate))))
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(samples.tobytes())
    return path


def test_the_quota_error_votype_writes_is_recognised(tmp_path, fake_service):
    """Companion of test_http_429_is_a_quota_error, on the text the votype under test writes itself: if a
    build changed its wording, the pre-release check would no longer stop at a quota error and would
    keep spending quota."""
    asr = fake_service(asr_reply(LONG_PRIMARY))
    quota = {"error": {"type": "usage_limit_reached", "message": "The usage limit has been reached"}}
    polishing = fake_service(lambda _request: (429, quota))
    key = tmp_path / "client_api_key"
    key.write_text("test-secret-key\n")
    root = tmp_path / "root"
    settings_db.write_rows(root, settings_db.all_on_rows(asr.base_url, asr.base_url, polishing.base_url, key))

    votype_cmd.run("--root", root, "transcribe", write_tone(tmp_path / "recording.wav"))

    assert polishing.requests
    assert is_quota_error((root / "errors.log").read_text(encoding="utf-8"))


def test_usage_limit_reached_without_status_is_a_quota_error():
    assert is_quota_error('Polishing endpoint failed: unexpected response: {"code": "usage_limit_reached"}')


def test_gui_scripts_copy_finds_the_setup_driver(tmp_path):
    gui = desktop_gate.copy_gui_scripts(REPO_ROOT, tmp_path)
    repo = gui.resolve().parents[1]  # tests/gui/votype.mjs: REPO = resolve(dirname(file), '../..')

    result = subprocess.run([sys.executable, "-m", "tests.drivers.setup_driver", "--help"], cwd=repo,
                            capture_output=True, text=True, timeout=60)

    assert (gui / "votype.mjs").is_file()
    assert result.returncode == 0, result.stdout + result.stderr


def test_gate_starts_the_way_the_pre_release_check_runs_it():
    """scripts/pre-release-check runs `python3 -m tests.gate.desktop_gate` from the checkout (/gate)."""
    result = subprocess.run([sys.executable, "-m", "tests.gate.desktop_gate"], cwd=REPO_ROOT,
                            capture_output=True, text=True, timeout=60)

    assert result.returncode == 1
    assert "usage: desktop_gate.py CANDIDATE_VERSION PRODUCTION_VERSION" in result.stderr


SECOND = 16000 * 2  # bytes of one second of the 16 kHz 16-bit mono capture


def test_a_capture_that_delivered_nothing_is_not_silence():
    """Regression (2026-10-05 23:52): parecord of the speaker's monitor returned 0 bytes within its
    1 s window, the gate took that for a silent speaker, and a video in the user's browser played
    over the fixture."""
    assert not desktop_gate.is_silent(b"")


def test_a_short_capture_is_not_silence():
    assert not desktop_gate.is_silent(b"\0" * (SECOND // 10))


def test_a_second_of_digital_zero_is_silence():
    assert desktop_gate.is_silent(b"\0" * SECOND)


def test_a_second_of_sound_is_not_silence():
    assert not desktop_gate.is_silent((1000).to_bytes(2, "little", signed=True) * (SECOND // 2))


# --- the user pauses their own audio only while the smoke needs the speaker (user, 2026-10-06) -----

LOUD = (1000).to_bytes(2, "little", signed=True) * (SECOND // 2)
QUIET = b"\0" * SECOND


def measured(*captures: bytes):
    """A speaker that plays CAPTURES in turn, then stays silent; also returns the captures handed out."""
    remaining = iter(captures)
    calls = []

    def measure() -> bytes:
        calls.append(next(remaining, QUIET))
        return calls[-1]

    return measure, calls


def never_muted() -> bool:
    return False


def test_silence_must_last_a_few_seconds_before_the_fixture_plays():
    measure, calls = measured(LOUD, QUIET, LOUD, QUIET)  # a pause of one capture is not enough

    quiet, _muted, _sound = desktop_gate.wait_for_speaker(measure, never_muted, timeout_s=30)

    assert quiet
    assert len(calls) == 5  # LOUD, QUIET, LOUD, then QUIET twice in a row


def test_a_speaker_that_stays_loud_fails_after_the_timeout():
    measure, _calls = measured(*[LOUD] * 1000)

    quiet, _muted, sound = desktop_gate.wait_for_speaker(measure, never_muted, timeout_s=0.2)

    assert not quiet
    assert sound == LOUD


TITLE = "Votype 发布前检查"


def votype_notifications(session: RealSession) -> list:
    return [n for n in session.notifications() if n.app_name == "Votype"]


def wait_until(predicate, timeout_s: float = 10) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


@pytest.fixture
def session_bus(real_desktop, monkeypatch) -> RealSession:
    """The RealSession, with this process's notify-send (relay_once runs here) on its bus."""
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", real_desktop.env["DBUS_SESSION_BUS_ADDRESS"])
    return real_desktop


def test_the_gate_asks_the_user_once_on_their_desktop_to_pause_audio(tmp_path, real_desktop):
    events = tmp_path / "events"
    events.mkdir()
    relay = real_desktop.start([sys.executable, "-m", "tests.gate.host_notify", str(events)], cwd=REPO_ROOT,
                               env={**real_desktop.env, "PYTHONPATH": str(REPO_ROOT)})
    try:
        desktop_gate.tell_host("speaker-needed", events)
        desktop_gate.tell_host("speaker-needed", events)  # shown once
        assert wait_until(lambda: len(votype_notifications(real_desktop)) == 1)
        time.sleep(1)
        assert len(votype_notifications(real_desktop)) == 1
        desktop_gate.tell_host("speaker-done", events)
        assert wait_until(lambda: len(votype_notifications(real_desktop)) == 2)
    finally:
        stop_process_group(relay)
    notify_fence(real_desktop)

    needed, done = votype_notifications(real_desktop)
    assert needed.urgency == "critical"
    assert "请暂停视频/音乐" in needed.body and "约 1 分钟" in needed.body
    assert "放完了，可以继续" in done.body
    assert needed.summary == done.summary == TITLE


def test_the_relay_ignores_unknown_event_files(tmp_path, session_bus):
    events = tmp_path / "events"
    events.mkdir()
    (events / "rm -rf ~").write_text("")
    (events / "speaker-done").write_text("any text the container wrote")

    host_notify.relay_once(events, set())
    notify_fence(session_bus)

    (done,) = votype_notifications(session_bus)
    assert done.body == "放完了，可以继续"


# --- the speaker is the user's: the check undoes only its own change (2026-10-06) ----------------
# Regression: every full check of 2026-10-05/06 ended with "speaker was 55048 / 15728 at the end;
# restored to 51116": the user had changed their volume during the run, and the host put back what
# it had seen minutes before the smoke.

SINK = "alsa_output.pci-0000_00_1f.3.analog-stereo"
INSTALL_STEP_SNAPSHOT = f"{SINK}\t51116 51116\tno"  # the speaker when the install step began
FULL = "65536"
USER_VOLUME = "15728"
STRACE_EXECVE = ("strace", "-f", "-s", "256", "-e", "trace=execve")
EXECVE_ARGV = re.compile(r'execve\("(?:[^"\\]|\\.)*", \[((?:"(?:[^"\\]|\\.)*"(?:\.\.\.)?(?:, )?)*)\]')
STRACE_STRING = re.compile(r'"((?:[^"\\]|\\.)*)"')
RESULT = re.compile(r"\) += (-?\d+)")


class Speaker:
    """The user's speaker: a PipeWire null sink named like it, the default sink, driven by the real pactl."""

    def __init__(self, session: RealSession):
        self.session = session

    def pactl(self, *args: str) -> str:
        return subprocess.run(["pactl", *args], env=self.session.env, capture_output=True, text=True, check=True,
                              timeout=10).stdout.strip()

    def volume(self) -> str:
        """The raw volume of the first channel."""
        return re.findall(r"(\d+) /\s*\d+%", self.pactl("get-sink-volume", SINK))[0]

    def mute(self) -> str:
        return self.pactl("get-sink-mute", SINK).split()[-1]

    def set_volume(self, volume: str, mute: str = "no") -> None:
        """Set the volume and mute as the user would, and wait until PipeWire reports both."""
        self.pactl("set-sink-volume", SINK, volume)
        self.pactl("set-sink-mute", SINK, "1" if mute == "yes" else "0")
        wait_for(lambda: (self.volume(), self.mute()) == (volume, mute), timeout_s=2)


@pytest.fixture
def speaker(real_desktop, monkeypatch, tmp_path) -> Speaker:
    """The gate's PULSE_SERVER is the session's pipewire-pulse, whose default sink is SINK."""
    monkeypatch.setattr(desktop_gate, "PULSE_SERVER", start_pulse(real_desktop))
    speaker = Speaker(real_desktop)
    speaker.pactl("load-module", "module-null-sink", f"sink_name={SINK}", "channels=2")
    speaker.pactl("set-default-sink", SINK)
    # Until the null sink has run once, PipeWire ignores volume and mute changes (measured: they read back
    # as 65536 and no): play half a second into it first.
    warm_up = tmp_path / "warm-up.wav"
    with wave.open(str(warm_up), "wb") as wav:
        wav.setnchannels(2)
        wav.setsampwidth(2)
        wav.setframerate(48000)
        wav.writeframes(b"\0" * 48000 * 2)
    subprocess.run(["pw-play", "--target", SINK, str(warm_up)], env=real_desktop.env, check=True, timeout=30,
                   capture_output=True)
    speaker.set_volume(USER_VOLUME)  # control: the changes now take effect
    speaker.set_volume(USER_VOLUME, mute="yes")
    speaker.set_volume(USER_VOLUME)
    return speaker


def strace_execve(log: Path) -> list[str]:
    return [*STRACE_EXECVE, "-o", str(log), "--"]


def successful_execs(log: Path) -> list[list[str]]:
    """The argv of every execve in an strace log that returned 0 (a PATH lookup leaves "= -1 ENOENT" lines)."""
    started, pending = [], {}
    for line in log.read_text(errors="replace").splitlines():
        pid, _, call = line.partition(" ")
        call = call.strip()
        if call.startswith("execve("):
            argv = [s.replace('\\"', '"').replace("\\\\", "\\")
                    for s in STRACE_STRING.findall(EXECVE_ARGV.match(call).group(1))]
            if call.endswith("<unfinished ...>"):
                pending[pid] = argv
                continue
        elif call.startswith("<... execve resumed>"):
            argv = pending.pop(pid)
        else:
            continue
        if RESULT.search(call).group(1) == "0":
            started.append(argv)
    return started


def pactl_calls(*logs: Path) -> list[list[str]]:
    """The pactl commands that ran, as [subcommand, args...]."""
    return [argv[1:] for log in logs for argv in successful_execs(log) if os.path.basename(argv[0]) == "pactl"]


def run_gate(session: RealSession, code: str, trace: Path, *args: str) -> object:
    """Run CODE (with desktop_gate imported, its PULSE_SERVER set) in a process traced by strace;
    returns the JSON CODE printed last."""
    script = ("import json, os, sys\nfrom pathlib import Path\nfrom tests.gate import desktop_gate\n"
              "desktop_gate.PULSE_SERVER = sys.argv[1]\n" + code)
    result = subprocess.run([*strace_execve(trace), sys.executable, "-c", script, desktop_gate.PULSE_SERVER, *args],
                            cwd=REPO_ROOT, env={**session.env, "PYTHONPATH": str(REPO_ROOT)},
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads(result.stdout.splitlines()[-1])


def host_restore(session: RealSession, events: Path, trace: Path | None = None) -> None:
    """restore_speaker of scripts/pre-release-check, as it runs when the gate container is removed."""
    script = (f'source <(sed \'$d\' {REPO_ROOT / "scripts" / "pre-release-check"}); '
              f'HOST_EVENTS={events}; SPEAKER="$SNAPSHOT"; restore_speaker')
    traced = strace_execve(trace) if trace is not None else []
    subprocess.run([*traced, "/bin/bash", "-c", script], check=True, timeout=30,
                   env={**session.env, "SNAPSHOT": INSTALL_STEP_SNAPSHOT})


def after_restore(speaker: Speaker) -> str:
    """The volume once a restore had time to take effect (PipeWire applies it a moment after pactl)."""
    time.sleep(desktop_gate.RESTORE_TIMEOUT_S)
    return speaker.volume()


@pytest.fixture
def events(tmp_path) -> Path:
    path = tmp_path / "events"
    path.mkdir()
    return path


def test_the_host_keeps_a_volume_the_user_changed_before_the_smoke(speaker, events):
    speaker.set_volume(USER_VOLUME)  # the user turned it down while the check ran

    with desktop_gate.speaker_at_full_volume(events):
        assert wait_until(lambda: speaker.volume() == FULL, 2)
    host_restore(speaker.session, events)

    assert after_restore(speaker) == USER_VOLUME


def test_the_host_restores_the_speaker_when_the_gate_died_while_it_was_raised(speaker, events):
    speaker.set_volume(USER_VOLUME)
    raised = desktop_gate.speaker_at_full_volume(events)
    raised.__enter__()  # the container is gone before its own restore
    assert wait_until(lambda: speaker.volume() == FULL, 2)

    host_restore(speaker.session, events)

    assert after_restore(speaker) == USER_VOLUME


def test_the_host_leaves_the_speaker_alone_when_the_gate_never_raised_it(speaker, events):
    speaker.set_volume(USER_VOLUME)

    host_restore(speaker.session, events)

    assert after_restore(speaker) == USER_VOLUME


# --- a muted speaker stays muted until the user unmutes it (user decision 2026-10-06, Q3 b) ------

def test_a_muted_speaker_is_waited_for_and_never_unmuted(speaker, tmp_path):
    speaker.set_volume(USER_VOLUME, mute="yes")
    trace = tmp_path / "gate.strace"

    ready, muted = run_gate(speaker.session, (
        "ready, muted, _sound = desktop_gate.wait_for_speaker(lambda: b'\\0' * 32000, desktop_gate.speaker_muted, "
        "timeout_s=0.3)\nprint(json.dumps([ready, muted]))\n"), trace)

    calls = pactl_calls(trace)
    assert (ready, muted) == (False, True)
    assert ["get-sink-mute", SINK] in calls  # control: the trace sees the gate's pactl
    assert [call for call in calls if call[0] in ("set-sink-mute", "set-sink-volume")] == []
    assert speaker.mute() == "yes"


def test_the_fixture_waits_until_the_user_unmutes_the_speaker(speaker):
    speaker.set_volume(USER_VOLUME, mute="yes")
    measure, calls = measured(QUIET, QUIET, QUIET)
    muted_looks = []

    def muted() -> bool:  # the user unmutes after the gate looked twice
        if len(muted_looks) == 2:
            speaker.pactl("set-sink-mute", SINK, "0")
            wait_for(lambda: speaker.mute() == "no", timeout_s=2)
        muted_looks.append(1)
        return desktop_gate.speaker_muted()

    ready, still_muted, _sound = desktop_gate.wait_for_speaker(measure, muted, timeout_s=30, muted_poll_s=0)

    assert (ready, still_muted) == (True, False)
    assert len(muted_looks) >= 3 and len(calls) == 2  # silence is measured only once it is unmuted


def test_a_speaker_the_user_unmuted_plays_at_their_volume(speaker, events, tmp_path):
    speaker.set_volume(USER_VOLUME)  # unmuted by the user after the notification
    trace = tmp_path / "gate.strace"

    seen = run_gate(speaker.session, (
        "with desktop_gate.fixture_volume(muted_when_needed=True, events=Path(sys.argv[2])) as state:\n"
        "    inside = desktop_gate.sink_state()\n"
        "print(json.dumps({'inside': inside, 'state': state}))\n"), trace, str(events))

    calls = pactl_calls(trace)
    as_set = [SINK, [USER_VOLUME, USER_VOLUME], "no"]
    assert seen["inside"][1][0] == USER_VOLUME
    assert seen["state"]["before"] == seen["state"]["restored"] == as_set
    assert ["get-default-sink"] in calls  # control: the trace sees the gate's pactl
    assert [call for call in calls if call[0] in ("set-sink-mute", "set-sink-volume")] == []
    assert not (events / "speaker-before").exists()  # nothing for the host to restore


def test_a_speaker_that_was_not_muted_is_raised_to_full_volume_and_restored(speaker, events):
    speaker.set_volume(USER_VOLUME)

    with desktop_gate.fixture_volume(muted_when_needed=False, events=events):
        assert wait_until(lambda: speaker.volume() == FULL, 2)
    assert wait_until(lambda: speaker.volume() == USER_VOLUME, 2)


def test_the_user_is_asked_once_to_unmute_the_speaker(tmp_path, session_bus):
    events = tmp_path / "events"
    events.mkdir()
    desktop_gate.tell_host("speaker-muted", events)

    host_notify.relay_once(events, set())
    notify_fence(session_bus)

    (unmute,) = votype_notifications(session_bus)
    assert unmute.urgency == "critical"
    assert "音箱是静音的" in unmute.body and "请取消静音" in unmute.body and "约 1 分钟" in unmute.body
    assert unmute.summary == TITLE


def test_a_speaker_muted_right_before_the_fixture_stays_muted(speaker, events, tmp_path):
    speaker.set_volume(USER_VOLUME, mute="yes")  # muted by the user after the gate found it unmuted and silent
    gate_trace, host_trace = tmp_path / "gate.strace", tmp_path / "host.strace"

    run_gate(speaker.session, ("with desktop_gate.fixture_volume(False, Path(sys.argv[2])):\n    pass\n"
                               "print(json.dumps(None))\n"), gate_trace, str(events))
    host_restore(speaker.session, events, host_trace)

    assert ["set-sink-volume", SINK, "100%"] in pactl_calls(gate_trace)  # control: the trace sees the gate
    assert [call for call in pactl_calls(gate_trace, host_trace) if call[0] == "set-sink-mute"] == []
    assert after_restore(speaker) == USER_VOLUME
    assert speaker.mute() == "yes"


def test_the_host_never_touches_mute_when_it_restores_the_volume(speaker, events, tmp_path):
    speaker.set_volume(USER_VOLUME, mute="yes")
    gate_trace, host_trace = tmp_path / "gate.strace", tmp_path / "host.strace"

    raised = run_gate(speaker.session, (
        "volume = desktop_gate.fixture_volume(muted_when_needed=False, events=Path(sys.argv[2]))\n"
        "volume.__enter__()  # kept referenced: a collected generator would restore the volume itself\n"
        "raised = desktop_gate.wait(lambda: desktop_gate.sink_state()[1][0] == '65536', 2, 0.1)\n"
        "print(json.dumps(raised), flush=True)\n"
        "os._exit(0)  # the container is gone before its own restore\n"), gate_trace, str(events))
    host_restore(speaker.session, events, host_trace)

    assert raised is True
    assert ["set-sink-volume", SINK, USER_VOLUME, USER_VOLUME] in pactl_calls(host_trace)  # control: it restored
    assert [call for call in pactl_calls(gate_trace, host_trace) if call[0] == "set-sink-mute"] == []
    assert after_restore(speaker) == USER_VOLUME
    assert speaker.mute() == "yes"


@pytest.mark.parametrize("line, production", [
    ("root={root} channel=production socket=@votype-0123456789abcdef", True),  # releases before 2026-10-06
    ("root={root} socket=@votype-0123456789abcdef", True),
    ("root={root} channel=development socket=@votype-0123456789abcdef", False),
    ("root={root}-old socket=@votype-0123456789abcdef", False),
])
def test_downgrade_accepts_the_status_line_of_any_production_release(line, production):
    """The rollback installs the Production .deb, which may predate the one run mode (no channel field)."""
    first = line.format(root=desktop_gate.PROD_ROOT)

    assert (desktop_gate.PRODUCTION_STATUS_LINE.match(first) is not None) is production
