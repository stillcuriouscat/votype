"""Failure reporting: no retries, no fallback services; one notification + log line per failure.

| failure                 | output                        |
|-------------------------|-------------------------------|
| Polish                  | primary ASR text              |
| primary ASR             | nothing, no Polish request    |
| secondary ASR           | Polish of the primary alone   |

Black-box: `votype transcribe` runs as a process (tests/votype_cmd.py) inside a RealSession, so its
notifications go through the real notify-send over a private session bus to dunst and are read back
from the bus (tests/real_session.py). Only the HTTP services are fakes. Short timeouts are settings rows.
"""

import csv
import os
import re
import shutil
import signal
import socket
import subprocess
import threading
import time
from pathlib import Path

import pytest

from tests import settings_db, votype_cmd
from tests.fake_http import asr_reply, polish_reply
from tests.real_session import BARRIER_APP, wait_for
from tests.thin.conftest import LONG_PRIMARY

API_KEY = "test-secret-key"
SHORT_TIMEOUT_S = 1.0  # generous: a busy host must not turn a quick fake reply into a timeout
TIMEOUT_ROWS = {"asr-timeout-s": "1.0", "polish-timeout-s": "1.0"}  # SHORT_TIMEOUT_S as stored settings
SLOW_DELAY_S = 3.0
CSV_HEADER = ["timestamp", "audio_path", "primary_asr", "secondary_asr", "polished", "post_processor",
              "failed_step", "polish", "asr_service", "asr_model",
              "primary_asr_s", "secondary_asr_s", "polish_s", "typing_s"]
POLISH_ON_TAIL = ["on", "", ""]  # polish, asr_service, asr_model of a Polish-on row
NOTIFY_SEND_HANG_LIMIT_S = 15.0  # below the real notify-send's first 25 s D-Bus timeout (75 s in all)
# The real desktop tools votype may call, without notify-send.
BASE_TOOLS = ("xdotool", "xclip", "xprop", "pw-record", "arecord", "kitty")

# Each failure kind: (fake service respond, delay) or None for "nobody listens".
FAILURES = {
    "connection refused": None,
    "timeout": ("slow", None),
    "HTTP 500": ("respond", lambda _r: (500, {"error": "internal boom"})),
    "HTTP 429": ("respond", lambda _r: (429, {"error": {"message": "usage_limit_reached"}})),
    "not JSON": ("respond", lambda _r: (200, b"<html>gateway page</html>")),
}
EXPECTED_REASON = {
    "connection refused": "refused",
    "timeout": f"no response within {SHORT_TIMEOUT_S:g} s",
    "HTTP 500": "internal boom",
    "HTTP 429": "usage_limit_reached",
    "not JSON": "<html>gateway page</html>",
}


@pytest.fixture
def session(real_desktop):
    return real_desktop


@pytest.fixture
def broken_service(fake_service, closed_port_url):
    """Factory: broken_service(kind, ok_respond) -> (base_url, FakeService | None)."""

    def start(kind, ok_respond):
        spec = FAILURES[kind]
        if spec is None:
            return closed_port_url, None
        mode, respond = spec
        if mode == "slow":
            service = fake_service(ok_respond, delay_s=SLOW_DELAY_S)
        else:
            service = fake_service(respond)
        return service.base_url, service

    return start


def store_settings(config_root, api_key_file, primary_url, secondary_url, polishing_url, model="test-model"):
    settings_db.write_rows(config_root, settings_db.all_on_rows(primary_url, secondary_url, polishing_url,
                                                                api_key_file, model))
    settings_db.update_rows(config_root, TIMEOUT_ROWS)


def transcribe(recording, config_root, api_key_file, primary_url, secondary_url, polishing_url,
               model="test-model", env=None, timeout=votype_cmd.DEFAULT_TIMEOUT_S):
    """`votype transcribe` with the services stored and given as flags, as a process."""
    store_settings(config_root, api_key_file, primary_url, secondary_url, polishing_url, model)
    return votype_cmd.run(
        "--root", config_root, "transcribe", recording,
        "--primary-asr", primary_url, "--secondary-asr", secondary_url,
        "--polishing-endpoint", polishing_url, "--polishing-model", model,
        "--api-key-file", api_key_file, env=env, timeout=timeout)


