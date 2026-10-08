"""tests/session_daemon.py and the RealSession audio controls: what they record is what happened.

The notification barrier is tested in test_real_session.py."""

import array
import signal
import subprocess
import time
import wave

import pytest

from tests.blackbox_daemon import daemons  # noqa: F401 - fixture
from tests.real_session import RealSession, real_session, tone, tone_power, wait_for, write_wav
from tests.session_daemon import dictation, open_paste_target, paste_target_argv, read_jsonl  # noqa: F401 - fixture
from tests.virtual_microphone import MIC_SOURCE, recorded_samples

MIC_DELAY_S = 1.5  # the microphone delivers the sound this late: longer than the sound, as under heavy load


def paste(session: RealSession, text: str) -> None:
    subprocess.run(["xclip", "-selection", "clipboard"], input=text.encode(), env=session.env, check=True,
                   timeout=10, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    session.run("xdotool", "key", "--clearmodifiers", "ctrl+v")


def test_one_paste_is_one_record_of_the_paste_target(real_desktop: RealSession, tmp_path):
    """typed() counts pastes: one paste, with a line break and many characters, is one insertion."""
    log = tmp_path / "typed.jsonl"
    open_paste_target(real_desktop, paste_target_argv(tmp_path, log))
    first, second = "第一段：先停掉服务。\n第二段：重新构建。" * 20, "打好的字。"

    paste(real_desktop, first)
    wait_for(lambda: len(read_jsonl(log)) >= 1)
    paste(real_desktop, second)
    wait_for(lambda: len(read_jsonl(log)) >= 2)
    time.sleep(0.5)  # nothing else arrives

    assert read_jsonl(log) == [{"text": first}, {"text": second}]
    assert (tmp_path / "typed.txt").read_text(encoding="utf-8") == first + second  # the mirror of the box


def record_while_playing(session: RealSession, fixture, output) -> list[int]:
    """pw-record as votype runs it, stopped as soon as play() returns."""
    recorder = subprocess.Popen(["pw-record", "--format=s16", "--rate=16000", "--channels=1", str(output)],
                                env=session.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    wait_for(lambda: recorded_samples(output)[0])  # it records the microphone
    session.play(fixture, into=output)
    recorder.send_signal(signal.SIGTERM)
    recorder.wait(timeout=10)
    with wave.open(str(output)) as wav:
        return list(array.array("h", wav.readframes(wav.getnframes())))


def test_restart_audio_brings_the_microphone_back_after_pipewire_was_killed(real_desktop: RealSession, tmp_path):
    fixture = write_wav(tmp_path / "fixture.wav", tone(1.0, hz=440))
    real_desktop.signal_audio_server(signal.SIGKILL)

    real_desktop.restart_audio()

    assert f'node.name = "{MIC_SOURCE}"' in real_desktop.run("wpctl", "inspect", "@DEFAULT_AUDIO_SOURCE@")
    samples = record_while_playing(real_desktop, fixture, tmp_path / "recorded.wav")
    assert max(map(abs, samples)) > 1000  # the tone arrived
    assert tone_power(samples, 440) > 100 * tone_power(samples, 660)  # at its pitch


@pytest.fixture
def slow_microphone(tmp_path):
    """A RealSession whose microphone delivers the sound MIC_DELAY_S late."""
    with real_session(tmp_path / "slow-session", mic_delay_s=MIC_DELAY_S) as session:
        yield session


def test_play_returns_once_the_recording_holds_all_of_the_sound(slow_microphone: RealSession, tmp_path):
    """Regression (flaky test_kitty_chunks[zwj-emoji], 2026-10-07): play() returned when pw-play ended. Under
    load the microphone delivered the sound later than that, a recorder stopped then had none of it."""
    played = tone(0.5, 3000)

    samples = record_while_playing(slow_microphone, write_wav(tmp_path / "tone.wav", played),
                                   tmp_path / "recorded.wav")

    loud = [i for i, sample in enumerate(samples) if abs(sample) >= 750]
    assert loud, "the recording holds none of the tone"
    assert loud[-1] - loud[0] >= len(played) - 40, (loud[0], loud[-1], len(samples))  # all of it (40: 1 period)


def test_dictate_types_the_text_when_the_microphone_is_slow(slow_microphone: RealSession, dictation):  # noqa: F811
    """Regression: the same through SessionDaemon.dictate(): it stopped the Recording before the tone was in
    it, the daemon reported "Microphone delivered no signal" and typed nothing."""
    app = dictation(session=slow_microphone)

    app.dictate("麦克风慢的时候也打出全部的文字。")

    assert app.wait_typed(["麦克风慢的时候也打出全部的文字。"])
    app.nothing_reported()
