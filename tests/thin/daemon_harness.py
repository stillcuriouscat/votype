"""Run a real headless daemon with fake recorder, typer and notifier.

    python -m tests.thin.daemon_harness --root R --primary-asr URL ... --out-dir D

The pipeline is the real one: the service URLs are stored as Settings under R
(skipping the checks), pointing at fake HTTP services; with --no-settings nothing is
stored, like a fresh install before `votype setup`. Typed text and notifications are
appended as JSON lines to D/typed.jsonl and D/notified.jsonl. The daemon serves the
settings page; its URL is written to D/settings_page_url.
"""

import argparse
import json
import sys
import time
from pathlib import Path

from tests.thin.fake_recorder import MODES as RECORDER_MODES, sigterm_held_for_children
from votype import daemon, settings
from votype.config import ConfigRoot
from votype.desktop import TypingError
from votype.recorder import SubprocessRecorder
from votype.settings_page import SettingsPage

TYPING_FAILURE = "xdotool getactivewindow failed: XGetWindowProperty[_NET_ACTIVE_WINDOW] failed"


class FileSink:
    def __init__(self, path: Path) -> None:
        self.path = path

    def append(self, record: dict) -> None:
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")


class FakeTyper(FileSink):
    """Records typed text; the first `failures` calls fail like xdotool without a focused window."""

    def __init__(self, path: Path, delay_s: float, failures: int = 0) -> None:
        super().__init__(path)
        self.delay_s = delay_s
        self.failures = failures

    def type_text(self, text: str) -> None:
        if self.failures > 0:
            self.failures -= 1
            raise TypingError(TYPING_FAILURE)
        time.sleep(self.delay_s)  # typing a long text into a window takes time too
        self.append({"text": text})


def crashing_first(transcriber: daemon.Transcriber, crashes: int) -> daemon.Transcriber:
    """The first `crashes` Recordings hit an unexpected bug inside the pipeline."""
    remaining = crashes

    def transcribe(recording: Path, on_polishing, type_text) -> None:
        nonlocal remaining
        if remaining > 0:
            remaining -= 1
            raise RuntimeError("unexpected bug in the pipeline")
        transcriber(recording, on_polishing, type_text)

    return transcribe


class FakeNotifier(FileSink):
    def notify(self, message: str, urgent: bool = False) -> None:
        self.append({"message": message, "urgent": urgent})


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--primary-asr")
    parser.add_argument("--secondary-asr")
    parser.add_argument("--polishing-endpoint")
    parser.add_argument("--no-settings", action="store_true", help="store nothing (before Setup)")
    parser.add_argument("--polishing-model", default="test-model")
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--recorder-mode", choices=RECORDER_MODES, default="tone")
    parser.add_argument("--recorder-start-delay-s", type=float, default=0.0)
    parser.add_argument("--max-recording-bytes", type=int, default=daemon.MAX_RECORDING_BYTES)
    parser.add_argument("--typing-delay-s", type=float, default=0.0)
    parser.add_argument("--typing-failures", type=int, default=0)
    parser.add_argument("--pipeline-crashes", type=int, default=0)
    parser.add_argument("--installed-recorder", action="store_true",
                        help="record with the recorder found on PATH, as `votype daemon` does")
    args = parser.parse_args()

    root = ConfigRoot(args.root)
    daemon.catch_termination_signals()
    try:
        listener = daemon.bind_socket(root.path)
    except daemon.DaemonAlreadyRunning as exc:
        print(f"votype: {exc}", file=sys.stderr)
        return 1
    api_key_file = args.out_dir / "client_api_key"
    api_key_file.write_text("test-key\n")
    if not args.no_settings:
        settings.save(root, settings.Settings(
            primary_asr=args.primary_asr, secondary_asr=args.secondary_asr, secondary_asr_on=True,
            polishing_endpoint=args.polishing_endpoint, polish_enabled=True,
            polishing_model=args.polishing_model, api_key_file=str(api_key_file),
        ))
    page = SettingsPage(root).start()
    (args.out_dir / "settings_page_url").write_text(page.url)
    recorder_argv = [sys.executable, "-m", "tests.thin.fake_recorder", "--mode", args.recorder_mode,
                     "--start-delay-s", str(args.recorder_start_delay_s)]
    with sigterm_held_for_children():  # see fake_recorder.py: a stop never meets a fake still starting
        recorder = SubprocessRecorder(None if args.installed_recorder else recorder_argv)
    notifier = FakeNotifier(args.out_dir / "notified.jsonl")
    components = daemon.Components(
        recorder=recorder,
        transcriber=crashing_first(daemon.pipeline_transcriber(root, None, notifier), args.pipeline_crashes),
        typer=FakeTyper(args.out_dir / "typed.jsonl", args.typing_delay_s, args.typing_failures),
        notifier=notifier,
        load_settings=lambda: settings.load(root),
        settings_page_url=page.url,
    )
    core = daemon.Daemon(root, components, max_recording_bytes=args.max_recording_bytes)
    print("ready", flush=True)
    return daemon.serve(listener, core, daemon.wait_for_termination_signal)


if __name__ == "__main__":
    sys.exit(main())
