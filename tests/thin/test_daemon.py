"""Black-box tests for the daemon: the real `votype --root R daemon --no-tray` as a process, driven over its
socket (tests/daemon_protocol.py) and through its CLI (tests/votype_cmd.py).

A test that records runs the daemon in a RealSession (tests/session_daemon.py): the real pw-record records
PipeWire's virtual microphone, the real xclip/xdotool paste into a GTK window, the real notify-send reaches
dunst. Only the ASR services and the Polishing endpoint are fakes (tests/fake_http.py).
"""

import csv
import json
import os
import re
import signal
import socket
import subprocess
import threading
import time
from pathlib import Path

import pytest

from tests import daemon_protocol, settings_db, votype_cmd
from tests.blackbox_daemon import daemons  # noqa: F401 - fixture
from tests.fake_http import RawReply, asr_reply
from tests.session_daemon import (  # noqa: F401 - dictation and fixture_wav are fixtures
    LONG_PRIMARY,
    MODEL,
    POLISHED,
    SECONDARY_TEXT,
    SYSTEM_PYTHON,
    TARGET_SCRIPT,
    TARGET_TITLE,
    Dictation,
    dictation,
    execve_delay,
    fixture_wav,
    is_alive,
    live_recorders,
    open_paste_target,
    proc_stat,
    tone,
    training_rows,
    wait_gone,
    write_wav,
)

STARTUP_TIMEOUT_S = 10.0
SIGTERM_BIT = 1 << (signal.SIGTERM - 1)  # in /proc/PID/status ShdPnd
STOP_TIMEOUT_S = 3.0  # the product's wait for a recorder to answer SIGTERM, before SIGKILL


def wait_for(predicate, timeout=10.0, interval=0.02):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    raise AssertionError(f"condition not met within {timeout}s")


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


def version() -> str:
    """The version of the votype under test, as `votype --version` prints it."""
    return votype_cmd.run("--version").stdout.strip().removeprefix("votype ")


def printable_socket_name(root: Path) -> str:
    return "@" + daemon_protocol.socket_name(root)[1:]


def bare_daemon(daemons, fake_service, root: Path, **start_args):  # noqa: F811 - the fixture's factory
    """A daemon outside any desktop session, its settings.db the harness's (fake services)."""
    primary, secondary = fake_service(asr_reply(LONG_PRIMARY)), fake_service(asr_reply(SECONDARY_TEXT))
    polishing = fake_service(asr_reply("unused"))
    key_file = root.parent / f"{root.name}-api-key"
    key_file.write_text("test-key\n")
    settings_db.write_rows(root, settings_db.all_on_rows(primary.base_url, secondary.base_url, polishing.base_url,
                                                         key_file, MODEL))
    return daemons(root, **start_args)


def recording_path(reply: dict) -> Path:
    """The Recording file a toggle that started recording names ("recording to <path>")."""
    assert reply["ok"] and reply["message"].startswith("recording to "), reply
    return Path(reply["message"].removeprefix("recording to "))


# --- happy path -------------------------------------------------------------

def test_toggle_twice_types_polished_text(dictation):
    app = dictation(polished="你好，世界。")

    app.toggle_round()

    assert app.wait_typed(["你好，世界。"])
    assert live_recorders(app.root) == []


def test_recording_lands_in_config_root_and_csv(dictation):
    app = dictation(polished="终。")

    app.toggle_round()

    recordings = app.recordings()
    assert len(recordings) == 1
    assert recordings[0].stat().st_size > 44
    with open(app.root / "transcriptions.csv", newline="", encoding="utf-8") as f:
        rows = list(csv.reader(f))
    assert len(rows) == 2
    assert Path(rows[1][1]) == recordings[0].resolve()
    assert rows[1][2:6] == [LONG_PRIMARY, SECONDARY_TEXT, "终。", MODEL]


def test_status_reports_recording_state_and_polishing_model(dictation):
    app = dictation()

    idle = app.send("status")
    app.send("toggle")
    recording = app.send("status")

    assert idle["status"] == "idle" and idle["polishing_model"] == MODEL
    assert idle["recorder_pid"] is None
    assert recording["status"] == "recording"
    pid = recording["recorder_pid"]
    assert is_alive(pid)
    assert pid in live_recorders(app.root)
    comm, _state, parent = proc_stat(pid)
    assert comm == "pw-record" and parent == daemon_protocol.peer_pid(app.root) == app.daemon.pid
    app.send("toggle")
    app.wait_idle()


def test_unknown_command_is_rejected(daemons, fake_service, tmp_path):  # noqa: F811 - pytest fixture
    daemon = bare_daemon(daemons, fake_service, tmp_path / "root")

    reply = daemon_protocol.send(daemon.root, "explode")

    assert reply["ok"] is False
    assert daemon_protocol.send(daemon.root, "status")["status"] == "idle"


# --- single instance ----------------------------------------------------------

def test_second_daemon_on_same_root_exits_with_error(daemons, fake_service, tmp_path):  # noqa: F811
    first = bare_daemon(daemons, fake_service, tmp_path / "root")

    second = daemons(first.root, expect_ready=False)
    second.process.wait(timeout=10)

    assert second.process.returncode == 1
    assert "already running" in second.stderr()
    assert daemon_protocol.send(first.root, "status")["status"] == "idle"


