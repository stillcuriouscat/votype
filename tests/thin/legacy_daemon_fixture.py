"""The old daemon fixture (tests/thin/daemon_harness.py: in-process Daemon with a fake recorder, typer and
notifier), kept only for the modules not yet converted to black-box tests, which import it through
tests/thin/test_daemon.py (test_cli_commands.py, test_phoneme_polish.py). The final cleanup removes it
together with daemon_harness.py.

It talks to the daemon with tests/daemon_protocol.py (the same protocol, no votype import).
"""

import json
import os
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import pytest

from tests import daemon_protocol
from tests.fake_http import FakeService, asr_reply, polish_reply
from tests.session_daemon import LONG_PRIMARY, is_alive
from tests.session_daemon import live_recorders as live_real_recorders

REPO_ROOT = Path(__file__).resolve().parents[2]
STARTUP_TIMEOUT_S = 10.0
SETTLE_TIMEOUT_S = 10.0
RECORDER_MARKER = "tests.thin.fake_recorder"


def wait_for(predicate, timeout=SETTLE_TIMEOUT_S, interval=0.02):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    raise AssertionError(f"condition not met within {timeout}s")


def live_fake_recorders(root: Path) -> list[int]:
    """PIDs of live fake recorders (tests/thin/fake_recorder.py) writing into this config root."""
    pids = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            cmdline = (entry / "cmdline").read_bytes().decode("utf-8", "replace")
        except OSError:
            continue
        if RECORDER_MARKER in cmdline and str(root) in cmdline and is_alive(int(entry.name)):
            pids.append(int(entry.name))
    return pids


def live_recorders(root: Path) -> list[int]:
    """PIDs of live recorders of this config root: real ones (pw-record, arecord) and the old fake one."""
    return sorted(set(live_real_recorders(root)) | set(live_fake_recorders(root)))


def read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


@dataclass
class DaemonUnderTest:
    root: Path
    out_dir: Path
    process: subprocess.Popen
    primary: FakeService
    secondary: FakeService
    polishing: FakeService

    def send(self, command: str) -> dict:
        return daemon_protocol.send(self.root, command)

    def status(self) -> str:
        return self.send("status")["status"]

    @property
    def typed(self) -> list[str]:
        return [record["text"] for record in read_jsonl(self.out_dir / "typed.jsonl")]

    @property
    def notified(self) -> list[dict]:
        return read_jsonl(self.out_dir / "notified.jsonl")

    def wait_idle(self) -> None:
        wait_for(lambda: self.status() == "idle")

    def only_report(self) -> str:
        """The one failure reported so far: urgent, and written to errors.log as well."""
        notified = self.notified
        assert len(notified) == 1, notified
        assert notified[0]["urgent"]
        message = notified[0]["message"]
        assert message in (self.root / "errors.log").read_text(encoding="utf-8")
        return message


@pytest.fixture
def start_daemon(fake_service, tmp_path):
    """Factory: start_daemon(root=None, polish_delay_s=0, ...) -> DaemonUnderTest (already answering)."""
    processes = []
    roots = []

    def start(root=None, *, primary_reply=None, secondary_reply=None, polished="打好的字。", primary_delay_s=0.0,
              polish_delay_s=0.0, typing_delay_s=0.0, recorder_mode="tone", max_recording_bytes=None,
              typing_failures=0, pipeline_crashes=0, installed_recorder=False, extra_env=None, expect_ready=True,
              no_settings=False):
        root = root or tmp_path / f"root-{len(processes)}"
        out_dir = tmp_path / f"out-{len(processes)}"
        out_dir.mkdir()
        primary = fake_service(primary_reply or asr_reply(LONG_PRIMARY), delay_s=primary_delay_s)
        secondary = fake_service(secondary_reply or asr_reply("secondary text"))
        polishing = fake_service(polish_reply(polished), delay_s=polish_delay_s)
        argv = [sys.executable, "-m", "tests.thin.daemon_harness", "--root", str(root),
                "--primary-asr", primary.base_url, "--secondary-asr", secondary.base_url,
                "--polishing-endpoint", polishing.base_url, "--out-dir", str(out_dir)]
        argv += ["--recorder-mode", recorder_mode, "--typing-delay-s", str(typing_delay_s),
                 "--typing-failures", str(typing_failures), "--pipeline-crashes", str(pipeline_crashes)]
        if no_settings:
            argv.append("--no-settings")
        if max_recording_bytes is not None:
            argv += ["--max-recording-bytes", str(max_recording_bytes)]
        if installed_recorder:
            argv.append("--installed-recorder")
        process = subprocess.Popen(argv, cwd=REPO_ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                   env={**os.environ, **(extra_env or {})})
        processes.append(process)
        roots.append(root)
        under_test = DaemonUnderTest(root, out_dir, process, primary, secondary, polishing)
        if expect_ready:
            wait_for(lambda: process.stdout.readline().strip() == "ready", timeout=STARTUP_TIMEOUT_S)
        return under_test

    yield start
    for process in processes:
        if process.poll() is None:
            process.kill()
        process.communicate(timeout=10)
    for root in roots:
        for pid in live_recorders(root):
            os.kill(pid, signal.SIGKILL)


def toggle_round(under_test: DaemonUnderTest) -> None:
    assert under_test.send("toggle")["ok"]
    assert under_test.status() == "recording"
    assert under_test.send("toggle")["ok"]
    under_test.wait_idle()
