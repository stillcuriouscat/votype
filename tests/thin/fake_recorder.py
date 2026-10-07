"""Fake recorder for daemon tests, run as `python -m tests.thin.fake_recorder [--mode MODE] <output.wav>`.

Like pw-record it writes a WAV file and keeps running until SIGTERM, then exits with pw-record's
code for a normal stop (1). Modes:
  tone          a 440 Hz tone (a working microphone)
  zeros         digital zero (a wireless microphone that is switched off)
  fail          exit at once with an error, like pw-record when no microphone is available
  dies          write some audio, then exit with code 3 and an error while still "recording"
  dies-empty    write only a WAV header, then die like `dies` (the device was gone before any audio)
  dies-zeros    write digital zero, then die like `dies` (a dead microphone that is then unplugged)
  dies-on-stop  record normally, but exit with code 3 and an error when stopped: a recorder that
                fails in the moment it is stopped (it was already exiting, or could not finish the file)
  noisy-stderr  write more to stderr than a pipe buffer holds before writing the WAV
  copy          the WAV given by --source (a known utterance, so real ASR services produce text)
  empty         a WAV header with no audio (the microphone delivered nothing before the stop)
  no-file       no file at all (the recorder never got to write one)

pw-record captures from its first instant, so even a stop right after the daemon's start check gets
audio. This Python fake needs time to start, and on a starved CPU a stop could reach it before it wrote
anything (or before it installed its SIGTERM handler): an empty Recording, or exit code -15, and tests
failed at random. So tests spawn it with SIGTERM blocked (`sigterm_held_for_children`; the signal mask
is inherited through fork and exec), and it unblocks SIGTERM only once its audio is delivered: an early
stop waits until then. Started with SIGTERM not blocked (the gate), unblocking changes nothing.
--start-delay-s makes the slow start happen on purpose.

Standard library only: the gate also runs this file directly as a stand-in for pw-record.
"""

import argparse
import array
import math
import shutil
import signal
import sys
import time
import wave
from collections.abc import Iterator
from contextlib import contextmanager
from typing import NoReturn

SAMPLE_RATE = 16000
SECONDS = 0.5
DIES_AFTER_S = 0.5  # after the recorder's start check, before the test stops it
DIES_EXIT_CODE = 3
STOPPED_EXIT_CODE = 1  # what pw-record (PipeWire 1.0.5) returns after SIGTERM
NOISY_STDERR_BYTES = 256 * 1024  # several pipe buffers (64 KiB each)
DIES_MODES = ("dies", "dies-empty", "dies-zeros")  # exit on their own while still "recording"
MODES = ("tone", "zeros", "fail", *DIES_MODES, "dies-on-stop", "noisy-stderr", "copy", "empty", "no-file")


def write_wav(path: str, amplitude: int, seconds: float = SECONDS) -> None:
    samples = array.array("h", (
        int(amplitude * math.sin(2 * math.pi * 440 * i / SAMPLE_RATE)) for i in range(int(seconds * SAMPLE_RATE))
    ))
    with wave.open(path, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(SAMPLE_RATE)
        wav.writeframes(samples.tobytes())


@contextmanager
def sigterm_held_for_children() -> Iterator[None]:
    """Block SIGTERM in this thread meanwhile: threads started inside (the recorder's spawner thread)
    keep it blocked, and so do the fake recorders they start, until those have delivered their audio."""
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous)


def stopped(mode: str) -> NoReturn:
    if mode == "dies-on-stop":
        print("fake recorder: device disappeared", file=sys.stderr, flush=True)
        sys.exit(DIES_EXIT_CODE)
    sys.exit(STOPPED_EXIT_CODE)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=MODES, default="tone")
    parser.add_argument("--source", help="the WAV to deliver in copy mode")
    parser.add_argument("--start-delay-s", type=float, default=0.0,
                        help="start this much later (a slow start, as on a starved CPU)")
    parser.add_argument("output")
    args = parser.parse_args()
    time.sleep(args.start_delay_s)
    if args.mode == "fail":
        print("fake recorder: no microphone", file=sys.stderr)
        return 1
    signal.signal(signal.SIGTERM, lambda *_: stopped(args.mode))
    if args.mode == "noisy-stderr":
        sys.stderr.write("x" * NOISY_STDERR_BYTES + "\n")
        sys.stderr.flush()
    if args.mode == "copy":
        shutil.copyfile(args.source, args.output)
    elif args.mode in ("empty", "dies-empty"):
        write_wav(args.output, 0, seconds=0)
    elif args.mode != "no-file":
        write_wav(args.output, 0 if args.mode in ("zeros", "dies-zeros") else 3000)
    signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM})  # the audio is delivered: a stop may come
    if args.mode in DIES_MODES:
        time.sleep(DIES_AFTER_S)
        print("fake recorder: device disappeared", file=sys.stderr)
        return DIES_EXIT_CODE
    while True:
        time.sleep(1)


if __name__ == "__main__":
    sys.exit(main())