def test_second_daemon_via_cli_exits_before_anything_else(daemons, fake_service, tmp_path):  # noqa: F811
    first = bare_daemon(daemons, fake_service, tmp_path / "root")

    result = votype_cmd.run("--root", first.root, "daemon", "--no-tray")

    assert result.returncode == 1
    assert "already running" in result.stderr
    assert daemon_protocol.send(first.root, "status")["status"] == "idle"


def test_daemons_on_different_roots_run_side_by_side(dictation):
    first = dictation()
    second = dictation(paste_target=False)

    first.send("toggle")

    assert first.status() == "recording"
    assert second.status() == "idle"


def test_kill_9_mid_recording_then_immediate_restart(dictation, daemons):  # noqa: F811 - pytest fixture
    app = dictation()
    assert daemon_protocol.peer_pid(app.root) == app.daemon.process.pid
    app.send("toggle")
    recorder_pid = app.recorder_pid()

    app.daemon.process.kill()
    app.daemon.process.wait(timeout=10)
    app.daemon.check_crash = False  # killed on purpose
    killed = app.daemon
    app.daemon = daemons(app.root, out_dir=app.out_dir / "daemon-restarted", env=app.env)

    assert app.status() == "idle"  # Recording state lived only in the dead daemon's memory
    assert app.daemon.pid != killed.pid
    wait_for(lambda: not is_alive(recorder_pid), timeout=5)  # the real pw-record got its PDEATHSIG
    assert live_recorders(app.root) == []
    app.toggle_round()
    assert app.wait_typed([POLISHED])


def test_sigterm_mid_recording_stops_recorder(dictation):
    app = dictation()
    app.send("toggle")
    recorder_pid = app.recorder_pid()

    exit_code = app.daemon.stop()

    assert exit_code == 0
    wait_for(lambda: not is_alive(recorder_pid), timeout=5)
    with pytest.raises(daemon_protocol.DaemonNotRunning):
        app.send("status")


# --- busy guard and races -------------------------------------------------------

def test_toggle_while_polishing_is_refused(dictation):
    app = dictation(held_polish=True)
    app.send("toggle")
    app.play()
    app.send("toggle")
    app.wait_status("polishing")

    reply = app.send("toggle")

    assert reply["ok"] is False
    assert reply["status"] == "polishing"
    assert live_recorders(app.root) == []
    assert any("processing" in n.body.lower() for n in app.notified())
    app.polishing.release()
    app.wait_idle()
    assert app.wait_typed([POLISHED])
    assert len(app.recordings()) == 1


def test_toggle_while_processing_is_refused(dictation):
    """Regression (phantom recording, 2026-03-10): a toggle while the ASR services were still working
    started a new Recording. Only the Polish stage was guarded."""
    app = dictation(held_primary=True)
    app.send("toggle")
    app.play()
    app.send("toggle")
    assert app.status() == "processing"

    reply = app.send("toggle")

    assert reply["ok"] is False
    assert reply["status"] == "processing"
    assert live_recorders(app.root) == []
    assert any("processing" in n.body.lower() for n in app.notified())
    app.primary.release()
    app.wait_idle()
    assert app.wait_typed([POLISHED])
    assert len(app.recordings()) == 1


XDOTOOL_DELAY_US = 500_000  # GTK typing runs xdotool twice (getactivewindow, key): at least 1.0 s more


def test_status_returns_to_idle_only_after_typing(dictation):
    """Regression (2026-03-10): the tray turned idle (grey) before the text was typed, so the next
    hotkey press looked allowed while the previous Recording was still being typed."""
    app = dictation(fault=execve_delay(XDOTOOL_DELAY_US))
    app.send("toggle")
    app.play()
    app.send("toggle")

    wait_for(lambda: app.status() == "idle", timeout=20)

    assert app.typed() == [POLISHED]  # read at once: typing ended before idle
    assert float(training_rows(app.root)[0]["typing_s"]) >= 1.0  # guard: the delay was in effect


def test_rapid_concurrent_toggles_settle_without_orphans(dictation, tmp_path):
    app = dictation(polish_delay_s=0.3)
    background = write_wav(tmp_path / "background.wav", tone(30))
    stop_playing = threading.Event()
    playing: list[subprocess.Popen] = []

    def play_in_a_loop() -> None:  # every Recording, however short, hears the tone
        while not stop_playing.is_set():
            playing.append(subprocess.Popen(["pw-play", "--target", "votype-test-mic-input", str(background)],
                                            env=app.session.env, stdout=subprocess.DEVNULL,
                                            stderr=subprocess.DEVNULL))
            playing[-1].wait()

    player = threading.Thread(target=play_in_a_loop)
    player.start()
    try:
        time.sleep(0.5)  # the tone reaches the microphone
        replies = []
        senders = [threading.Thread(target=lambda: replies.append(app.send("toggle"))) for _ in range(8)]
        for sender in senders:
            sender.start()
        for sender in senders:
            sender.join(timeout=10)

        assert len(replies) == 8
        wait_for(lambda: app.status() in ("idle", "recording"), timeout=20)
        if app.status() == "recording":
            app.send("toggle")
        app.wait_idle()
    finally:
        stop_playing.set()
        for process in playing:
            process.kill()
        player.join(timeout=10)
    assert live_recorders(app.root) == []
    recordings = app.recordings()
    typed = app.wait_typed([POLISHED] * len(recordings))
    assert len(typed) == len(recordings) >= 1


