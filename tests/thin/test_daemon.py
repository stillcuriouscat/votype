"""Black-box tests for the daemon: a real daemon process per test, driven over its socket.

Each daemon gets a random config root (so a unique socket name), a fake recorder
subprocess, the real pipeline against fake HTTP services, and file-backed fake
typer/notifier (see daemon_harness.py).
"""

import csv
import json
import os
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import pytest

from tests.thin.conftest import LONG_PRIMARY, asr_reply, polish_reply
from votype import __version__, cli, daemon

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


def is_alive(pid: int) -> bool:
    """True if pid exists and is not a zombie (orphans may be reparented to a non-reaping PID 1)."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return False
    return stat.rsplit(")", 1)[1].split()[0] != "Z"


def live_recorders(root: Path) -> list[int]:
    """PIDs of live fake recorders writing into this config root."""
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


def read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


@dataclass
class DaemonUnderTest:
    root: Path
    out_dir: Path
    process: subprocess.Popen

    def send(self, command: str) -> dict:
        return daemon.send_command(self.root, command)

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


@pytest.fixture
def start_daemon(fake_service, tmp_path):
    """Factory: start_daemon(root=None, polish_delay_s=0, ...) -> DaemonUnderTest (already answering)."""
    processes = []
    roots = []

    def start(root=None, *, primary_reply=None, secondary_reply=None, polished="打好的字。", primary_delay_s=0.0,
              polish_delay_s=0.0, typing_delay_s=0.0, recorder_mode="tone", max_recording_bytes=None,
              expect_ready=True):
        root = root or tmp_path / f"root-{len(processes)}"
        out_dir = tmp_path / f"out-{len(processes)}"
        out_dir.mkdir()
        primary = fake_service(primary_reply or asr_reply(LONG_PRIMARY), delay_s=primary_delay_s)
        secondary = fake_service(secondary_reply or asr_reply("secondary text"))
        polishing = fake_service(polish_reply(polished), delay_s=polish_delay_s)
        argv = [sys.executable, "-m", "tests.thin.daemon_harness", "--root", str(root),
                "--primary-asr", primary.base_url, "--secondary-asr", secondary.base_url,
                "--polishing-endpoint", polishing.base_url, "--out-dir", str(out_dir)]
        argv += ["--recorder-mode", recorder_mode, "--typing-delay-s", str(typing_delay_s)]
        if max_recording_bytes is not None:
            argv += ["--max-recording-bytes", str(max_recording_bytes)]
        process = subprocess.Popen(argv, cwd=REPO_ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        processes.append(process)
        roots.append(root)
        under_test = DaemonUnderTest(root, out_dir, process)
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


# --- happy path -------------------------------------------------------------

def test_toggle_twice_types_polished_text(start_daemon):
    under_test = start_daemon(polished="你好，世界。")

    toggle_round(under_test)

    assert under_test.typed == ["你好，世界。"]
    assert live_recorders(under_test.root) == []


def test_recording_lands_in_config_root_and_csv(start_daemon):
    under_test = start_daemon(polished="终。")

    toggle_round(under_test)

    recordings = sorted(under_test.root.glob("recording_*.wav"))
    assert len(recordings) == 1
    assert recordings[0].stat().st_size > 44
    with open(under_test.root / "transcriptions.csv", newline="", encoding="utf-8") as f:
        rows = list(csv.reader(f))
    assert len(rows) == 2
    assert Path(rows[1][1]) == recordings[0].resolve()
    assert rows[1][2:6] == [LONG_PRIMARY, "secondary text", "终。", "test-model"]


def test_status_reports_recording_state_and_polishing_model(start_daemon):
    under_test = start_daemon()

    idle = under_test.send("status")
    under_test.send("toggle")
    recording = under_test.send("status")

    assert idle["status"] == "idle" and idle["polishing_model"] == "test-model"
    assert idle["recorder_pid"] is None
    assert recording["status"] == "recording"
    assert is_alive(recording["recorder_pid"])


def test_unknown_command_is_rejected(start_daemon):
    under_test = start_daemon()

    reply = under_test.send("explode")

    assert reply["ok"] is False
    assert under_test.status() == "idle"


# --- single instance ----------------------------------------------------------

def test_second_daemon_on_same_root_exits_with_error(start_daemon):
    first = start_daemon()

    second = start_daemon(root=first.root, expect_ready=False)
    _out, err = second.process.communicate(timeout=10)

    assert second.process.returncode == 1
    assert "already running" in err
    assert first.status() == "idle"


def test_second_daemon_via_cli_exits_before_anything_else(start_daemon):
    first = start_daemon()

    result = subprocess.run(
        [sys.executable, "-m", "votype", "--root", str(first.root), "daemon", "--no-tray"],
        cwd=REPO_ROOT, capture_output=True, text=True, timeout=30,
    )

    assert result.returncode == 1
    assert "already running" in result.stderr
    assert first.status() == "idle"


def test_daemons_on_different_roots_run_side_by_side(start_daemon):
    first = start_daemon()
    second = start_daemon()

    first.send("toggle")

    assert first.status() == "recording"
    assert second.status() == "idle"


def test_kill_9_mid_recording_then_immediate_restart(start_daemon):
    under_test = start_daemon()
    under_test.send("toggle")
    recorder_pid = under_test.send("status")["recorder_pid"]

    under_test.process.kill()
    under_test.process.wait(timeout=10)
    restarted = start_daemon(root=under_test.root)

    assert restarted.status() == "idle"  # Recording state lived only in the dead daemon's memory
    wait_for(lambda: not is_alive(recorder_pid), timeout=5)
    assert live_recorders(under_test.root) == []
    toggle_round(restarted)
    assert restarted.typed == ["打好的字。"]


def test_sigterm_mid_recording_stops_recorder(start_daemon):
    under_test = start_daemon()
    under_test.send("toggle")
    recorder_pid = under_test.send("status")["recorder_pid"]

    under_test.process.terminate()
    under_test.process.wait(timeout=10)

    assert under_test.process.returncode == 0
    wait_for(lambda: not is_alive(recorder_pid), timeout=5)
    with pytest.raises(daemon.DaemonNotRunning):
        under_test.send("status")


# --- busy guard and races -------------------------------------------------------

def test_toggle_while_polishing_is_refused(start_daemon):
    under_test = start_daemon(polish_delay_s=1.5)
    under_test.send("toggle")
    under_test.send("toggle")
    wait_for(lambda: under_test.status() == "polishing")

    reply = under_test.send("toggle")

    assert reply["ok"] is False
    assert reply["status"] == "polishing"
    assert live_recorders(under_test.root) == []
    assert any("processing" in n["message"].lower() for n in under_test.notified)
    under_test.wait_idle()
    assert under_test.typed == ["打好的字。"]
    assert len(list(under_test.root.glob("recording_*.wav"))) == 1


def test_toggle_while_processing_is_refused(start_daemon):
    """Regression (phantom recording, 2026-03-10): a toggle while the ASR services were still working
    started a new Recording. Only the Polish stage was guarded."""
    under_test = start_daemon(primary_delay_s=1.5)
    under_test.send("toggle")
    under_test.send("toggle")
    assert under_test.status() == "processing"

    reply = under_test.send("toggle")

    assert reply["ok"] is False
    assert reply["status"] == "processing"
    assert live_recorders(under_test.root) == []
    assert any("processing" in n["message"].lower() for n in under_test.notified)
    under_test.wait_idle()
    assert under_test.typed == ["打好的字。"]
    assert len(list(under_test.root.glob("recording_*.wav"))) == 1


def test_status_returns_to_idle_only_after_typing(start_daemon):
    """Regression (2026-03-10): the tray turned idle (grey) before the text was typed, so the next
    hotkey press looked allowed while the previous Recording was still being typed."""
    under_test = start_daemon(typing_delay_s=1.0)
    under_test.send("toggle")
    under_test.send("toggle")

    wait_for(lambda: under_test.status() == "idle")

    assert under_test.typed == ["打好的字。"]


def test_rapid_concurrent_toggles_settle_without_orphans(start_daemon):
    under_test = start_daemon(polish_delay_s=0.3)
    replies = []

    threads = [threading.Thread(target=lambda: replies.append(under_test.send("toggle"))) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert len(replies) == 8
    wait_for(lambda: under_test.status() in ("idle", "recording"))
    if under_test.status() == "recording":
        under_test.send("toggle")
    under_test.wait_idle()
    assert live_recorders(under_test.root) == []
    recordings = list(under_test.root.glob("recording_*.wav"))
    assert len(under_test.typed) == len(recordings) >= 1


def test_back_to_back_rounds(start_daemon):
    under_test = start_daemon()

    for _ in range(3):
        toggle_round(under_test)

    assert under_test.typed == ["打好的字。"] * 3
    assert len(list(under_test.root.glob("recording_*.wav"))) == 3
    assert live_recorders(under_test.root) == []


# --- failures -------------------------------------------------------------------

def test_recorder_start_failure_notifies_and_stays_idle(start_daemon):
    under_test = start_daemon(recorder_mode="fail")

    reply = under_test.send("toggle")

    assert reply["ok"] is False
    assert under_test.status() == "idle"
    assert any("no microphone" in n["message"] and n["urgent"] for n in under_test.notified)
    assert live_recorders(under_test.root) == []
    assert under_test.typed == []


def test_primary_asr_failure_types_nothing_and_returns_to_idle(start_daemon):
    under_test = start_daemon(primary_reply=lambda _request: (500, {"error": "boom"}))

    toggle_round(under_test)

    assert under_test.typed == []
    assert len(under_test.notified) == 1  # reported once, by the pipeline
    assert "primary ASR service" in under_test.notified[0]["message"]
    assert len(list(under_test.root.glob("recording_*.wav"))) == 1  # Recording kept


def test_polish_failure_types_primary_text_and_reports_once(start_daemon):
    under_test = start_daemon(polished="这是一个远远超过两倍长度的回答，会触发长度守卫" * 2)

    toggle_round(under_test)

    assert under_test.typed == [LONG_PRIMARY]
    assert len(under_test.notified) == 1
    assert "length guard" in under_test.notified[0]["message"]


@pytest.mark.parametrize("empty", ["", "  "])
def test_empty_polish_output_types_primary_text_and_reports_once(empty, start_daemon):
    """An empty Polish reply must not be mistaken for silence: the utterance would be lost."""
    under_test = start_daemon(polished=empty)

    toggle_round(under_test)

    assert under_test.typed == [LONG_PRIMARY]
    assert len(under_test.notified) == 1, under_test.notified
    assert "Polishing endpoint" in under_test.notified[0]["message"]
    assert "empty output" in (under_test.root / "errors.log").read_text(encoding="utf-8")


def test_multi_line_polish_output_reaches_the_typer_with_its_line_breaks(start_daemon):
    """The typer gets the paragraphs as they are; it pastes them so no line break acts as Enter."""
    under_test = start_daemon(polished="打好\n的字。")

    toggle_round(under_test)

    assert under_test.typed == ["打好\n的字。"]
    assert under_test.notified == []


def test_silence_types_nothing_and_reports_nothing(start_daemon):
    under_test = start_daemon(primary_reply=asr_reply(""))

    toggle_round(under_test)

    assert under_test.typed == []
    assert under_test.notified == []


def test_short_transcript_types_primary_without_polish(start_daemon):
    """A primary text under 15 characters is typed as is; the daemon never enters polishing."""
    under_test = start_daemon(primary_reply=asr_reply("好的，可以。"),
                              secondary_reply=asr_reply("Okay, that works for me."))

    toggle_round(under_test)

    assert under_test.typed == ["好的，可以。"]
    assert under_test.notified == []
    with open(under_test.root / "transcriptions.csv", newline="", encoding="utf-8") as f:
        row = list(csv.DictReader(f))[0]
    assert (row["secondary_asr"], row["post_processor"], row["polish"]) == ("Okay, that works for me.", "", "short")


def test_punctuation_only_primary_is_silence_whatever_the_secondary_says(start_daemon):
    under_test = start_daemon(primary_reply=asr_reply("。"), secondary_reply=asr_reply("謝謝觀看"))

    toggle_round(under_test)

    assert under_test.typed == []
    assert under_test.notified == []


def test_dead_microphone_is_reported_once_and_types_nothing(start_daemon):
    """The recorder delivers digital zero (wireless mic switched off): say so, call no service."""
    under_test = start_daemon(recorder_mode="zeros")

    toggle_round(under_test)

    assert under_test.typed == []
    assert len(under_test.notified) == 1, under_test.notified
    assert "Microphone delivered no signal" in under_test.notified[0]["message"]
    assert under_test.notified[0]["urgent"]
    assert "Microphone delivered no signal" in (under_test.root / "errors.log").read_text(encoding="utf-8")
    assert len(list(under_test.root.glob("recording_*.wav"))) == 1  # Recording kept


def test_recorder_dying_mid_recording_reports_its_error(start_daemon):
    """The recorder exits on its own while recording: report its exit code and stderr, type nothing."""
    under_test = start_daemon(recorder_mode="dies")
    assert under_test.send("toggle")["ok"]
    wait_for(lambda: live_recorders(under_test.root) == [])

    reply = under_test.send("toggle")

    assert reply["ok"] is False
    assert under_test.status() == "idle"
    assert under_test.typed == []
    assert len(under_test.notified) == 1, under_test.notified
    message = under_test.notified[0]["message"]
    assert "stopped while recording" in message and "code 3" in message and "device disappeared" in message
    assert under_test.notified[0]["urgent"]
    assert message in (under_test.root / "errors.log").read_text(encoding="utf-8")
    toggle_round(start_daemon())  # an unrelated daemon still works: nothing global was left behind


def test_recorder_failing_as_it_is_stopped_is_reported_once_and_not_processed(start_daemon):
    """Regression (2026-10-05, bd voice_input-yoh): a recorder that exited with code 3 in the moment the
    second toggle stopped it was taken for a normal stop, so its failure went unreported and the
    Recording went through the pipeline (seen as a flaky test_recorder_dying_mid_recording_reports_its_error)."""
    under_test = start_daemon(recorder_mode="dies-on-stop")
    assert under_test.send("toggle")["ok"]
    assert under_test.status() == "recording"

    reply = under_test.send("toggle")

    assert reply["ok"] is False
    assert under_test.status() == "idle"
    assert under_test.typed == []
    assert len(under_test.notified) == 1, under_test.notified
    message = under_test.notified[0]["message"]
    assert "stopped while recording" in message and "code 3" in message and "device disappeared" in message
    assert message in (under_test.root / "errors.log").read_text(encoding="utf-8")
    assert not (under_test.root / "transcriptions.csv").exists()  # the Recording was not processed


# --- retention ------------------------------------------------------------------

def test_oldest_recordings_deleted_when_over_cap(start_daemon, tmp_path):
    root = tmp_path / "retention-root"
    root.mkdir()
    old = []
    for i in range(3):
        path = root / f"recording_2020010{i + 1}_000000.wav"
        path.write_bytes(b"\0" * 100_000)
        os.utime(path, (1_600_000_000 + i, 1_600_000_000 + i))
        old.append(path)
    under_test = start_daemon(root=root, max_recording_bytes=250_000)

    toggle_round(under_test)

    remaining = sorted(p.name for p in root.glob("recording_*.wav"))
    assert old[0].name not in remaining
    assert old[1].name in remaining and old[2].name in remaining
    assert len(remaining) == 3  # the new Recording is kept


# --- CLI ------------------------------------------------------------------------

def test_cli_status_and_toggle(start_daemon, capsys):
    under_test = start_daemon()

    assert cli.main(["--root", str(under_test.root), "status"]) == 0
    status_out = capsys.readouterr().out
    assert cli.main(["--root", str(under_test.root), "toggle"]) == 0
    toggle_out = capsys.readouterr().out

    assert "Daemon: idle" in status_out
    assert f"Daemon version: {__version__}\n" in status_out
    assert "Polishing model: test-model" in status_out
    assert "channel=development" in status_out
    assert "recording" in toggle_out.lower()
    assert under_test.status() == "recording"


def test_cli_status_flags_a_daemon_that_reports_no_version(tmp_path, capsys):
    """A daemon from before version reporting (2.0.0~git20261002152536.f3632e2) replies without "version"."""
    root = tmp_path / "old-daemon"
    listener = daemon.bind_socket(root)

    def answer_once():
        connection, _ = listener.accept()
        with connection:
            connection.recv(4096)
            connection.sendall(json.dumps({"ok": True, "status": "idle", "recorder_pid": None,
                                           "polishing_model": "m", "root": str(root),
                                           "channel": "development"}).encode() + b"\n")

    server = threading.Thread(target=answer_once)
    server.start()
    try:
        exit_code = cli.main(["--root", str(root), "status"])
    finally:
        server.join(timeout=5)
        listener.close()

    out = capsys.readouterr().out
    assert exit_code == 0
    assert f"Daemon version: unknown (older than this votype {__version__}; restart the daemon)" in out


def test_cli_status_without_daemon_is_clear(tmp_path, capsys):
    exit_code = cli.main(["--root", str(tmp_path / "nobody-home"), "status"])

    out = capsys.readouterr().out
    assert exit_code == 1
    assert "Daemon: not running" in out
    assert "Polishing model: gpt-5.6-terra" in out


def test_cli_toggle_without_daemon_is_clear(tmp_path, capsys):
    exit_code = cli.main(["--root", str(tmp_path / "nobody-home"), "toggle"])

    assert exit_code == 1
    assert "not running" in capsys.readouterr().err
