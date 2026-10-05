"""Failure reporting: no retries, no fallback services; one notification + log line per failure.

| failure                 | output                        |
|-------------------------|-------------------------------|
| Polish                  | primary ASR text              |
| primary ASR             | nothing, no Polish request    |
| secondary ASR           | Polish of the primary alone   |
"""

import csv
import socket
import subprocess
import threading
from pathlib import Path

import pytest

from tests.thin.conftest import LONG_PRIMARY, all_on, asr_reply, polish_reply, store
from votype import asr, cli, polish, reporting
from votype.reporting import Reporter

API_KEY = "test-secret-key"
SHORT_TIMEOUT_S = 1.0  # generous: a busy host must not turn a quick fake reply into a timeout
SLOW_DELAY_S = 3.0
CSV_HEADER = ["timestamp", "audio_path", "primary_asr", "secondary_asr", "polished", "post_processor",
              "failed_step", "polish", "asr_service", "asr_model",
              "primary_asr_s", "secondary_asr_s", "polish_s", "typing_s"]
POLISH_ON_TAIL = ["on", "", ""]  # polish, asr_service, asr_model of a Polish-on row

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


@pytest.fixture(autouse=True)
def short_timeouts(monkeypatch):
    monkeypatch.setattr(asr, "ASR_TIMEOUT_S", SHORT_TIMEOUT_S)
    monkeypatch.setattr(polish, "POLISH_TIMEOUT_S", SHORT_TIMEOUT_S)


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


def run_cli(recording, config_root, api_key_file, primary_url, secondary_url, polishing_url, model="test-model"):
    store(config_root, all_on(primary_url, secondary_url, polishing_url, api_key_file, model))
    return cli.main([
        "--root", str(config_root),
        "transcribe", str(recording),
        "--primary-asr", primary_url,
        "--secondary-asr", secondary_url,
        "--polishing-endpoint", polishing_url,
        "--polishing-model", model,
        "--api-key-file", str(api_key_file),
    ])


def read_rows(csv_path: Path) -> list[list[str]]:
    with open(csv_path, newline="", encoding="utf-8") as f:
        return list(csv.reader(f))


def log_text(config_root: Path) -> str:
    return (config_root / "errors.log").read_text(encoding="utf-8")


def assert_reported_once(notifications, config_root, service_name, reason):
    """Exactly one notification naming the service and reason; the log holds the same text."""
    assert len(notifications) == 1, notifications
    summary, body = notifications[0]
    assert "Votype" in summary
    assert service_name in body and reason in body
    assert body in log_text(config_root)
    assert API_KEY not in summary + body + log_text(config_root)


# --- Polish fails -> primary ASR text ---------------------------------------------------------

@pytest.mark.parametrize("kind", list(FAILURES))
def test_polish_failure_outputs_primary_text(kind, fake_service, broken_service, recording, config_root,
                                            api_key_file, notifications, capsys):
    primary = fake_service(asr_reply(LONG_PRIMARY))
    secondary = fake_service(asr_reply("secondary text"))
    polishing_url, polishing = broken_service(kind, polish_reply("润色。"))

    exit_code = run_cli(recording, config_root, api_key_file, primary.base_url, secondary.base_url,
                        polishing_url, model="gpt-x")

    assert exit_code == 0
    assert capsys.readouterr().out.strip() == LONG_PRIMARY
    assert_reported_once(notifications, config_root, "Polishing endpoint", EXPECTED_REASON[kind])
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


def test_dropped_polish_connection_is_not_retried(fake_service, dropping_server, recording, config_root,
                                                  api_key_file, notifications, capsys):
    """Votype never retries Polish: a connection closed without a reply is one failed request, reported
    once, and the primary text is typed (ported from the unmerged a54cf0ca worktree)."""
    primary = fake_service(asr_reply(LONG_PRIMARY))
    secondary = fake_service(asr_reply("secondary text"))
    polishing_url, accepted = dropping_server

    assert run_cli(recording, config_root, api_key_file, primary.base_url, secondary.base_url,
                   polishing_url) == 0

    assert capsys.readouterr().out.strip() == LONG_PRIMARY
    assert_reported_once(notifications, config_root, "Polishing endpoint",
                         f"request to {polishing_url}/chat/completions failed: ")
    assert len(accepted) == 1


def test_length_guard_outputs_primary_text(fake_service, recording, config_root, api_key_file,
                                           notifications, capsys):
    primary = fake_service(asr_reply(LONG_PRIMARY))
    secondary = fake_service(asr_reply("short"))
    polishing = fake_service(polish_reply("这是一个远远超过两倍长度的回答" * 3))

    exit_code = run_cli(recording, config_root, api_key_file, primary.base_url, secondary.base_url,
                        polishing.base_url)

    assert exit_code == 0
    assert capsys.readouterr().out.strip() == LONG_PRIMARY
    assert_reported_once(notifications, config_root, "Polishing endpoint", "length guard")
    assert read_rows(config_root / "transcriptions.csv")[1][4:7] == [LONG_PRIMARY, "test-model", "polish"]
    assert len(polishing.requests) == 1