@pytest.fixture
def run_cli(session, recording, config_root, api_key_file):
    """Factory: run_cli(primary_url, secondary_url, polishing_url, model=..., key_file=...) -> CompletedProcess,
    run inside the RealSession."""

    def run(primary_url, secondary_url, polishing_url, model="test-model", key_file=None):
        return transcribe(recording, config_root, key_file or api_key_file, primary_url, secondary_url,
                          polishing_url, model, env=session.env)

    return run


def read_rows(csv_path: Path) -> list[list[str]]:
    with open(csv_path, newline="", encoding="utf-8") as f:
        return list(csv.reader(f))


def log_text(config_root: Path) -> str:
    return (config_root / "errors.log").read_text(encoding="utf-8")


def assert_reported_once(notifications, config_root, service_name, reason):
    """Exactly one notification naming the service and reason; the log holds the same text."""
    assert len(notifications) == 1, notifications
    summary, body = notifications[0].summary, notifications[0].body
    assert "Votype" in summary
    assert service_name in body and reason in body
    assert body in log_text(config_root)
    assert API_KEY not in summary + body + log_text(config_root)


# --- Polish fails -> primary ASR text ---------------------------------------------------------

@pytest.mark.parametrize("kind", list(FAILURES))
def test_polish_failure_outputs_primary_text(kind, session, fake_service, broken_service, run_cli, recording,
                                            config_root):
    primary = fake_service(asr_reply(LONG_PRIMARY))
    secondary = fake_service(asr_reply("secondary text"))
    polishing_url, polishing = broken_service(kind, polish_reply("润色。"))

    result = run_cli(primary.base_url, secondary.base_url, polishing_url, model="gpt-x")

    assert result.returncode == 0
    assert result.stdout.strip() == LONG_PRIMARY
    assert_reported_once(session.notifications_before_barrier(), config_root, "Polishing endpoint",
                         EXPECTED_REASON[kind])
    rows = read_rows(config_root / "transcriptions.csv")
    assert rows[0] == CSV_HEADER
    assert rows[1][2:10] == [LONG_PRIMARY, "secondary text", LONG_PRIMARY, "gpt-x", "polish", *POLISH_ON_TAIL]
    assert len(primary.requests) == 1 and len(secondary.requests) == 1
    if polishing is not None:
        assert len(polishing.requests) == 1
    assert recording.exists()


@pytest.fixture
def dropping_server():
    """A local server that reads each request and closes the connection without replying.

    Yields (base_url, accepted connections)."""
    listener = socket.create_server(("127.0.0.1", 0))
    accepted = []

    def serve():
        while True:
            try:
                connection, _ = listener.accept()
            except OSError:
                return
            accepted.append(connection)
            connection.recv(65536)
            connection.close()

    threading.Thread(target=serve, daemon=True).start()
    host, port = listener.getsockname()
    yield f"http://{host}:{port}/v1", accepted
    listener.close()


def test_dropped_polish_connection_is_not_retried(session, fake_service, dropping_server, run_cli, config_root):
    """Votype never retries Polish: a connection closed without a reply is one failed request, reported
    once, and the primary text is typed (ported from the unmerged a54cf0ca worktree)."""
    primary = fake_service(asr_reply(LONG_PRIMARY))
    secondary = fake_service(asr_reply("secondary text"))
    polishing_url, accepted = dropping_server

    result = run_cli(primary.base_url, secondary.base_url, polishing_url)

    assert result.returncode == 0
    assert result.stdout.strip() == LONG_PRIMARY
    assert_reported_once(session.notifications_before_barrier(), config_root, "Polishing endpoint",
                         f"request to {polishing_url}/chat/completions failed: ")
    assert len(accepted) == 1


