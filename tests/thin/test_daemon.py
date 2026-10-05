"""Black-box tests for the daemon: a real daemon process per test, driven over its socket.

Each daemon gets a random config root (so a unique socket name), a fake recorder
subprocess, the real pipeline against fake HTTP services, and file-backed fake
typer/notifier (see daemon_harness.py).
"""

import csv
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import pytest

from tests.thin.conftest import LONG_PRIMARY, FakeService, asr_reply, polish_reply
from tests.thin.daemon_harness import TYPING_FAILURE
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


def training_rows(root: Path) -> list[dict]:
    with open(root / "transcriptions.csv", newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def numbered_text(sentence: str, length: int) -> str:
    """`length` characters of numbered sentences: any cut, anywhere, changes the text."""
    text, i = "", 0
    while len(text) < length:
        i += 1
        text += sentence.format(i)
    return text[:length]


def open_fds(pid: int) -> int:
    return len(os.listdir(f"/proc/{pid}/fd"))


def threads(pid: int) -> int:
    return len(os.listdir(f"/proc/{pid}/task"))


def raw_exchange(root: Path, payload: bytes) -> bytes | None:
    """Send raw bytes to the daemon's socket; its reply, or None if it hung up before replying."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(10)
        client.connect(daemon.socket_name(root))
        try:
            client.sendall(payload)
            client.shutdown(socket.SHUT_WR)
            reply = b""
            while chunk := client.recv(4096):
                reply += chunk
        except (BrokenPipeError, ConnectionResetError):
            return None
    return reply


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
              typing_failures=0, pipeline_crashes=0, extra_env=None, expect_ready=True):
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
        if max_recording_bytes is not None:
            argv += ["--max-recording-bytes", str(max_recording_bytes)]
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
    row = training_rows(under_test.root)[0]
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
    message = under_test.only_report()
    assert "stopped while recording" in message and "code 3" in message and "device disappeared" in message
    toggle_round(start_daemon())  # an unrelated daemon still works: nothing global was left behind


def test_typing_failure_reports_the_full_text_and_the_next_recording_works(start_daemon):
    """Regression (Production errors.log 2026-10-04 17:25:53, "Could not type the text (xdotool
    getactivewindow failed ...)"): the text that could not be typed must not be lost. The one
    notification and errors.log carry it in full, the CSV keeps it, and the next Recording is typed."""
    polished = "这句话没能打进窗口，但它的全文必须出现在通知、错误日志和训练数据里。"
    under_test = start_daemon(polished=polished, typing_failures=1)

    toggle_round(under_test)

    assert under_test.typed == []
    message = under_test.only_report()
    assert "Could not type the text" in message and TYPING_FAILURE in message and polished in message
    assert [row["polished"] for row in training_rows(under_test.root)] == [polished]
    toggle_round(under_test)
    assert under_test.typed == [polished]


@pytest.mark.parametrize("recorder_mode", ["empty", "no-file"])
def test_empty_or_missing_recording_is_reported_and_types_nothing(start_daemon, recorder_mode):
    """The recorder left a WAV header with no audio, or no file at all: say so once, call no service."""
    under_test = start_daemon(recorder_mode=recorder_mode)

    toggle_round(under_test)

    assert under_test.typed == []
    assert "Recording is empty" in under_test.only_report()
    assert under_test.primary.requests == [] and under_test.secondary.requests == []
    assert under_test.polishing.requests == []


def test_unexpected_pipeline_error_is_reported_once_and_the_next_recording_works(start_daemon):
    """The last guard in Daemon._process (old: BT#6 "all error paths reset to idle", 2026-03-19): an
    unexpected bug anywhere in the pipeline must not leave the daemon in processing, where every
    later hotkey press is refused with "Still processing". Reported like every failure (R3):
    one notification and errors.log."""
    under_test = start_daemon(pipeline_crashes=1)

    toggle_round(under_test)

    assert under_test.typed == []
    message = under_test.only_report()
    assert "Internal error" in message and "unexpected bug in the pipeline" in message
    toggle_round(under_test)
    assert under_test.typed == ["打好的字。"]


def test_previous_secondary_text_never_reaches_the_next_polish_request(start_daemon):
    """Regression (d371c79, 2026-03-13): when the secondary ASR service failed, the previous
    Recording's secondary text was merged into the next one."""
    secondary_replies = iter([(200, {"text": "first english"}), (500, {"error": "down"})])
    under_test = start_daemon(secondary_reply=lambda _request: next(secondary_replies))

    toggle_round(under_test)
    toggle_round(under_test)

    first, second = (request.json()["messages"][1]["content"] for request in under_test.polishing.requests)
    assert first == f"Chinese ASR: {LONG_PRIMARY}\nEnglish ASR: first english"
    assert second == f"Chinese ASR: {LONG_PRIMARY}"
    assert under_test.typed == ["打好的字。"] * 2


def test_long_text_is_polished_typed_and_stored_in_full(start_daemon):
    """Regression (51c32fd, 2026-03-13): a max_text_len of 200 silently skipped Polish for long speech;
    (a3i, 2026-04-14): logs cut at 120 characters hid the cause. Lengths of the a3i incident: primary
    2250, secondary 2373, polished about 2000 characters."""
    primary = numbered_text("这是第{}句很长的主识别文本，", 2250)
    secondary = numbered_text("This is English sentence number {}. ", 2373)
    polished = numbered_text("这是润色后的第{}句。", 2000)
    under_test = start_daemon(primary_reply=asr_reply(primary), secondary_reply=asr_reply(secondary),
                              polished=polished)

    toggle_round(under_test)

    assert len(under_test.polishing.requests) == 1
    user = under_test.polishing.requests[0].json()["messages"][1]["content"]
    assert user == f"Chinese ASR: {primary}\nEnglish ASR: {secondary.strip()}"
    assert under_test.typed == [polished]
    row = training_rows(under_test.root)[0]
    assert (row["primary_asr"], row["secondary_asr"], row["polished"]) == (primary, secondary.strip(), polished)
    assert under_test.notified == []


# --- robustness -------------------------------------------------------------------

@pytest.mark.parametrize("payload", [
    b"not json\n",
    b"\xff\xfe garbage\n",
    b"[1, 2]\n",
    b'"toggle"\n',
    b'{"command": null}\n',
    b"\n",
    b"x" * 100_000,  # a line far longer than a request may be, never terminated
], ids=["not-json", "invalid-utf8", "json-list", "json-string", "null-command", "empty-line", "huge-line"])
def test_malformed_request_is_refused_and_the_daemon_keeps_working(start_daemon, payload):
    """Old BT#9 (2026-03-19): a garbled request (say, from an older CLI during an upgrade) gets an
    error reply and never takes the daemon down."""
    under_test = start_daemon()

    reply = raw_exchange(under_test.root, payload)

    if reply is not None:  # the daemon may hang up on a huge request before reading all of it
        assert json.loads(reply)["ok"] is False
    assert under_test.process.poll() is None
    assert under_test.status() == "idle"
    toggle_round(under_test)
    assert under_test.typed == ["打好的字。"]


def test_a_client_that_sends_nothing_does_not_block_the_hotkey(start_daemon):
    under_test = start_daemon()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as silent:
        silent.connect(daemon.socket_name(under_test.root))

        started = time.monotonic()
        reply = under_test.send("toggle")
        took = time.monotonic() - started

    assert reply["ok"] and reply["status"] == "recording"
    assert took < 1.0, f"toggle took {took:.2f}s behind a silent client"


def test_hotkey_and_status_answer_promptly(start_daemon):
    """Old TestPerformance::test_ping_response_time: the hotkey must feel instant."""
    under_test = start_daemon()

    timings = {}
    for name, command in (("status", "status"), ("start", "toggle"), ("stop", "toggle")):
        started = time.monotonic()
        assert under_test.send(command)["ok"]
        timings[name] = time.monotonic() - started
    under_test.wait_idle()

    assert timings["status"] < 0.2 and timings["start"] < 1.0 and timings["stop"] < 1.0, timings


MANY_ROUNDS = 15


def test_many_recordings_leak_no_file_descriptors_or_threads(start_daemon):
    """Old TestPerformance::test_repeated_toggle_no_memory_leak: every Recording starts a recorder
    process, a pipeline thread, HTTP connections and files; a daemon that runs for weeks gives all
    of them back."""
    under_test = start_daemon()
    pid = under_test.process.pid
    toggle_round(under_test)  # lazily created state (sqlite, thread pools) exists from here on
    time.sleep(0.5)
    fds_before, threads_before = open_fds(pid), threads(pid)

    for _ in range(MANY_ROUNDS):
        toggle_round(under_test)

    try:
        wait_for(lambda: open_fds(pid) <= fds_before + 2 and threads(pid) <= threads_before + 2, timeout=5)
    except AssertionError:
        pytest.fail(f"after {MANY_ROUNDS} Recordings: fds {fds_before} -> {open_fds(pid)}, "
                    f"threads {threads_before} -> {threads(pid)}")
    assert under_test.typed == ["打好的字。"] * (MANY_ROUNDS + 1)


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


def test_hung_daemon_gives_a_clear_answer_instead_of_hanging(tmp_path):
    """Old test_daemon_not_responsive (2026-03-19): a daemon that accepts connections but never
    answers. `status` and `toggle` give up after the client timeout and say so."""
    root = tmp_path / "hung"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as hung:
        hung.bind(daemon.socket_name(root))
        hung.listen()  # connections queue up; nobody ever accepts or answers them
        started = time.monotonic()
        clients = {command: subprocess.Popen([sys.executable, "-m", "votype", "--root", str(root), command],
                                             cwd=REPO_ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                   for command in ("status", "toggle")}
        for command, client in clients.items():
            out, err = client.communicate(timeout=30)
            took = time.monotonic() - started

            assert client.returncode == 1, command
            assert took < daemon.CLIENT_TIMEOUT_S + 3, f"{command} took {took:.1f}s"
            assert "not responding" in out + err, (command, out, err)


# --- failure paths decided by the user (2026-10-05: 5a, 6a, 7a) ------------------------------

def test_missing_api_key_file_is_a_polish_failure(start_daemon):
    """Decision 5a: the API key file is missing. Before: the whole Recording was dropped (no ASR request,
    no CSV row, nothing typed). Now as any Polish failure: the primary text is typed, reported once."""
    under_test = start_daemon()
    key_file = under_test.out_dir / "client_api_key"
    key_file.unlink()

    toggle_round(under_test)

    assert under_test.typed == [LONG_PRIMARY]
    message = under_test.only_report()
    assert "Polishing endpoint" in message and str(key_file) in message
    assert "Using the primary ASR text unpolished." in message
    assert under_test.polishing.requests == []
    row = training_rows(under_test.root)[0]
    assert (row["primary_asr"], row["polished"], row["failed_step"]) == (LONG_PRIMARY, LONG_PRIMARY, "polish")


def test_empty_api_key_file_is_a_polish_failure(start_daemon):
    under_test = start_daemon()
    key_file = under_test.out_dir / "client_api_key"
    key_file.write_text("\n")

    toggle_round(under_test)

    assert under_test.typed == [LONG_PRIMARY]
    message = under_test.only_report()
    assert "empty" in message and str(key_file) in message
    assert under_test.polishing.requests == []


def test_short_transcript_needs_no_api_key(start_daemon):
    under_test = start_daemon(primary_reply=asr_reply("好的，可以。"))
    (under_test.out_dir / "client_api_key").unlink()

    toggle_round(under_test)

    assert under_test.typed == ["好的，可以。"]
    assert under_test.notified == []


def test_daemon_starts_without_an_api_key_file(tmp_path):
    """A missing key no longer stops the daemon: it would make the hotkey useless even for Polish off and
    Short Transcripts, and the hotkey's automatic start (decision 4b) would fail every time."""
    root = tmp_path / "no-key-root"
    process = subprocess.Popen([sys.executable, "-m", "votype", "--root", str(root), "daemon", "--no-tray",
                                "--api-key-file", str(tmp_path / "missing-key")],
                               cwd=REPO_ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        wait_for(lambda: process.poll() is not None or daemon_answers(root), timeout=STARTUP_TIMEOUT_S)
        assert process.poll() is None, process.communicate(timeout=10)
        assert daemon.send_command(root, "status")["status"] == "idle"
    finally:
        process.terminate()
        process.communicate(timeout=10)


def daemon_answers(root: Path) -> bool:
    try:
        daemon.send_command(root, "status")
    except daemon.DaemonNotRunning:
        return False
    return True


def corrupt(path: Path) -> None:
    path.write_bytes(b"this is not an SQLite database, it was damaged" * 100)


def test_damaged_settings_database_refuses_the_hotkey_and_says_how_to_repair(start_daemon):
    """Decision 6a: settings.db is damaged. Before: every Recording failed with "file is not a database",
    naming no file. Now the hotkey refuses to record; the notification names the file and `votype setup`."""
    under_test = start_daemon()
    corrupt(under_test.root / "settings.db")

    reply = under_test.send("toggle")

    assert reply["ok"] is False
    assert under_test.status() == "idle"
    assert live_recorders(under_test.root) == []
    assert list(under_test.root.glob("recording_*.wav")) == []
    message = under_test.only_report()
    assert str(under_test.root / "settings.db") in message and "votype setup" in message
    assert reply["message"] == message


def test_settings_database_damaged_while_recording_types_nothing_and_says_how_to_repair(start_daemon):
    under_test = start_daemon()
    assert under_test.send("toggle")["ok"]
    corrupt(under_test.root / "settings.db")

    under_test.send("toggle")
    under_test.wait_idle()

    assert under_test.typed == []
    message = under_test.only_report()
    assert str(under_test.root / "settings.db") in message and "votype setup" in message
    assert len(list(under_test.root.glob("recording_*.wav"))) == 1  # the Recording is kept


def test_unwritable_config_root_still_types_and_says_what_was_not_saved(start_daemon, tmp_path):
    """Decision 7a: the config root cannot be written (permissions here; a full disk alike). Before:
    nothing was typed and the cause was lost (writing errors.log failed too). Now the text is typed;
    the notifications say the Recording and the Training data row were not saved, and why."""
    runtime_dir = tmp_path / "runtime"
    runtime_dir.mkdir()
    under_test = start_daemon(polished="照样打出来的字。", extra_env={"XDG_RUNTIME_DIR": str(runtime_dir)})
    under_test.root.chmod(0o555)
    try:
        toggle_round(under_test)
        contents = sorted(p.name for p in under_test.root.iterdir())
    finally:
        under_test.root.chmod(0o755)

    assert under_test.typed == ["照样打出来的字。"]
    messages = [n["message"] for n in under_test.notified]
    assert all(n["urgent"] for n in under_test.notified)
    assert any("Recording" in m and "not saved" in m and "Permission denied" in m for m in messages), messages
    assert any("Training data" in m and "not saved" in m and "Permission denied" in m for m in messages), messages
    assert all("errors.log" in m for m in messages), messages  # each one also says the log could not be written
    assert contents == ["settings.db"]
    assert list(runtime_dir.iterdir()) == []  # the temporary Recording is gone


# --- decision 8a (2026-10-05): a Recording interrupted by its recorder is still typed --------
# Conflicts, awaiting the user's approval (kept unchanged, they fail on this branch):
#   test_recorder_dying_mid_recording_reports_its_error
#   test_recorder_failing_as_it_is_stopped_is_reported_once_and_not_processed

def stop_after_recorder_exit(under_test: DaemonUnderTest) -> dict:
    assert under_test.send("toggle")["ok"]
    wait_for(lambda: live_recorders(under_test.root) == [])
    reply = under_test.send("toggle")
    under_test.wait_idle()
    return reply


def test_recording_interrupted_by_the_recorder_is_typed_and_reported(start_daemon):
    """Decision 8a: the recorder exits while recording (microphone unplugged). What it recorded is
    transcribed and typed, and one notification says the Recording was interrupted and why."""
    under_test = start_daemon(recorder_mode="dies", polished="录到一半也照样打出来。")

    reply = stop_after_recorder_exit(under_test)

    assert reply["ok"] is True and reply["status"] == "processing"
    assert under_test.typed == ["录到一半也照样打出来。"]
    message = under_test.only_report()
    assert "Recording interrupted" in message
    assert "code 3" in message and "device disappeared" in message
    assert [row["polished"] for row in training_rows(under_test.root)] == ["录到一半也照样打出来。"]
    assert len(list(under_test.root.glob("recording_*.wav"))) == 1


def test_recorder_failing_as_it_is_stopped_is_typed_and_reported(start_daemon):
    """Decision 8a for f754e1f's case: the recorder fails in the moment it is stopped; its file is
    transcribed and typed, and the failure is reported once."""
    under_test = start_daemon(recorder_mode="dies-on-stop", polished="停的时候出错也照样打。")
    assert under_test.send("toggle")["ok"]

    reply = under_test.send("toggle")
    under_test.wait_idle()

    assert reply["ok"] is True
    assert under_test.typed == ["停的时候出错也照样打。"]
    message = under_test.only_report()
    assert "Recording interrupted" in message and "code 3" in message and "device disappeared" in message


def test_recorder_exiting_before_any_audio_types_nothing_and_reports_once(start_daemon):
    """Nothing was recorded before the recorder exited: one notification with the recorder's reason,
    no service called (not a second "Recording is empty")."""
    under_test = start_daemon(recorder_mode="dies-empty")

    reply = stop_after_recorder_exit(under_test)

    assert reply["ok"] is False
    assert under_test.typed == []
    message = under_test.only_report()
    assert "code 3" in message and "device disappeared" in message and "Nothing was typed" in message
    assert under_test.primary.requests == [] and under_test.polishing.requests == []


def test_interrupted_recording_of_digital_zero_reports_both_and_types_nothing(start_daemon):
    """The dead-microphone rule still applies to what was recorded: an interrupted Recording of
    digital zero types nothing and calls no service; both facts are reported."""
    under_test = start_daemon(recorder_mode="dies-zeros")

    stop_after_recorder_exit(under_test)

    assert under_test.typed == []
    messages = [n["message"] for n in under_test.notified]
    assert len(messages) == 2, messages
    assert "Recording interrupted" in messages[0] and "device disappeared" in messages[0]
    assert "Microphone delivered no signal" in messages[1]
    assert under_test.primary.requests == []