def test_back_to_back_rounds(dictation):
    app = dictation()

    for _ in range(3):
        app.toggle_round()

    assert app.wait_typed([POLISHED] * 3)
    assert len(app.recordings()) == 3
    assert live_recorders(app.root) == []


# --- failures -------------------------------------------------------------------

def test_recorder_start_failure_notifies_and_stays_idle(dictation):
    """The only microphone is gone: the real pw-record exits at once (code 1, "no target node available");
    its words reach the urgent notification."""
    app = dictation()
    app.session.unplug_microphone()

    reply = app.send("toggle")

    assert reply["ok"] is False
    assert app.status() == "idle"
    assert any("no target node available" in n.body and n.urgency == "critical" for n in app.notified())
    assert live_recorders(app.root) == []
    app.nothing_typed()


def test_primary_asr_failure_types_nothing_and_returns_to_idle(dictation):
    app = dictation(primary_reply=lambda _request: (500, {"error": "boom"}))

    app.toggle_round()

    app.nothing_typed()
    notified = app.notified()
    assert len(notified) == 1  # reported once, by the pipeline
    assert "primary ASR service" in notified[0].body
    assert len(app.recordings()) == 1  # Recording kept


def test_polish_failure_types_primary_text_and_reports_once(dictation):
    app = dictation(polished="这是一个远远超过两倍长度的回答，会触发长度守卫" * 2)

    app.toggle_round()

    assert app.wait_typed([LONG_PRIMARY])
    notified = app.notified()
    assert len(notified) == 1
    assert "length guard" in notified[0].body


@pytest.mark.parametrize("empty", ["", "  "])
def test_empty_polish_output_types_primary_text_and_reports_once(empty, dictation):
    """An empty Polish reply must not be mistaken for silence: the utterance would be lost."""
    app = dictation(polished=empty)

    app.toggle_round()

    assert app.wait_typed([LONG_PRIMARY])
    notified = app.notified()
    assert len(notified) == 1, notified
    assert "Polishing endpoint" in notified[0].body
    assert "empty output" in app.errors_log()


def test_multi_line_polish_output_reaches_the_typer_with_its_line_breaks(dictation):
    """The paragraphs arrive as they are: pasted (ctrl+v into a GTK window), so no line break acts as Enter."""
    app = dictation(polished="打好\n的字。")

    app.toggle_round()

    assert app.wait_typed(["打好\n的字。"])  # one paste, its line break kept
    app.nothing_reported()


def test_silence_types_nothing_and_reports_nothing(dictation):
    app = dictation(primary_reply=asr_reply(""))

    app.toggle_round()

    app.nothing_typed()
    app.nothing_reported()


def test_short_transcript_types_primary_without_polish(dictation):
    """A primary text under 15 characters is typed as is; the daemon never enters polishing."""
    app = dictation(primary_reply=asr_reply("好的，可以。"), secondary_reply=asr_reply("Okay, that works for me."))

    app.toggle_round()

    assert app.wait_typed(["好的，可以。"])
    app.nothing_reported()
    row = training_rows(app.root)[0]
    assert (row["secondary_asr"], row["post_processor"], row["polish"]) == ("Okay, that works for me.", "", "short")


def test_punctuation_only_primary_is_silence_whatever_the_secondary_says(dictation):
    app = dictation(primary_reply=asr_reply("。"), secondary_reply=asr_reply("謝謝觀看"))

    app.toggle_round()

    app.nothing_typed()
    app.nothing_reported()


def test_dead_microphone_is_reported_once_and_types_nothing(dictation):
    """Nothing is played: the virtual microphone delivers digital zero, through the real PipeWire and
    pw-record (wireless mic switched off). Say so, call no service."""
    app = dictation()

    app.toggle_round(play=False)

    app.nothing_typed()
    notified = app.notified()
    assert len(notified) == 1, notified
    assert "Microphone delivered no signal" in notified[0].body
    assert notified[0].urgency == "critical"
    assert "Microphone delivered no signal" in app.errors_log()
    assert len(app.recordings()) == 1  # Recording kept


def test_recorder_dying_mid_recording_reports_its_error(dictation):
    """The recorder exits on its own while recording (PipeWire crashed: the real pw-record exits with code 1,
    "Broken pipe"): report its exit code and stderr once, and type what it recorded (decision 8a,
    2026-10-05; before: nothing was typed)."""
    app = dictation()
    assert app.send("toggle")["ok"]
    recorder_pid = app.recorder_pid()
    app.play()
    app.session.signal_audio_server(signal.SIGKILL)
    wait_gone(recorder_pid)

    reply = app.send("toggle")
    app.wait_idle()

    assert reply["ok"] is True and reply["status"] == "processing"
    assert app.wait_typed([POLISHED])
    message = app.only_report()
    assert "stopped while recording" in message and "code 1" in message and "Broken pipe" in message
    assert "Recording interrupted" in message
    assert [row["polished"] for row in training_rows(app.root)] == [POLISHED]
    app.session.restart_audio()
    dictation(paste_target=False).toggle_round()  # an unrelated daemon still works: nothing global was left behind