def test_length_guard_outputs_primary_text(session, fake_service, run_cli, config_root):
    primary = fake_service(asr_reply(LONG_PRIMARY))
    secondary = fake_service(asr_reply("short"))
    polishing = fake_service(polish_reply("这是一个远远超过两倍长度的回答" * 3))

    result = run_cli(primary.base_url, secondary.base_url, polishing.base_url)

    assert result.returncode == 0
    assert result.stdout.strip() == LONG_PRIMARY
    assert_reported_once(session.notifications_before_barrier(), config_root, "Polishing endpoint", "length guard")
    assert read_rows(config_root / "transcriptions.csv")[1][4:7] == [LONG_PRIMARY, "test-model", "polish"]
    assert len(polishing.requests) == 1


def test_output_cut_by_the_model_outputs_primary_text(session, fake_service, run_cli, config_root):
    """finish_reason "length": the endpoint stopped at its output limit, so the text is cut off mid-sentence.
    It is shorter than the primary text, so the length guard lets it through; typing it would lose the rest.
    """
    primary_text = "第一句已经说完了，第二句也已经说完了。"
    primary = fake_service(asr_reply(primary_text))
    secondary = fake_service(asr_reply("second"))
    polishing = fake_service(polish_reply("第一句已经说完了，第二", finish_reason="length"))

    result = run_cli(primary.base_url, secondary.base_url, polishing.base_url)

    assert result.returncode == 0
    assert result.stdout.strip() == primary_text
    assert_reported_once(session.notifications_before_barrier(), config_root, "Polishing endpoint", "cut off")
    assert read_rows(config_root / "transcriptions.csv")[1][4:7] == [primary_text, "test-model", "polish"]
    assert len(polishing.requests) == 1


@pytest.mark.parametrize("empty", ["", "  ", "\n \n"])
def test_empty_polish_output_outputs_primary_text(empty, session, fake_service, run_cli, config_root):
    """An empty Polish reply is a Polish failure, not silence: the utterance must not be lost."""
    primary = fake_service(asr_reply(LONG_PRIMARY))
    secondary = fake_service(asr_reply("secondary text"))
    polishing = fake_service(polish_reply(empty))

    result = run_cli(primary.base_url, secondary.base_url, polishing.base_url, model="gpt-x")

    assert result.returncode == 0
    assert result.stdout.strip() == LONG_PRIMARY
    assert_reported_once(session.notifications_before_barrier(), config_root, "Polishing endpoint", "empty output")
    rows = read_rows(config_root / "transcriptions.csv")
    assert rows[1][2:10] == [LONG_PRIMARY, "secondary text", LONG_PRIMARY, "gpt-x", "polish", *POLISH_ON_TAIL]
    assert len(polishing.requests) == 1


# --- primary ASR fails -> nothing, no Polish ---------------------------------------------------

@pytest.mark.parametrize("kind", list(FAILURES))
def test_primary_failure_outputs_nothing(kind, session, fake_service, broken_service, run_cli, recording,
                                         config_root):
    primary_url, primary = broken_service(kind, asr_reply(LONG_PRIMARY))
    secondary = fake_service(asr_reply("secondary text"))
    polishing = fake_service(polish_reply("润色。"))

    result = run_cli(primary_url, secondary.base_url, polishing.base_url)  # run() fails on a Traceback

    assert result.returncode != 0
    assert result.stdout == ""
    assert_reported_once(session.notifications_before_barrier(), config_root, "primary ASR service",
                         EXPECTED_REASON[kind])
    assert polishing.requests == []
    assert len(secondary.requests) == 1
    if primary is not None:
        assert len(primary.requests) == 1
    rows = read_rows(config_root / "transcriptions.csv")
    assert rows[1][2:10] == ["", "secondary text", "", "test-model", "primary_asr", *POLISH_ON_TAIL]
    assert recording.exists()


def test_primary_reply_without_text_is_a_failure(session, fake_service, run_cli, config_root):
    primary = fake_service(lambda _r: (200, {"error": "no audio"}))
    secondary = fake_service(asr_reply("secondary text"))
    polishing = fake_service(polish_reply("润色。"))

    result = run_cli(primary.base_url, secondary.base_url, polishing.base_url)  # run() fails on a Traceback

    assert result.returncode != 0
    assert result.stdout == ""
    assert_reported_once(session.notifications_before_barrier(), config_root, "primary ASR service", "no text")
    assert polishing.requests == []


