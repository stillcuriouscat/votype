"""A terminal program for the typing tests: records every byte the terminal sends it.

    python3 tests/thin/paste_recorder.py OUTPUT_FILE [--bracketed-paste]

Stands in for a shell or Claude Code in a Kitty window. With --bracketed-paste it turns on
bracketed paste mode (CSI ?2004h) like they do. Raw mode: no byte is changed or acted on, so
OUTPUT_FILE shows exactly what a real program would get, including any Enter.

OUTPUT_FILE.ready appears once the terminal has applied the mode: the program asks for the
terminal's attributes (CSI c) after setting it and waits for the reply, which the terminal
sends only after processing everything written before the query.
"""

import os
import sys
import tty
from pathlib import Path

BRACKETED_PASTE_ON = b"\x1b[?2004h"
PRIMARY_DEVICE_ATTRIBUTES = b"\x1b[c"


def wait_for_attributes_reply(fd: int) -> None:
    reply = b""
    while not reply.endswith(b"c"):
        reply += os.read(fd, 1)


def main() -> None:
    output = Path(sys.argv[1])
    stdin, stdout = sys.stdin.fileno(), sys.stdout.fileno()
    tty.setraw(stdin)
    os.write(stdout, (BRACKETED_PASTE_ON if "--bracketed-paste" in sys.argv else b"") + PRIMARY_DEVICE_ATTRIBUTES)
    wait_for_attributes_reply(stdin)
    with open(output, "ab", buffering=0) as f:
        Path(f"{output}.ready").touch()
        while chunk := os.read(stdin, 4096):
            f.write(chunk)


if __name__ == "__main__":
    main()
