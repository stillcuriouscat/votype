"""tests/session_daemon.py and the RealSession audio controls: what they record is what happened."""

import array
import math
import signal
import subprocess
import time
import wave

from tests.real_session import MIC_SOURCE, RealSession, wait_for
from tests.session_daemon import (
    SYSTEM_PYTHON,
    TARGET_SCRIPT,
    TARGET_TITLE,
    open_paste_target,
    read_jsonl,
    settled_notifications,
    tone,
    write_wav,
)


def paste(session: RealSession, text: str) -> None:
    subprocess.run(["xclip", "-selection", "clipboard"], input=text.encode(), env=session.env, check=True,
                   timeout=10, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    session.run("xdotool", "key", "--clearmodifiers", "ctrl+v")


def test_one_paste_is_one_record_of_the_paste_target(real_desktop: RealSession, tmp_path):
    """typed() counts pastes: one paste, with a line break and many characters, is one insertion."""
    log = tmp_path / "typed.jsonl"
    open_paste_target(real_desktop, [SYSTEM_PYTHON, str(TARGET_SCRIPT), TARGET_TITLE, str(log)])
    first, second = "第一段：先停掉服务。\n第二段：重新构建。" * 20, "打好的字。"

    paste(real_desktop, first)
    wait_for(lambda: len(read_jsonl(log)) >= 1)
    paste(real_desktop, second)
    wait_for(lambda: len(read_jsonl(log)) >= 2)
    time.sleep(0.5)  # nothing else arrives

    assert read_jsonl(log) == [{"text": first}, {"text": second}]


def test_the_notification_barrier_reads_every_notification_sent_before_it(real_desktop: RealSession):
    for body in ("one", "two\nlines"):
        subprocess.run(["notify-send", "-a", "Votype", "Votype", body], env=real_desktop.env, check=True, timeout=10)

    notified = settled_notifications(real_desktop)  # no waiting: the barrier is behind both

    assert [(n.app_name, n.body) for n in notified] == [("Votype", "one"), ("Votype", "two\nlines")]


def goertzel_power(samples, hz: float, rate: int = 16000) -> float:
    coefficient = 2 * math.cos(2 * math.pi * hz / rate)
    previous = before = 0.0
    for sample in samples:
        previous, before = sample + coefficient * previous - before, previous
    return previous * previous + before * before - coefficient * previous * before


def record_while_playing(session: RealSession, fixture, output) -> list[int]:
    recorder = subprocess.Popen(["pw-record", "--format=s16", "--rate=16000", "--channels=1", str(output)],
                                env=session.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(0.3)
    session.play(fixture)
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
    assert goertzel_power(samples, 440) > 100 * goertzel_power(samples, 660)  # at its pitch