# --- secondary ASR fails -> Polish the primary alone -------------------------------------------

@pytest.mark.parametrize("kind", list(FAILURES))
def test_secondary_failure_polishes_primary_alone(kind, session, fake_service, broken_service, run_cli,
                                                  config_root):
    primary = fake_service(asr_reply("我用派森写代码，顺便测试一下润色"))
    secondary_url, secondary = broken_service(kind, asr_reply("I use Python"))
    polishing = fake_service(polish_reply("我用 Python 写代码。"))

    result = run_cli(primary.base_url, secondary_url, polishing.base_url, model="gpt-x")

    assert result.returncode == 0
    assert result.stdout.strip() == "我用 Python 写代码。"
    assert_reported_once(session.notifications_before_barrier(), config_root, "secondary ASR service",
                         EXPECTED_REASON[kind])
    assert len(polishing.requests) == 1
    user = polishing.requests[0].json()["messages"][1]
    assert user == {"role": "user", "content": "Chinese ASR: 我用派森写代码，顺便测试一下润色"}
    assert len(primary.requests) == 1
    if secondary is not None:
        assert len(secondary.requests) == 1
    rows = read_rows(config_root / "transcriptions.csv")
    assert rows[1][2:10] == ["我用派森写代码，顺便测试一下润色", "", "我用 Python 写代码。", "gpt-x", "secondary_asr", *POLISH_ON_TAIL]


def test_secondary_and_polish_fail_outputs_primary(session, fake_service, run_cli, config_root):
    primary = fake_service(asr_reply(LONG_PRIMARY))
    secondary = fake_service(lambda _r: (500, {"error": "whisper down"}))
    polishing = fake_service(lambda _r: (500, {"error": "polish down"}))

    result = run_cli(primary.base_url, secondary.base_url, polishing.base_url)

    assert result.returncode == 0
    assert result.stdout.strip() == LONG_PRIMARY
    bodies = [notification.body for notification in session.notifications_before_barrier()]  # in bus order
    assert len(bodies) == 2
    assert "secondary ASR service" in bodies[0] and "whisper down" in bodies[0]
    assert "Polishing endpoint" in bodies[1] and "polish down" in bodies[1]
    log = log_text(config_root)
    assert all(body in log for body in bodies)
    assert len(secondary.requests) == 1 and len(polishing.requests) == 1
    assert read_rows(config_root / "transcriptions.csv")[1][5:7] == ["test-model", "secondary_asr+polish"]


@pytest.mark.parametrize("silence", ["", "  \n"])
def test_silent_recording_types_nothing_and_reports_nothing(silence, session, fake_service, run_cli, config_root):
    primary = fake_service(asr_reply(silence))
    secondary = fake_service(asr_reply("you"))
    polishing = fake_service(polish_reply("润色。"))

    result = run_cli(primary.base_url, secondary.base_url, polishing.base_url)

    assert result.returncode == 0
    assert result.stdout.strip() == ""
    assert session.notifications_before_barrier() == []
    assert not (config_root / "errors.log").exists()
    assert polishing.requests == []
    assert read_rows(config_root / "transcriptions.csv")[1][4:8] == ["", "", "", "on"]  # no Polish request


# --- success, secrets, log, CSV compatibility --------------------------------------------------

def test_success_sends_no_notification(session, fake_service, run_cli, config_root):
    primary = fake_service(asr_reply("主"))
    secondary = fake_service(asr_reply("second"))
    polishing = fake_service(polish_reply("终。"))

    assert run_cli(primary.base_url, secondary.base_url, polishing.base_url).returncode == 0

    assert session.notifications_before_barrier() == []
    assert not (config_root / "errors.log").exists()
    assert read_rows(config_root / "transcriptions.csv")[1][6] == ""


def test_api_key_echoed_by_endpoint_is_redacted(session, fake_service, run_cli, config_root):
    primary = fake_service(asr_reply(LONG_PRIMARY))
    secondary = fake_service(asr_reply("second"))
    polishing = fake_service(lambda request: (401, {"error": f"bad key {request.headers['Authorization']}"}))

    run_cli(primary.base_url, secondary.base_url, polishing.base_url)

    first = session.notifications_before_barrier()[0]
    assert "HTTP 401" in first.body
    assert API_KEY not in first.summary + first.body
    assert API_KEY not in log_text(config_root)