def test_typing_failure_reports_the_full_text_and_the_next_recording_works(dictation):
    """Regression (Production errors.log 2026-10-04 17:25:53, "Could not type the text (xdotool
    getactivewindow failed ...)"): the text that could not be typed must not be lost. The one
    notification and errors.log carry it in full, the CSV keeps it, and the next Recording is typed.
    No window is open: the real xdotool getactivewindow fails exactly so."""
    polished = "这句话没能打进窗口，但它的全文必须出现在通知、错误日志和训练数据里。"
    app = dictation(polished=polished, paste_target=False)

    app.toggle_round()

    app.nothing_typed()  # it failed before the clipboard was set
    message = app.only_report()
    assert "Could not type the text" in message and polished in message
    assert "xdotool getactivewindow failed: XGetWindowProperty[_NET_ACTIVE_WINDOW] failed" in message
    assert [row["polished"] for row in training_rows(app.root)] == [polished]
    open_paste_target(app.session, [SYSTEM_PYTHON, str(TARGET_SCRIPT), TARGET_TITLE, str(app.typed_log)])
    app.toggle_round()
    assert app.wait_typed([polished])


@pytest.mark.parametrize("fault", ["empty", "no-file"])
def test_empty_or_missing_recording_is_reported_and_types_nothing(dictation, fault):
    """The recorder left a WAV header with no audio (PipeWire frozen: pw-record runs but gets no audio), or
    no file at all (deleted while recording): say so once, call no service."""
    app = dictation()

    if fault == "empty":
        app.session.signal_audio_server(signal.SIGSTOP)
        try:
            assert app.send("toggle")["ok"]
            assert app.send("toggle")["ok"]
            app.wait_idle()
        finally:
            app.session.signal_audio_server(signal.SIGCONT)
    else:
        path = recording_path(app.send("toggle"))
        app.play()
        path.unlink()
        assert app.send("toggle")["ok"]
        app.wait_idle()

    app.nothing_typed()
    assert "Recording is empty" in app.only_report()
    assert app.primary.requests == [] and app.secondary.requests == []
    assert app.polishing.requests == []


def test_unexpected_pipeline_error_is_reported_once_and_the_next_recording_works(dictation):
    """The last guard in Daemon._process (old: BT#6 "all error paths reset to idle", 2026-03-19): an
    unexpected error anywhere in the pipeline must not leave the daemon in processing, where every
    later hotkey press is refused with "Still processing". Reported like every failure (R3):
    one notification and errors.log. The error: the primary ASR service answers with a status line that
    is not HTTP, which nothing in votype handles."""
    replies = iter([RawReply(b"garbage status line\r\n"), (200, {"text": LONG_PRIMARY})])
    app = dictation(primary_reply=lambda _request: next(replies))

    app.toggle_round()

    app.nothing_typed()
    message = app.only_report()
    assert "Internal error" in message and "garbage status line" in message
    app.toggle_round()
    assert app.wait_typed([POLISHED])
    assert "pipeline crashed" in app.output()
    app.daemon.check_crash = False  # the last guard logs the unexpected error with its traceback, on purpose
    assert app.daemon.stop() == 0


def test_previous_secondary_text_never_reaches_the_next_polish_request(dictation):
    """Regression (d371c79, 2026-03-13): when the secondary ASR service failed, the previous
    Recording's secondary text was merged into the next one."""
    secondary_replies = iter([(200, {"text": "first english"}), (500, {"error": "down"})])
    app = dictation(secondary_reply=lambda _request: next(secondary_replies))

    app.toggle_round()
    app.toggle_round()

    first, second = (request.json()["messages"][1]["content"] for request in app.polishing.requests)
    assert first == f"Chinese ASR: {LONG_PRIMARY}\nEnglish ASR: first english"
    assert second == f"Chinese ASR: {LONG_PRIMARY}"
    assert app.wait_typed([POLISHED] * 2)