def test_output_cut_by_the_model_outputs_primary_text(fake_service, recording, config_root, api_key_file,
                                                     notifications, capsys):
    """finish_reason "length": the endpoint stopped at its output limit, so the text is cut off mid-sentence.
    It is shorter than the primary text, so the length guard lets it through; typing it would lose the rest.
    """
    primary_text = "第一句已经说完了，第二句也已经说完了。"
    primary = fake_service(asr_reply(primary_text))
    secondary = fake_service(asr_reply("second"))
    polishing = fake_service(polish_reply("第一句已经说完了，第二", finish_reason="length"))

    exit_code = run_cli(recording, config_root, api_key_file, primary.base_url, secondary.base_url,
                        polishing.base_url)

    assert exit_code == 0
    assert capsys.readouterr().out.strip() == primary_text
    assert_reported_once(notifications, config_root, "Polishing endpoint", "cut off")
    assert read_rows(config_root / "transcriptions.csv")[1][4:7] == [primary_text, "test-model", "polish"]
    assert len(polishing.requests) == 1


@pytest.mark.parametrize("empty", ["", "  ", "\n \n"])
def test_empty_polish_output_outputs_primary_text(empty, fake_service, recording, config_root, api_key_file,
                                                  notifications, capsys):
    """An empty Polish reply is a Polish failure, not silence: the utterance must not be lost."""
    primary = fake_service(asr_reply(LONG_PRIMARY))
    secondary = fake_service(asr_reply("secondary text"))
    polishing = fake_service(polish_reply(empty))

    exit_code = run_cli(recording, config_root, api_key_file, primary.base_url, secondary.base_url,
                        polishing.base_url, model="gpt-x")

    assert exit_code == 0
    assert capsys.readouterr().out.strip() == LONG_PRIMARY
    assert_reported_once(notifications, config_root, "Polishing endpoint", "empty output")
    rows = read_rows(config_root / "transcriptions.csv")
    assert rows[1][2:10] == [LONG_PRIMARY, "secondary text", LONG_PRIMARY, "gpt-x", "polish", *POLISH_ON_TAIL]
    assert len(polishing.requests) == 1


# --- primary ASR fails -> nothing, no Polish ---------------------------------------------------

@pytest.mark.parametrize("kind", list(FAILURES))
def test_primary_failure_outputs_nothing(kind, fake_service, broken_service, recording, config_root,
                                         api_key_file, notifications, capsys):
    primary_url, primary = broken_service(kind, asr_reply(LONG_PRIMARY))
    secondary = fake_service(asr_reply("secondary text"))
    polishing = fake_service(polish_reply("润色。"))

    exit_code = run_cli(recording, config_root, api_key_file, primary_url, secondary.base_url,
                        polishing.base_url)

    assert exit_code != 0
    assert capsys.readouterr().out == ""
    assert_reported_once(notifications, config_root, "primary ASR service", EXPECTED_REASON[kind])
    assert polishing.requests == []
    assert len(secondary.requests) == 1
    if primary is not None:
        assert len(primary.requests) == 1
    rows = read_rows(config_root / "transcriptions.csv")
    assert rows[1][2:10] == ["", "secondary text", "", "test-model", "primary_asr", *POLISH_ON_TAIL]
    assert recording.exists()


def test_primary_reply_without_text_is_a_failure(fake_service, recording, config_root, api_key_file,
                                                 notifications, capsys):
    primary = fake_service(lambda _r: (200, {"error": "no audio"}))
    secondary = fake_service(asr_reply("secondary text"))
    polishing = fake_service(polish_reply("润色。"))

    assert run_cli(recording, config_root, api_key_file, primary.base_url, secondary.base_url,
                   polishing.base_url) != 0

    assert capsys.readouterr().out == ""
    assert_reported_once(notifications, config_root, "primary ASR service", "no text")
    assert polishing.requests == []


# --- secondary ASR fails -> Polish the primary alone -------------------------------------------