def test_long_error_body_is_reported_in_full(session, fake_service, run_cli, config_root):
    long_error = "x" * 3000 + "END"
    primary = fake_service(asr_reply(LONG_PRIMARY))
    secondary = fake_service(asr_reply("second"))
    polishing = fake_service(lambda _r: (500, {"error": long_error}))

    run_cli(primary.base_url, secondary.base_url, polishing.base_url)

    assert long_error in session.notifications_before_barrier()[0].body  # as the notification server got it
    assert long_error in log_text(config_root)


def test_log_is_appended_across_utterances(session, fake_service, run_cli, config_root):
    primary = fake_service(asr_reply(LONG_PRIMARY))
    secondary = fake_service(asr_reply("second"))
    polishing = fake_service(lambda _r: (500, {"error": "down"}))

    for _ in range(2):
        run_cli(primary.base_url, secondary.base_url, polishing.base_url)

    assert len(session.notifications_before_barrier()) == 2
    assert log_text(config_root).count("Polishing endpoint") == 2


def test_legacy_csv_without_failed_step_gets_column_appended(fake_service, run_cli, config_root):
    legacy_header = CSV_HEADER[:6]
    legacy_row = ["2026-01-01 00:00:00", "/old.wav", "旧", "old", "旧。", "gemini-merge"]
    config_root.mkdir()
    with open(config_root / "transcriptions.csv", "w", newline="", encoding="utf-8") as f:
        csv.writer(f).writerows([legacy_header, legacy_row])
    primary = fake_service(asr_reply(LONG_PRIMARY))
    secondary = fake_service(asr_reply("second"))
    polishing = fake_service(lambda _r: (500, {"error": "down"}))

    run_cli(primary.base_url, secondary.base_url, polishing.base_url)

    rows = read_rows(config_root / "transcriptions.csv")
    assert rows[0] == CSV_HEADER
    assert rows[1] == legacy_row
    assert rows[2][6] == "polish"
    with open(config_root / "transcriptions.csv", newline="", encoding="utf-8") as f:
        records = list(csv.DictReader(f))
    assert records[0]["polished"] == "旧。" and records[1]["failed_step"] == "polish"


# --- the desktop notification itself -----------------------------------------------------------

@pytest.fixture
def polish_fails(fake_service):
    """(primary, secondary, polishing) fakes: the primary answers LONG_PRIMARY, Polish fails with HTTP 500."""
    return (fake_service(asr_reply(LONG_PRIMARY)), fake_service(asr_reply("second")),
            fake_service(lambda _r: (500, {"error": "boom"})))


def assert_polish_failure_handled(result, config_root):
    """The run ended normally, typed the primary text and recorded the Polish failure."""
    assert result.returncode == 0
    assert result.stdout == LONG_PRIMARY + "\n"
    assert any("Polishing endpoint failed: HTTP 500" in line for line in log_text(config_root).splitlines())
    assert read_rows(config_root / "transcriptions.csv")[1][6] == "polish"


def test_notify_send_invokes_notify_send_command(session, polish_fails, run_cli, config_root):
    """A failure reaches the notification server as one Notify call: app name Votype, summary
    "Votype error", normal urgency, the reported text as body. With test_notify_send_failure_does_not_raise
    [missing] (no notify-send on PATH: no Notify call) it shows the call goes through notify-send."""
    primary, secondary, polishing = polish_fails

    run_cli(primary.base_url, secondary.base_url, polishing.base_url)  # PATH: the session's real PATH

    (notification,) = session.notifications_before_barrier()  # also checks the raw Notify call count
    assert notification.summary == "Votype error"
    assert notification.body.startswith("Polishing endpoint failed: HTTP 500")
    assert notification.body in log_text(config_root)
    assert (notification.app_name, notification.urgency) == ("Votype", "normal")