def test_long_text_is_polished_typed_and_stored_in_full(dictation):
    """Regression (51c32fd, 2026-03-13): a max_text_len of 200 silently skipped Polish for long speech;
    (a3i, 2026-04-14): logs cut at 120 characters hid the cause. Lengths of the a3i incident: primary
    2250, secondary 2373, polished about 2000 characters."""
    primary = numbered_text("这是第{}句很长的主识别文本，", 2250)
    secondary = numbered_text("This is English sentence number {}. ", 2373)
    polished = numbered_text("这是润色后的第{}句。", 2000)
    app = dictation(primary_reply=asr_reply(primary), secondary_reply=asr_reply(secondary), polished=polished)

    app.toggle_round()

    assert len(app.polishing.requests) == 1
    user = app.polishing.requests[0].json()["messages"][1]["content"]
    assert user == f"Chinese ASR: {primary}\nEnglish ASR: {secondary.strip()}"
    assert app.wait_typed([polished])
    row = training_rows(app.root)[0]
    assert (row["primary_asr"], row["secondary_asr"], row["polished"]) == (primary, secondary.strip(), polished)
    app.nothing_reported()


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
def test_malformed_request_is_refused_and_the_daemon_keeps_working(dictation, payload):
    """Old BT#9 (2026-03-19): a garbled request (say, from an older CLI during an upgrade) gets an
    error reply and never takes the daemon down."""
    app = dictation()

    try:
        reply = daemon_protocol.raw_exchange(app.root, payload)
    except (BrokenPipeError, ConnectionResetError):
        reply = None  # the daemon may hang up on a huge request before reading all of it

    if reply:
        assert json.loads(reply)["ok"] is False
    assert app.daemon.running()
    assert app.status() == "idle"
    app.toggle_round()
    assert app.wait_typed([POLISHED])


def test_a_client_that_sends_nothing_does_not_block_the_hotkey(dictation):
    app = dictation()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as silent:
        silent.connect(daemon_protocol.socket_name(app.root))

        started = time.monotonic()
        reply = app.send("toggle")
        took = time.monotonic() - started

    assert reply["ok"] and reply["status"] == "recording"
    assert took < 1.0, f"toggle took {took:.2f}s behind a silent client"


def test_hotkey_and_status_answer_promptly(dictation):
    """Old TestPerformance::test_ping_response_time: the hotkey must feel instant."""
    app = dictation()

    timings = {}
    for name, command in (("status", "status"), ("start", "toggle"), ("stop", "toggle")):
        started = time.monotonic()
        assert app.send(command)["ok"]
        timings[name] = time.monotonic() - started
    app.wait_idle()

    assert timings["status"] < 0.2 and timings["start"] < 1.0 and timings["stop"] < 1.0, timings


MANY_ROUNDS = 15


@pytest.mark.timeout(180)
def test_many_recordings_leak_no_file_descriptors_or_threads(dictation):
    """Old TestPerformance::test_repeated_toggle_no_memory_leak: every Recording starts a recorder
    process, a pipeline thread, HTTP connections and files; a daemon that runs for weeks gives all
    of them back."""
    app = dictation()
    pid = daemon_protocol.peer_pid(app.root)
    assert pid == app.daemon.process.pid  # the votype process itself, not a wrapper
    app.toggle_round()  # lazily created state (sqlite, thread pools) exists from here on
    time.sleep(0.5)
    fds_before, threads_before = open_fds(pid), threads(pid)

    for _ in range(MANY_ROUNDS):
        app.toggle_round()

    try:
        wait_for(lambda: open_fds(pid) <= fds_before + 2 and threads(pid) <= threads_before + 2, timeout=5)
    except AssertionError:
        pytest.fail(f"after {MANY_ROUNDS} Recordings: fds {fds_before} -> {open_fds(pid)}, "
                    f"threads {threads_before} -> {threads(pid)}")
    assert app.wait_typed([POLISHED] * (MANY_ROUNDS + 1))


def path_without_pw_record(directory: Path) -> str:
    """A PATH of one directory: a symlink to every program in /usr/bin except pw-record, so votype records
    with the real arecord (through PipeWire's ALSA plugin)."""
    directory.mkdir()
    for program in Path("/usr/bin").iterdir():
        if program.name != "pw-record":
            (directory / program.name).symlink_to(program)
    return str(directory)


def last_stderr_line(pid: int) -> str:
    lines = Path(f"/proc/{pid}/fd/2").read_text(encoding="utf-8", errors="replace").strip().splitlines()
    assert lines, "the recorder wrote nothing to stderr"
    return lines[-1].strip()


def fail_recorder_as_it_is_stopped(app: Dictation) -> tuple[subprocess.CompletedProcess, str]:
    """The arecord of a running Recording freezes (SIGSTOP); the hotkey stops it; while its SIGTERM is still
    pending, it is killed (SIGKILL), within the product's 3 s stop timeout: it fails in the very moment it is
    stopped. Returns the stopping `votype toggle` and the last line arecord had written to stderr."""
    reply = app.send("toggle")
    assert reply["ok"] and app.status() == "recording"
    recorder = app.recorder_pid()
    assert proc_stat(recorder)[0] == "arecord"
    app.play()
    os.kill(recorder, signal.SIGSTOP)
    stopping = votype_cmd.popen("--root", app.root, "toggle", env=app.env, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True)

    def sigterm_pending() -> bool:
        status = Path(f"/proc/{recorder}/status").read_text()
        return bool(int(re.search(r"^ShdPnd:\s*([0-9a-f]+)$", status, re.MULTILINE)[1], 16) & SIGTERM_BIT)

    started = time.monotonic()
    wait_for(sigterm_pending, timeout=STOP_TIMEOUT_S)
    line = last_stderr_line(recorder)
    os.kill(recorder, signal.SIGKILL)
    assert time.monotonic() - started < STOP_TIMEOUT_S  # killed before the product would have killed it
    out, err = stopping.communicate(timeout=30)
    votype_cmd.assert_no_crash(stopping.returncode, err, "votype toggle")
    app.wait_idle()
    return subprocess.CompletedProcess(stopping.args, stopping.returncode, out, err), line