@pytest.mark.parametrize("kind", list(FAILURES))
def test_secondary_failure_polishes_primary_alone(kind, fake_service, broken_service, recording,
                                                  config_root, api_key_file, notifications, capsys):
    primary = fake_service(asr_reply("我用派森写代码，顺便测试一下润色"))
    secondary_url, secondary = broken_service(kind, asr_reply("I use Python"))
    polishing = fake_service(polish_reply("我用 Python 写代码。"))

    exit_code = run_cli(recording, config_root, api_key_file, primary.base_url, secondary_url,
                        polishing.base_url, model="gpt-x")

    assert exit_code == 0
    assert capsys.readouterr().out.strip() == "我用 Python 写代码。"
    assert_reported_once(notifications, config_root, "secondary ASR service", EXPECTED_REASON[kind])
    assert len(polishing.requests) == 1
    user = polishing.requests[0].json()["messages"][1]
    assert user == {"role": "user", "content": "Chinese ASR: 我用派森写代码，顺便测试一下润色"}
    assert len(primary.requests) == 1
    if secondary is not None:
        assert len(secondary.requests) == 1
    rows = read_rows(config_root / "transcriptions.csv")
    assert rows[1][2:10] == ["我用派森写代码，顺便测试一下润色", "", "我用 Python 写代码。", "gpt-x", "secondary_asr", *POLISH_ON_TAIL]


def test_secondary_and_polish_fail_outputs_primary(fake_service, recording, config_root,
                                                   api_key_file, notifications, capsys):
    primary = fake_service(asr_reply(LONG_PRIMARY))
    secondary = fake_service(lambda _r: (500, {"error": "whisper down"}))
    polishing = fake_service(lambda _r: (500, {"error": "polish down"}))

    exit_code = run_cli(recording, config_root, api_key_file, primary.base_url, secondary.base_url,
                        polishing.base_url)

    assert exit_code == 0
    assert capsys.readouterr().out.strip() == LONG_PRIMARY
    bodies = [body for _summary, body in notifications]
    assert len(bodies) == 2
    assert "secondary ASR service" in bodies[0] and "whisper down" in bodies[0]
    assert "Polishing endpoint" in bodies[1] and "polish down" in bodies[1]
    log = log_text(config_root)
    assert all(body in log for body in bodies)
    assert len(secondary.requests) == 1 and len(polishing.requests) == 1
    assert read_rows(config_root / "transcriptions.csv")[1][5:7] == ["test-model", "secondary_asr+polish"]


@pytest.mark.parametrize("silence", ["", "  \n"])
def test_silent_recording_types_nothing_and_reports_nothing(silence, fake_service, recording, config_root,
                                                            api_key_file, notifications, capsys):
    primary = fake_service(asr_reply(silence))
    secondary = fake_service(asr_reply("you"))
    polishing = fake_service(polish_reply("润色。"))

    exit_code = run_cli(recording, config_root, api_key_file, primary.base_url, secondary.base_url,
                        polishing.base_url)

    assert exit_code == 0
    assert capsys.readouterr().out.strip() == ""
    assert notifications == []
    assert polishing.requests == []
    assert read_rows(config_root / "transcriptions.csv")[1][4:8] == ["", "", "", "on"]  # no Polish request


# --- success, secrets, log, CSV compatibility --------------------------------------------------

def test_success_sends_no_notification(fake_service, recording, config_root, api_key_file, notifications):
    primary = fake_service(asr_reply("主"))
    secondary = fake_service(asr_reply("second"))
    polishing = fake_service(polish_reply("终。"))

    assert run_cli(recording, config_root, api_key_file, primary.base_url, secondary.base_url,
                   polishing.base_url) == 0

    assert notifications == []
    assert not (config_root / "errors.log").exists()
    assert read_rows(config_root / "transcriptions.csv")[1][6] == ""


def test_api_key_echoed_by_endpoint_is_redacted(fake_service, recording, config_root, api_key_file,
                                                notifications):
    primary = fake_service(asr_reply(LONG_PRIMARY))
    secondary = fake_service(asr_reply("second"))
    polishing = fake_service(lambda request: (401, {"error": f"bad key {request.headers['Authorization']}"}))

    run_cli(recording, config_root, api_key_file, primary.base_url, secondary.base_url, polishing.base_url)

    summary, body = notifications[0]
    assert "HTTP 401" in body
    assert API_KEY not in summary + body
    assert API_KEY not in log_text(config_root)


def test_long_error_body_is_reported_in_full(fake_service, recording, config_root, api_key_file,
                                             notifications):
    long_error = "x" * 3000 + "END"
    primary = fake_service(asr_reply(LONG_PRIMARY))
    secondary = fake_service(asr_reply("second"))
    polishing = fake_service(lambda _r: (500, {"error": long_error}))

    run_cli(recording, config_root, api_key_file, primary.base_url, secondary.base_url, polishing.base_url)

    assert long_error in notifications[0][1]
    assert long_error in log_text(config_root)


def test_log_is_appended_across_utterances(fake_service, recording, config_root, api_key_file,
                                           notifications):
    primary = fake_service(asr_reply(LONG_PRIMARY))
    secondary = fake_service(asr_reply("second"))
    polishing = fake_service(lambda _r: (500, {"error": "down"}))

    for _ in range(2):
        run_cli(recording, config_root, api_key_file, primary.base_url, secondary.base_url, polishing.base_url)

    assert len(notifications) == 2
    assert log_text(config_root).count("Polishing endpoint") == 2


