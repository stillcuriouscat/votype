"""Fake recorder for daemon tests, run as `python -m tests.thin.fake_recorder [--fail] <output.wav>`.

Like pw-record it writes a WAV file and keeps running until SIGTERM. With --fail it
exits at once with an error, like pw-record does when no microphone is available.
"""

import argparse
import array
import math
import signal
import sys
import time
import wave

SAMPLE_RATE = 16000
SECONDS = 0.5


def write_tone(path: str) -> None:
    samples = array.array("h", (
        int(3000 * math.sin(2 * math.pi * 440 * i / SAMPLE_RATE)) for i in range(int(SECONDS * SAMPLE_RATE))
    ))
    with wave.open(path, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(SAMPLE_RATE)
        wav.writeframes(samples.tobytes())


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--fail", action="store_true")
    parser.add_argument("output")
    args = parser.parse_args()
    if args.fail:
        print("fake recorder: no microphone", file=sys.stderr)
        return 1
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    write_tone(args.output)
    while True:
        time.sleep(1)


if __name__ == "__main__":
    sys.exit(main())