def test_recorder_failing_as_it_is_stopped_is_reported_once_and_typed(dictation, tmp_path):
    """Regression (2026-10-05, bd voice_input-yoh): a recorder that failed in the moment the second toggle
    stopped it was taken for a normal stop, so its failure went unreported (seen as a flaky
    test_recorder_dying_mid_recording_reports_its_error). Since decision 8a (2026-10-05) the Recording is
    typed; the failure must still be reported exactly once. The recorder is the real arecord, frozen so that
    the SIGTERM of the stop stays pending, then killed."""
    app = dictation(extra_env={"PATH": path_without_pw_record(tmp_path / "bin")})

    stopping, line = fail_recorder_as_it_is_stopped(app)

    assert stopping.returncode == 0, (stopping.stdout, stopping.stderr)  # the reply was ok
    assert app.wait_typed([POLISHED])
    notified = app.notified()
    assert len(notified) == 1, notified
    message = notified[0].body
    assert "stopped while recording" in message and "code -9" in message and line in message
    assert "Recording interrupted" in message
    assert message in app.errors_log()
    assert [row["polished"] for row in training_rows(app.root)] == [POLISHED]  # processed and kept


# --- retention ------------------------------------------------------------------

GIB = 1024 ** 3


def sparse_recording(path: Path, size: int, mtime: int) -> Path:
    """A file of `size` bytes that takes no space (all of it a hole), with this modification time."""
    with open(path, "wb") as f:
        f.truncate(size)
    os.utime(path, (mtime, mtime))
    return path


def test_oldest_recordings_deleted_when_over_cap(dictation, tmp_path):
    """The real cap (10 GiB): three old Recordings of 4 GiB each are already over it."""
    root = tmp_path / "retention-root"
    root.mkdir()
    old = [sparse_recording(root / f"recording_2020010{i + 1}_000000.wav", 4 * GIB, 1_600_000_000 + i)
           for i in range(3)]
    app = dictation(root=root)

    app.toggle_round()

    wait_for(lambda: not old[0].exists())  # retention runs right after the daemon turned idle
    remaining = sorted(p.name for p in root.glob("recording_*.wav"))
    assert old[0].name not in remaining
    assert old[1].name in remaining and old[2].name in remaining
    assert len(remaining) == 3  # the new Recording is kept


# --- CLI ------------------------------------------------------------------------

def test_cli_status_and_toggle(dictation):
    app = dictation()

    status = votype_cmd.run("--root", app.root, "status", env=app.env)
    toggle = votype_cmd.run("--root", app.root, "toggle", env=app.env)

    assert status.returncode == 0 and toggle.returncode == 0, (status, toggle)
    assert "Daemon: idle" in status.stdout
    assert f"Daemon version: {version()}\n" in status.stdout
    assert f"Polishing model: {MODEL}" in status.stdout
    assert status.stdout.splitlines()[0] == f"root={app.root} socket={printable_socket_name(app.root)}"
    assert "recording" in toggle.stdout.lower()
    assert app.status() == "recording"


def test_toggle_before_setup_notifies_once_and_records_nothing(dictation):
    """A fresh install: the daemon runs, Super+R says to run Setup and starts no Recording."""
    app = dictation(settings=False, paste_target=False)

    reply = app.send("toggle")

    assert not reply["ok"] and "votype setup" in reply["message"]
    assert app.status() == "idle"
    notified = app.notified()
    assert [{"message": n.body, "urgent": n.urgency == "critical"} for n in notified] == [
        {"message": "Votype is not set up: run `votype setup` first.", "urgent": True}]
    assert (notified[0].app_name, notified[0].summary) == ("Votype", "Votype")
    assert live_recorders(app.root) == []
    assert list(app.root.glob("*.wav")) == []
    assert app.send("status")["polishing_model"] == "not set up"


def test_cli_status_flags_a_daemon_that_reports_no_version(tmp_path):
    """A daemon from before version reporting (2.0.0~git20261002152536.f3632e2) replies without "version"."""
    root = tmp_path / "old-daemon"
    reply = {"ok": True, "status": "idle", "recorder_pid": None, "polishing_model": "m", "root": str(root),
             "channel": "development"}

    with daemon_protocol.bind_fake_daemon(root, reply, tmp_path / "requests.log"):
        result = votype_cmd.run("--root", root, "status")

    assert result.returncode == 0, result
    assert f"Daemon version: unknown (older than this votype {version()}; restart the daemon)" in result.stdout


def test_cli_status_without_daemon_is_clear(tmp_path):
    root = tmp_path / "nobody-home"
    settings_db.write_rows(root, primary_asr="http://127.0.0.1:1/v1", polishing_model="gpt-5.6-terra")

    result = votype_cmd.run("--root", root, "status")

    assert result.returncode == 1
    assert "Daemon: not running" in result.stdout
    assert "Polishing model: gpt-5.6-terra" in result.stdout