def test_legacy_csv_without_failed_step_gets_column_appended(fake_service, recording, config_root,
                                                             api_key_file):
    legacy_header = CSV_HEADER[:6]
    legacy_row = ["2026-01-01 00:00:00", "/old.wav", "旧", "old", "旧。", "gemini-merge"]
    config_root.mkdir()
    with open(config_root / "transcriptions.csv", "w", newline="", encoding="utf-8") as f:
        csv.writer(f).writerows([legacy_header, legacy_row])
    primary = fake_service(asr_reply(LONG_PRIMARY))
    secondary = fake_service(asr_reply("second"))
    polishing = fake_service(lambda _r: (500, {"error": "down"}))

    run_cli(recording, config_root, api_key_file, primary.base_url, secondary.base_url, polishing.base_url)

    rows = read_rows(config_root / "transcriptions.csv")
    assert rows[0] == CSV_HEADER
    assert rows[1] == legacy_row
    assert rows[2][6] == "polish"
    with open(config_root / "transcriptions.csv", newline="", encoding="utf-8") as f:
        records = list(csv.DictReader(f))
    assert records[0]["polished"] == "旧。" and records[1]["failed_step"] == "polish"


# --- the desktop notifier itself ---------------------------------------------------------------

def test_notify_send_invokes_notify_send_command(monkeypatch):
    monkeypatch.undo()  # drop the autouse recorder; test the real notifier with a fake subprocess
    calls = []
    monkeypatch.setattr(reporting.subprocess, "run", lambda argv, **kwargs: calls.append(argv))

    reporting.notify_send("Votype error", "Polishing endpoint failed: HTTP 500")

    assert len(calls) == 1
    assert calls[0][0] == "notify-send"
    assert calls[0][-2:] == ["Votype error", "Polishing endpoint failed: HTTP 500"]


@pytest.mark.parametrize("error", [FileNotFoundError("notify-send"),
                                   subprocess.TimeoutExpired("notify-send", 5)])
def test_notify_send_failure_does_not_raise(monkeypatch, error):
    monkeypatch.undo()

    def boom(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(reporting.subprocess, "run", boom)

    reporting.notify_send("Votype error", "body")  # must not raise


def test_notifier_failure_is_logged(tmp_path):
    def broken_notifier(_summary, _body):
        raise OSError("no display")

    reporter = reporting.Reporter(tmp_path / "errors.log", notify=broken_notifier)
    reporter.report("Polishing endpoint failed: down")

    assert "Polishing endpoint failed: down" in (tmp_path / "errors.log").read_text(encoding="utf-8")


def test_unwritable_error_log_still_notifies_with_the_reason(tmp_path, notifications):
    """Decision 7a: when errors.log cannot be written (disk full, permissions), the failure must still
    reach the user, and the notification says why the log is missing."""
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0o555)
    try:
        reported = Reporter(locked / "errors.log").report("primary ASR service failed: HTTP 500. Nothing was typed.")
    finally:
        locked.chmod(0o755)

    assert len(notifications) == 1
    body = notifications[0][1]
    assert body == reported
    assert body.startswith("primary ASR service failed: HTTP 500. Nothing was typed.")
    assert "errors.log" in body and "Permission denied" in body


@pytest.mark.parametrize("key_state", ["missing", "empty"])
def test_unreadable_api_key_file_outputs_primary_text(fake_service, recording, config_root, tmp_path, capsys,
                                                      notifications, key_state):
    """Decision 5a: an API key file that is missing or empty is a Polish failure: the primary text is the
    output, reported once naming the file, the CSV row says polish, and no Polish request is sent."""
    key_file = tmp_path / "client_api_key"
    if key_state == "empty":
        key_file.write_text("  \n")
    primary, secondary = fake_service(asr_reply(LONG_PRIMARY)), fake_service(asr_reply("second"))
    polishing = fake_service(polish_reply("润色。"))

    exit_code = run_cli(recording, config_root, key_file, primary.base_url, secondary.base_url, polishing.base_url)

    captured = capsys.readouterr()
    assert exit_code == 0
    assert captured.out.strip() == LONG_PRIMARY
    assert len(notifications) == 1
    body = notifications[0][1]
    assert "Polishing endpoint" in body and str(key_file) in body and "unpolished" in body
    assert body in (config_root / "errors.log").read_text(encoding="utf-8")
    assert polishing.requests == []
    assert len(primary.requests) == 1 and len(secondary.requests) == 1
    row = read_rows(config_root / "transcriptions.csv")[1]
    assert (row[2], row[4], row[6]) == (LONG_PRIMARY, LONG_PRIMARY, "polish")