def base_tools_dir(tmp_path: Path) -> Path:
    """A PATH directory with links to the real desktop tools votype may call, but no notify-send."""
    tools = tmp_path / "base-tools"
    tools.mkdir()
    for tool in BASE_TOOLS:
        if found := shutil.which(tool):
            (tools / tool).symlink_to(found)
    assert shutil.which("notify-send", path=str(tools)) is None
    return tools


def bus_call(session, *args: str) -> str:
    return subprocess.run(["gdbus", "call", "--session", "--dest", "org.freedesktop.DBus", "--object-path",
                           "/org/freedesktop/DBus", "--method", *args], env=session.env, capture_output=True,
                          text=True, timeout=5, check=True).stdout


def process_state(pid: int) -> str:
    return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]


INTERFACE_CALL = re.compile(r"^method call .* sender=(\S+) -> destination=(\S+) .*"
                            r"interface=org\.freedesktop\.Notifications; member=(\w+)$", re.MULTILINE)


def interface_calls(monitor_output: str) -> list[tuple[str, str, str, str]]:
    """(sender, destination, member, printed arguments) of each Notifications call dbus-monitor logged."""
    headers = list(INTERFACE_CALL.finditer(monitor_output))
    ends = [header.start() for header in headers[1:]] + [len(monitor_output)]
    return [(header[1], header[2], header[3], monitor_output[header.end():end])
            for header, end in zip(headers, ends)]


@pytest.mark.parametrize("notifier", ["missing", "hanging"])
def test_notify_send_failure_does_not_raise(notifier, session, polish_fails, recording, config_root,
                                            api_key_file, tmp_path):
    """notify-send that is not installed, or that hangs on a frozen notification server, does not stop the
    run: it ends, types the primary text and records the failure in errors.log and the CSV.

    missing: PATH has the real desktop tools but no notify-send; no Notify call reaches the bus.
    hanging: dunst is stopped (SIGSTOP). The real notify-send then waits 25 s per try, on 3 connections,
    before it gives up; votype must not wait that long. A second dbus-monitor (every call on the
    Notifications interface, whichever its member or destination name) shows notify-send really started
    and called the frozen server, from exactly one connection."""
    primary, secondary, polishing = polish_fails
    run = lambda env, timeout=votype_cmd.DEFAULT_TIMEOUT_S: transcribe(  # noqa: E731
        recording, config_root, api_key_file, primary.base_url, secondary.base_url, polishing.base_url,
        env=env, timeout=timeout)

    if notifier == "missing":
        result = run({**session.env, "PATH": str(base_tools_dir(tmp_path))})
        assert_polish_failure_handled(result, config_root)
        assert session.notifications_before_barrier() == []
        return

    owner = re.search(r"'(:[\d.]+)'", bus_call(session, "org.freedesktop.DBus.GetNameOwner",
                                               "org.freedesktop.Notifications"))[1]
    interface_log = tmp_path / "interface-calls.log"
    with open(interface_log, "w") as log:
        session.start(["dbus-monitor", "--session",
                       "type='method_call',interface='org.freedesktop.Notifications'"],
                      stdout=log, stderr=subprocess.STDOUT)
    wait_for(lambda: "member=NameLost" in interface_log.read_text())  # it became a monitor
    [dunst] = [process for process in session.processes if process.args == ["dunst"]]
    os.kill(dunst.pid, signal.SIGSTOP)
    try:
        wait_for(lambda: process_state(dunst.pid) == "T")
        started = time.monotonic()
        result = run(session.env, timeout=60)
        elapsed = time.monotonic() - started
    finally:
        os.kill(dunst.pid, signal.SIGCONT)

    assert_polish_failure_handled(result, config_root)
    assert elapsed < NOTIFY_SEND_HANG_LIMIT_S
    barrier = session.notifications_before_barrier()
    assert len(barrier) <= 1  # the frozen server may have taken votype's Notify call, never more

    def calls_before_barrier():
        """The calls on the interface before the first one of the barrier's notify-send, once it is logged."""
        calls = interface_calls(interface_log.read_text(encoding="utf-8", errors="replace"))
        barrier = [sender for sender, _dest, member, args in calls if member == "Notify" and BARRIER_APP in args]
        if not barrier:
            return None
        return calls[:next(i for i, call in enumerate(calls) if call[0] == barrier[0])]

    before = wait_for(calls_before_barrier)
    assert len({sender for sender, *_ in before}) == 1, before  # votype's notify-send started, once
    assert all(destination in (owner, "org.freedesktop.Notifications") for _s, destination, *_ in before), before