DEAD_BUS = "unix:path=/nonexistent/votype-test-no-session-bus"  # as tests/thin/conftest.py sets it


def headless_env() -> dict:
    """No display and a session bus nobody listens on: the tray daemon the hotkey starts cannot run."""
    env = {key: value for key, value in os.environ.items() if key not in ("DISPLAY", "WAYLAND_DISPLAY")}
    env["DBUS_SESSION_BUS_ADDRESS"] = DEAD_BUS
    return env


def dbus_daemons() -> set[int]:
    return {int(entry.name) for entry in Path("/proc").iterdir()
            if entry.name.isdigit() and (proc_stat(int(entry.name)) or ("",))[0] == "dbus-daemon"}


def assert_tray_daemon_failed_for_want_of_a_display(root: Path, stderr: str) -> str:
    """The hotkey started the real tray daemon, which died for want of a display, and said so; daemon.log."""
    assert "the daemon failed to start" in stderr and "Connection reset" not in stderr, stderr
    daemon_log = (root / "daemon.log").read_text(encoding="utf-8", errors="replace")
    assert "without a display connection" in daemon_log, daemon_log
    assert "Service failed to start" in (root / "errors.log").read_text(encoding="utf-8")
    return daemon_log


@pytest.mark.alone  # counts every dbus-daemon in the sandbox
def test_cli_toggle_without_daemon_is_clear(tmp_path):
    """The hotkey with no daemon starts the real daemon with its tray; with no display it fails, and the
    hotkey says so."""
    root = tmp_path / "nobody-home"
    buses = dbus_daemons()
    try:
        result = votype_cmd.run("--root", root, "toggle", env=headless_env(), timeout=60)
    finally:
        votype_cmd.run("--root", root, "kill", env=headless_env())

    assert result.returncode == 1
    assert "not running" in result.stderr
    daemon_log = assert_tray_daemon_failed_for_want_of_a_display(root, result.stderr)
    assert "No module named" not in daemon_log and "Namespace" not in daemon_log, daemon_log
    assert dbus_daemons() <= buses  # no session bus was autolaunched


def test_hung_daemon_gives_a_clear_answer_instead_of_hanging(tmp_path):
    """Old test_daemon_not_responsive (2026-03-19): a daemon that accepts connections but never
    answers. `status` and `toggle` give up after the client timeout and say so; `toggle` then replaces the
    hung daemon with the real tray daemon, which fails here for want of a display."""
    root = tmp_path / "hung"
    hung = daemon_protocol.hold_socket(root)  # its own process: `toggle` kills a daemon that does not answer
    try:
        for command in ("status", "toggle"):  # one after the other: `toggle` ends the hung daemon
            started = time.monotonic()
            result = votype_cmd.run("--root", root, command, env=headless_env(), timeout=60)
            took = time.monotonic() - started

            assert result.returncode == 1, command
            assert took < daemon_protocol.CLIENT_TIMEOUT_S + 3, f"{command} took {took:.1f}s"
            assert "not responding" in result.stdout + result.stderr, (command, result)
            if command == "toggle":
                assert_tray_daemon_failed_for_want_of_a_display(root, result.stderr)
    finally:
        hung.stop()
        votype_cmd.run("--root", root, "kill", env=headless_env())


# --- failure paths decided by the user (2026-10-05: 5a, 6a, 7a) ------------------------------

def test_missing_api_key_file_is_a_polish_failure(dictation):
    """Decision 5a: the API key file is missing. Before: the whole Recording was dropped (no ASR request,
    no CSV row, nothing typed). Now as any Polish failure: the primary text is typed, reported once."""
    app = dictation()
    app.key_file.unlink()

    app.toggle_round()

    assert app.wait_typed([LONG_PRIMARY])
    message = app.only_report()
    assert "Polishing endpoint" in message and str(app.key_file) in message
    assert "Using the primary ASR text unpolished." in message
    assert app.polishing.requests == []
    row = training_rows(app.root)[0]
    assert (row["primary_asr"], row["polished"], row["failed_step"]) == (LONG_PRIMARY, LONG_PRIMARY, "polish")


def test_empty_api_key_file_is_a_polish_failure(dictation):
    app = dictation()
    app.key_file.write_text("\n")

    app.toggle_round()

    assert app.wait_typed([LONG_PRIMARY])
    message = app.only_report()
    assert "empty" in message and str(app.key_file) in message
    assert app.polishing.requests == []


def test_short_transcript_needs_no_api_key(dictation):
    app = dictation(primary_reply=asr_reply("好的，可以。"))
    app.key_file.unlink()

    app.toggle_round()

    assert app.wait_typed(["好的，可以。"])
    app.nothing_reported()


def test_daemon_starts_without_an_api_key_file(daemons, tmp_path):  # noqa: F811 - pytest fixture
    """A missing key no longer stops the daemon: it would make the hotkey useless even for Polish off and
    Short Transcripts, and the hotkey's automatic start (decision 4b) would fail every time."""
    root = tmp_path / "no-key-root"

    daemon = daemons(root, extra_args=("--api-key-file", str(tmp_path / "missing-key")))

    assert daemon.running()
    assert daemon_protocol.send(root, "status")["status"] == "idle"


