"""Fake recorder for daemon tests, run as `python -m tests.thin.fake_recorder [--mode MODE] <output.wav>`.

Like pw-record it writes a WAV file and keeps running until SIGTERM. Modes:
  tone          a 440 Hz tone (a working microphone)
  zeros         digital zero (a wireless microphone that is switched off)
  fail          exit at once with an error, like pw-record when no microphone is available
  dies          write some audio, then exit with code 3 and an error while still "recording"
  noisy-stderr  write more to stderr than a pipe buffer holds before writing the WAV
  copy          the WAV given by --source (a known utterance, so real ASR services produce text)
  empty         a WAV header with no audio (the microphone delivered nothing before the stop)
  no-file       no file at all (the recorder never got to write one)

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

SAMPLE_RATE = 16000
SECONDS = 0.5
DIES_AFTER_S = 0.5  # after the recorder's start check, before the test stops it
DIES_EXIT_CODE = 3
NOISY_STDERR_BYTES = 256 * 1024  # several pipe buffers (64 KiB each)
MODES = ("tone", "zeros", "fail", "dies", "noisy-stderr", "copy", "empty", "no-file")


def write_wav(path: str, amplitude: int, seconds: float = SECONDS) -> None:
    samples = array.array("h", (
        int(amplitude * math.sin(2 * math.pi * 440 * i / SAMPLE_RATE)) for i in range(int(seconds * SAMPLE_RATE))
    ))
    with wave.open(path, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(SAMPLE_RATE)
        wav.writeframes(samples.tobytes())


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=MODES, default="tone")
    parser.add_argument("--source", help="the WAV to deliver in copy mode")
    parser.add_argument("output")
    args = parser.parse_args()
    if args.mode == "fail":
        print("fake recorder: no microphone", file=sys.stderr)
        return 1
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    if args.mode == "noisy-stderr":
        sys.stderr.write("x" * NOISY_STDERR_BYTES + "\n")
        sys.stderr.flush()
    if args.mode == "copy":
        shutil.copyfile(args.source, args.output)
    elif args.mode == "empty":
        write_wav(args.output, 0, seconds=0)
    elif args.mode != "no-file":
        write_wav(args.output, 0 if args.mode == "zeros" else 3000)
    if args.mode == "dies":
        time.sleep(DIES_AFTER_S)
        print("fake recorder: device disappeared", file=sys.stderr)
        return DIES_EXIT_CODE
    while True:
        time.sleep(1)


if __name__ == "__main__":
    sys.exit(main())