def test_notifier_failure_is_logged(fake_service, recording, config_root, api_key_file):
    """No session bus (the test runner's address points nowhere): the real notify-send fails at once, and
    the failure is still in errors.log; the run ends normally with the primary text."""
    precheck = subprocess.run(["notify-send", "Votype", "precheck"], capture_output=True, timeout=10)
    assert precheck.returncode != 0, "notify-send must fail here: the session bus address points nowhere"
    primary, secondary = fake_service(asr_reply(LONG_PRIMARY)), fake_service(asr_reply("second"))
    polishing = fake_service(lambda _r: (500, {"error": "down"}))

    result = transcribe(recording, config_root, api_key_file, primary.base_url, secondary.base_url,
                        polishing.base_url)

    assert result.returncode == 0
    assert result.stdout == LONG_PRIMARY + "\n"
    assert any("Polishing endpoint failed: HTTP 500" in line and "down" in line
               for line in log_text(config_root).splitlines())


def test_unwritable_error_log_still_notifies_with_the_reason(session, fake_service, run_cli, config_root,
                                                             api_key_file):
    """Decision 7a: when errors.log cannot be written (disk full, permissions), the failure must still
    reach the user, and the notification says why the log is missing."""
    assert os.geteuid() != 0, "root may write a read-only file: run as a normal user"
    primary = fake_service(lambda _r: (500, {"error": "boom"}))
    secondary, polishing = fake_service(asr_reply("second")), fake_service(polish_reply("润色。"))
    store_settings(config_root, api_key_file, primary.base_url, secondary.base_url, polishing.base_url)
    error_log = config_root / "errors.log"
    error_log.write_text("")
    error_log.chmod(0o444)  # the root stays writable: the CSV row is still saved

    result = run_cli(primary.base_url, secondary.base_url, polishing.base_url)  # run() fails on a Traceback

    assert result.returncode != 0
    (notification,) = session.notifications_before_barrier()
    body = notification.body
    reported = [line.removeprefix("votype: ") for line in result.stderr.splitlines() if line.startswith("votype: ")]
    assert reported == [body]
    assert body.startswith(f'primary ASR service failed: HTTP 500 from {primary.base_url}/audio/transcriptions: '
                           f'{{"error": "boom"}}. Nothing was typed.')
    assert "errors.log" in body and "Permission denied" in body


@pytest.mark.parametrize("key_state", ["missing", "empty"])
def test_unreadable_api_key_file_outputs_primary_text(session, fake_service, run_cli, config_root, tmp_path,
                                                      key_state):
    """Decision 5a: an API key file that is missing or empty is a Polish failure: the primary text is the
    output, reported once naming the file, the CSV row says polish, and no Polish request is sent."""
    key_file = tmp_path / "unreadable_api_key"  # not the api_key_file fixture's file, which run_cli creates
    if key_state == "empty":
        key_file.write_text("  \n")
    primary, secondary = fake_service(asr_reply(LONG_PRIMARY)), fake_service(asr_reply("second"))
    polishing = fake_service(polish_reply("润色。"))

    result = run_cli(primary.base_url, secondary.base_url, polishing.base_url, key_file=key_file)

    assert result.returncode == 0
    assert result.stdout.strip() == LONG_PRIMARY
    notifications = session.notifications_before_barrier()
    assert len(notifications) == 1
    body = notifications[0].body
    assert "Polishing endpoint" in body and str(key_file) in body and "unpolished" in body
    assert body in (config_root / "errors.log").read_text(encoding="utf-8")
    assert polishing.requests == []
    assert len(primary.requests) == 1 and len(secondary.requests) == 1
    row = read_rows(config_root / "transcriptions.csv")[1]
    assert (row[2], row[4], row[6]) == (LONG_PRIMARY, LONG_PRIMARY, "polish")