def corrupt(path: Path) -> None:
    path.write_bytes(b"this is not an SQLite database, it was damaged" * 100)


def test_damaged_settings_database_refuses_the_hotkey_and_says_how_to_repair(dictation):
    """Decision 6a: settings.db is damaged. Before: every Recording failed with "file is not a database",
    naming no file. Now the hotkey refuses to record; the notification names the file and `votype setup`."""
    app = dictation()
    corrupt(app.root / "settings.db")

    reply = app.send("toggle")

    assert reply["ok"] is False
    assert app.status() == "idle"
    assert live_recorders(app.root) == []
    assert app.recordings() == []
    message = app.only_report()
    assert str(app.root / "settings.db") in message and "votype setup" in message
    assert reply["message"] == message


def test_settings_database_damaged_while_recording_types_nothing_and_says_how_to_repair(dictation):
    app = dictation()
    assert app.send("toggle")["ok"]
    app.play()
    corrupt(app.root / "settings.db")

    app.send("toggle")
    app.wait_idle()

    app.nothing_typed()
    message = app.only_report()
    assert str(app.root / "settings.db") in message and "votype setup" in message
    assert len(app.recordings()) == 1  # the Recording is kept


def test_unwritable_config_root_still_types_and_says_what_was_not_saved(dictation, real_desktop, tmp_path):
    """Decision 7a: the config root cannot be written (permissions here; a full disk alike). Before:
    nothing was typed and the cause was lost (writing errors.log failed too). Now the text is typed;
    the notifications say the Recording and the Training data row were not saved, and why. The temporary
    Recording, written by the real pw-record into XDG_RUNTIME_DIR, is deleted afterwards."""
    runtime_dir = tmp_path / "runtime"
    runtime_dir.mkdir()
    app = dictation(polished="照样打出来的字。", extra_env={
        "XDG_RUNTIME_DIR": str(runtime_dir),
        "PIPEWIRE_RUNTIME_DIR": real_desktop.env["XDG_RUNTIME_DIR"]})  # pw-record still finds PipeWire
    assert app.env["DBUS_SESSION_BUS_ADDRESS"].startswith("unix:path=/")  # an absolute path, not the runtime dir
    before = sorted(p.name for p in runtime_dir.iterdir())
    assert before in ([], ["dconf"]), before  # dconf: the hotkey's gsettings at the daemon's start
    app.root.chmod(0o555)
    try:
        app.toggle_round()
        contents = sorted(p.name for p in app.root.iterdir())
    finally:
        app.root.chmod(0o755)

    assert app.wait_typed(["照样打出来的字。"])
    notified = app.notified()
    messages = [n.body for n in notified]
    assert all(n.urgency == "critical" for n in notified), notified
    assert any("Recording" in m and "not saved" in m and "Permission denied" in m for m in messages), messages
    assert any("Training data" in m and "not saved" in m and "Permission denied" in m for m in messages), messages
    assert all("errors.log" in m for m in messages), messages  # each one also says the log could not be written
    assert contents == ["settings.db"]
    assert sorted(p.name for p in runtime_dir.iterdir()) == before  # the temporary Recording is gone


# --- decision 8a (2026-10-05): a Recording interrupted by its recorder is still typed --------
# (the typed case: test_recorder_dying_mid_recording_reports_its_error and
#  test_recorder_failing_as_it_is_stopped_is_reported_once_and_typed above)

def test_recorder_exiting_before_any_audio_types_nothing_and_reports_once(dictation):
    """Nothing was recorded before the recorder exited (PipeWire froze, then crashed: the real pw-record
    exits with code 1, "Broken pipe", a bare WAV header): one notification with the recorder's reason, no
    service called (not a second "Recording is empty")."""
    app = dictation()
    app.session.signal_audio_server(signal.SIGSTOP)
    assert app.send("toggle")["ok"]
    recorder_pid = app.recorder_pid()
    app.session.signal_audio_server(signal.SIGKILL)
    wait_gone(recorder_pid)

    reply = app.send("toggle")
    app.wait_idle()

    assert reply["ok"] is False
    app.nothing_typed()
    message = app.only_report()
    assert "code 1" in message and "Broken pipe" in message and "Nothing was typed" in message
    assert app.primary.requests == [] and app.polishing.requests == []


def test_interrupted_recording_of_digital_zero_reports_both_and_types_nothing(dictation):
    """The dead-microphone rule still applies to what was recorded: an interrupted Recording of
    digital zero (nothing played; PipeWire crashes) types nothing and calls no service; both facts are
    reported."""
    app = dictation()
    assert app.send("toggle")["ok"]
    recorder_pid = app.recorder_pid()
    time.sleep(0.8)
    app.session.signal_audio_server(signal.SIGKILL)
    wait_gone(recorder_pid)

    app.send("toggle")
    app.wait_idle()

    app.nothing_typed()
    messages = [n.body for n in app.notified()]
    assert len(messages) == 2, messages
    assert "Recording interrupted" in messages[0] and "Broken pipe" in messages[0]
    assert "Microphone delivered no signal" in messages[1]
    assert app.primary.requests == []
