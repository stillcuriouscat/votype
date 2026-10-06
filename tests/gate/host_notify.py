"""Desktop notifications on the user's own desktop during the pre-release check (runs on the host).

The user pauses their own audio only while the real-microphone smoke needs the speaker, about a
minute (user, 2026-10-06). The gate container has its own D-Bus and cannot reach the user's desktop,
so tests/gate/desktop_gate.py drops an event file into a directory shared with the host, and this
relay, started by scripts/pre-release-check, shows the matching notification once with notify-send.
The container only names the event; the texts are fixed here.

    python3 -m tests.gate.host_notify DIR
"""

import argparse
import subprocess
import time
from pathlib import Path

TITLE = "Votype 发布前检查"
MESSAGES = {  # event file name -> (urgency, text)
    "speaker-needed": ("critical", "现在要用音箱放一段录音（约 1 分钟），请暂停视频/音乐"),
    "speaker-muted": ("critical", "音箱是静音的，要放一段录音（约 1 分钟），请取消静音，并暂停视频/音乐"),
    "speaker-done": ("normal", "放完了，可以继续"),
}
POLL_S = 0.5


def relay_once(directory: Path, shown: set[str]) -> None:
    """Show the notification of every known event in DIRECTORY not shown yet, in MESSAGES order."""
    for event, (urgency, text) in MESSAGES.items():
        if event not in shown and (directory / event).exists():
            subprocess.run(["notify-send", f"--urgency={urgency}", "--app-name=Votype", TITLE, text],
                           check=False, timeout=10)
            shown.add(event)
            print(f"desktop notification: {text}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("directory", type=Path, help="where the gate container drops its event files")
    directory = parser.parse_args().directory
    shown: set[str] = set()
    while True:  # until scripts/pre-release-check stops it
        relay_once(directory, shown)
        time.sleep(POLL_S)


if __name__ == "__main__":
    main()
