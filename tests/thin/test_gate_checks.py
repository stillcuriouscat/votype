"""The pre-release check's own logic (tests/gate/desktop_gate.py, tests/quota.py), on the real inputs that broke it.

Regressions from the pre-release check of 8090b59 (2026-10-05 22:52):
  - the gate stopped with "Polishing endpoint quota" because the expected primary-ASR failure named an
    unused port, 42923, that contains "429";
  - the settings page flow could not start `votype setup`: the gate copied tests/gui alone, so the
    checkout that tests/gui/votype.mjs derives from its own path (two levels up) had no tests/drivers.
"""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests.gate import desktop_gate, host_notify
from tests.quota import is_quota_error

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


@pytest.fixture
def notify_send(tmp_path, path_with, monkeypatch):
    """notify-send on PATH is tests/thin/fake_bin/notify/notify-send; returns its calls' arguments."""
    log = tmp_path / "notify-send.jsonl"
    monkeypatch.setenv("VOTYPE_FAKE_NOTIFY_LOG", str(log))
    path_with(REPO_ROOT / "tests" / "thin" / "fake_bin" / "notify")
    return lambda: [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def test_the_gate_asks_the_user_once_on_their_desktop_to_pause_audio(tmp_path, notify_send):
    events = tmp_path / "events"
    events.mkdir()
    relay = subprocess.Popen([sys.executable, "-m", "tests.gate.host_notify", str(events)], cwd=REPO_ROOT,
                             env={**os.environ, "PYTHONPATH": str(REPO_ROOT)})
    try:
        desktop_gate.tell_host("speaker-needed", events)
        desktop_gate.tell_host("speaker-needed", events)  # shown once
        assert wait_until(lambda: len(notify_send()) == 1)
        desktop_gate.tell_host("speaker-done", events)
        assert wait_until(lambda: len(notify_send()) == 2)
    finally:
        relay.terminate()
        relay.wait(timeout=10)

    needed, done = notify_send()
    assert "--urgency=critical" in needed
    assert "请暂停视频/音乐" in needed[-1] and "约 1 分钟" in needed[-1]
    assert "放完了，可以继续" in done[-1]


def test_the_relay_ignores_unknown_event_files(tmp_path, notify_send):
    events = tmp_path / "events"
    events.mkdir()
    (events / "rm -rf ~").write_text("")
    (events / "speaker-done").write_text("any text the container wrote")

    host_notify.relay_once(events, set())

    assert len(notify_send()) == 1
    assert notify_send()[0][-1] == "放完了，可以继续"


def wait_until(predicate, timeout_s: float = 10) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


# --- the speaker is the user's: the check undoes only its own change (2026-10-06) ----------------
# Regression: every full check of 2026-10-05/06 ended with "speaker was 55048 / 15728 at the end;
# restored to 51116": the user had changed their volume during the run, and the host put back what
# it had seen minutes before the smoke.

SINK = "alsa_output.pci-0000_00_1f.3.analog-stereo"
FAKE_PULSE = REPO_ROOT / "tests" / "thin" / "fake_bin" / "pulse"
INSTALL_STEP_SNAPSHOT = f"{SINK}\t51116 51116\tno"  # the speaker when the install step began


@pytest.fixture
def speaker(tmp_path, path_with, monkeypatch):
    """The host speaker as tests/thin/fake_bin/pulse/pactl; returns (set_volume, volume)."""
    state = tmp_path / "pactl.json"
    monkeypatch.setenv("VOTYPE_FAKE_PACTL_STATE", str(state))
    monkeypatch.setenv("VOTYPE_FAKE_PACTL_LOG", str(tmp_path / "pactl.jsonl"))
    path_with(FAKE_PULSE)

    def set_volume(volume: str, mute: str = "no") -> None:
        state.write_text(json.dumps({"sink": SINK, "volumes": [volume, volume], "mute": mute}))

    return set_volume, lambda: json.loads(state.read_text())["volumes"][0]


def host_restore(events: Path) -> None:
    """restore_speaker of scripts/pre-release-check, as it runs when the gate container is removed."""
    script = (f'source <(sed \'$d\' {REPO_ROOT / "scripts" / "pre-release-check"}); '
              f'HOST_EVENTS={events}; SPEAKER="$SNAPSHOT"; restore_speaker')
    subprocess.run(["/bin/bash", "-c", script], check=True, timeout=30,
                   env={**os.environ, "SNAPSHOT": INSTALL_STEP_SNAPSHOT,
                        "PATH": f"{FAKE_PULSE}:{os.environ['PATH']}:/usr/local/bin:/usr/bin:/bin"})


@pytest.fixture
def events(tmp_path) -> Path:
    path = tmp_path / "events"
    path.mkdir()
    return path


def test_the_host_keeps_a_volume_the_user_changed_before_the_smoke(speaker, events):
    set_volume, volume = speaker
    set_volume("15728")  # the user turned it down while the check ran

    with desktop_gate.speaker_at_full_volume(events):
        assert volume() == "65536"
    host_restore(events)

    assert volume() == "15728"


def test_the_host_restores_the_speaker_when_the_gate_died_while_it_was_raised(speaker, events):
    set_volume, volume = speaker
    set_volume("15728")
    raised = desktop_gate.speaker_at_full_volume(events)
    raised.__enter__()  # the container is gone before its own restore

    host_restore(events)

    assert volume() == "15728"


def test_the_host_leaves_the_speaker_alone_when_the_gate_never_raised_it(speaker, events):
    set_volume, volume = speaker
    set_volume("15728")

    host_restore(events)

    assert volume() == "15728"


# --- a muted speaker stays muted until the user unmutes it (user decision 2026-10-06, Q3 b) ------

def pactl_calls(tmp_path: Path, *commands: str) -> list[list[str]]:
    log = tmp_path / "pactl.jsonl"
    calls = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
    return [call for call in calls if call[0] in commands]


def test_a_muted_speaker_is_waited_for_and_never_unmuted(speaker, tmp_path):
    set_volume, volume = speaker
    set_volume("15728", mute="yes")

    ready, muted, _sound = desktop_gate.wait_for_speaker(lambda: QUIET, desktop_gate.speaker_muted, timeout_s=0.3)

    assert (ready, muted) == (False, True)
    assert pactl_calls(tmp_path, "set-sink-mute", "set-sink-volume") == []


def test_the_fixture_waits_until_the_user_unmutes_the_speaker(speaker):
    set_volume, _volume = speaker
    set_volume("15728", mute="yes")
    measure, calls = measured(QUIET, QUIET, QUIET)
    muted_looks = []

    def muted() -> bool:  # the user unmutes after the gate looked twice
        if len(muted_looks) == 2:
            set_volume("15728", mute="no")
        muted_looks.append(1)
        return desktop_gate.speaker_muted()

    ready, still_muted, _sound = desktop_gate.wait_for_speaker(measure, muted, timeout_s=30, muted_poll_s=0)

    assert (ready, still_muted) == (True, False)
    assert len(muted_looks) >= 3 and len(calls) == 2  # silence is measured only once it is unmuted


def test_a_speaker_the_user_unmuted_plays_at_their_volume(speaker, events, tmp_path):
    set_volume, volume = speaker
    set_volume("15728")  # unmuted by the user after the notification

    with desktop_gate.fixture_volume(muted_when_needed=True, events=events) as state:
        assert volume() == "15728"
    assert state["before"] == state["restored"]
    assert pactl_calls(tmp_path, "set-sink-mute", "set-sink-volume") == []
    assert not (events / "speaker-before").exists()  # nothing for the host to restore


def test_a_speaker_that_was_not_muted_is_raised_to_full_volume_and_restored(speaker, events):
    set_volume, volume = speaker
    set_volume("15728")

    with desktop_gate.fixture_volume(muted_when_needed=False, events=events):
        assert volume() == "65536"
    assert volume() == "15728"


def test_the_user_is_asked_once_to_unmute_the_speaker(tmp_path, notify_send):
    events = tmp_path / "events"
    events.mkdir()
    desktop_gate.tell_host("speaker-muted", events)

    host_notify.relay_once(events, set())

    (unmute,) = notify_send()
    assert "--urgency=critical" in unmute
    assert "音箱是静音的" in unmute[-1] and "请取消静音" in unmute[-1] and "约 1 分钟" in unmute[-1]


def test_a_speaker_muted_right_before_the_fixture_stays_muted(speaker, events, tmp_path):
    set_volume, volume = speaker
    set_volume("15728", mute="yes")  # muted by the user after the gate found it unmuted and silent

    with desktop_gate.fixture_volume(muted_when_needed=False, events=events):
        pass
    host_restore(events)

    assert pactl_calls(tmp_path, "set-sink-mute") == []
    assert volume() == "15728"


def test_the_host_never_touches_mute_when_it_restores_the_volume(speaker, events, tmp_path):
    set_volume, volume = speaker
    set_volume("15728", mute="yes")
    raised = desktop_gate.fixture_volume(muted_when_needed=False, events=events)
    raised.__enter__()  # the container is gone before its own restore

    host_restore(events)

    assert pactl_calls(tmp_path, "set-sink-mute") == []
    assert volume() == "15728"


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
