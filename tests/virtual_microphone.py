"""The virtual microphone of the black-box sessions (tests/real_session.py) and of the pre-release gate's
private PipeWire (tests/gate/desktop_gate.py): a pw-loopback whose sink MIC_INPUT is where a test plays a
sound and whose source MIC_SOURCE is what votype records; play() returns once a Recording holds the sound.

Standard library only: the gate container runs it with the system python3, which has no pytest.
"""

import array
import math
import os
import struct
import subprocess
import time
import wave
from pathlib import Path

SAMPLE_RATE = 16000  # what votype records at
MIC_SOURCE = "votype-test-mic"  # the default source: what votype records
MIC_INPUT = "votype-test-mic-input"  # the sink feeding it: where play() plays
PLAY_TIMEOUT_S = 10.0  # play(): how long the recorder may take to hold the sound, past the microphone's delay


def loopback_argv(delay_s: float = 0.0) -> list[str]:
    """pw-loopback as the virtual microphone; `delay_s`: it delivers the sound that late, as on a loaded machine."""
    delay = [f"--delay={delay_s}"] if delay_s else []
    return ["pw-loopback", *delay,
            f"--capture-props=media.class=Audio/Sink node.name={MIC_INPUT} audio.position=[MONO]",
            f"--playback-props=media.class=Audio/Source node.name={MIC_SOURCE} audio.position=[MONO]"]


def play(env: dict, wav: Path, into: Path, timeout_s: float = PLAY_TIMEOUT_S) -> None:
    """Play a WAV file into the microphone of the PipeWire that `env` reaches; returns once `into`, the WAV file a
    recorder is writing from that microphone, holds it (holds_all_of).

    pw-play ends when PipeWire has taken the sound, not when the microphone has delivered it: the
    sound still goes through the virtual microphone and the recorder's buffers. On a loaded machine
    that took longer than the sound, so a Recording stopped right after pw-play held none of it
    ("Microphone delivered no signal", nothing typed: flaky test_kitty_chunks, 2026-10-07).
    Under heavy CPU load the sandbox's PipeWire (no realtime priority) can also drop the start of a
    sound; when it dropped all of it, this fails and says so.
    """
    subprocess.run(["pw-play", "--target", MIC_INPUT, str(wav)], env=env, stdin=subprocess.DEVNULL, check=True,
                   timeout=120, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    deadline = time.monotonic() + timeout_s
    while not holds_all_of(into, wav):
        if time.monotonic() >= deadline:
            samples, rate = recorded_samples(into)
            raise AssertionError(
                f"the microphone did not deliver {wav.name} into {into} within {timeout_s:g} s after pw-play ended: "
                f"{len(samples) / rate:.2f} s recorded, loudest sample {max(map(abs, samples), default=0)}")
        time.sleep(0.05)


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
