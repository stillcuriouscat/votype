"""Black-box tests for `votype transcribe`: Recording -> two ASR services -> Polish -> text + CSV row."""

import csv
import subprocess
import sys
import time
import wave
from pathlib import Path

import pytest

from tests.thin.conftest import asr_reply, polish_reply, square, tone, write_wav
from votype import cli

REPO_ROOT = Path(__file__).resolve().parents[2]
CSV_HEADER = ["timestamp", "audio_path", "primary_asr", "secondary_asr", "polished", "post_processor",
              "failed_step", "polish", "asr_service", "asr_model"]
POLISH_ON_TAIL = ["on", "", ""]  # polish, asr_service, asr_model of a Polish-on row


@pytest.fixture
def services(fake_service):
    """Default happy-path services: primary, secondary, polishing endpoint."""

    def start(primary="主文本", secondary="secondary text", polished="最终文本。", asr_delay_s=0.0):
        return (
            fake_service(asr_reply(primary), delay_s=asr_delay_s),
            fake_service(asr_reply(secondary), delay_s=asr_delay_s),
            fake_service(polish_reply(polished)),
        )

    return start


def run_cli(recording, config_root, api_key_file, primary, secondary, polishing, model="test-model"):
    return cli.main([
        "--root", str(config_root),
        "transcribe", str(recording),
        "--primary-asr", primary.base_url,
        "--secondary-asr", secondary.base_url,
        "--polishing-endpoint", polishing.base_url,
        "--polishing-model", model,
        "--api-key-file", str(api_key_file),
    ])


def read_rows(csv_path: Path) -> list[list[str]]:
    with open(csv_path, newline="", encoding="utf-8") as f:
        return list(csv.reader(f))


def test_prints_polished_text(services, recording, config_root, api_key_file, capsys):
    primary, secondary, polishing = services(polished="最终文本。")

    assert run_cli(recording, config_root, api_key_file, primary, secondary, polishing) == 0

    assert capsys.readouterr().out.strip() == "最终文本。"


def test_both_asr_services_receive_the_recording(services, recording, config_root, api_key_file):
    primary, secondary, polishing = services()

    run_cli(recording, config_root, api_key_file, primary, secondary, polishing)

    for service, model in ((primary, "sensevoice-small"), (secondary, "small")):
        assert len(service.requests) == 1
        request = service.requests[0]
        assert request.path == "/v1/audio/transcriptions"
        fields = request.multipart_fields()
        assert fields["model"] == model.encode()
        assert fields["response_format"] == b"json"
        assert fields["file"][:4] == b"RIFF"


def test_asr_requests_run_in_parallel(services, recording, config_root, api_key_file):
    primary, secondary, polishing = services(asr_delay_s=1.0)

    started = time.monotonic()
    run_cli(recording, config_root, api_key_file, primary, secondary, polishing)
    elapsed = time.monotonic() - started

    assert elapsed < 1.5, f"ASR requests look sequential: {elapsed:.2f}s"


def test_polish_request_format(services, recording, config_root, api_key_file):
    primary, secondary, polishing = services(primary="我用派森", secondary="I use Python")

    run_cli(recording, config_root, api_key_file, primary, secondary, polishing, model="gpt-x")

    assert len(polishing.requests) == 1
    request = polishing.requests[0]
    assert request.path == "/v1/chat/completions"
    assert request.headers["Authorization"] == "Bearer test-secret-key"
    body = request.json()
    assert body["model"] == "gpt-x"
    system, user = body["messages"]
    assert system["role"] == "system"
    assert "你是语音转写合并编辑器" in system["content"]  # the merge prompt
    assert "PostgreSQL" in system["content"] and "Votype" in system["content"]  # the Term list
    assert user == {"role": "user", "content": "Chinese ASR: 我用派森\nEnglish ASR: I use Python"}


def test_appends_csv_row_with_transcript_and_final_text(services, recording, config_root, api_key_file):
    primary, secondary, polishing = services(primary="主", secondary="second", polished="终。")

    run_cli(recording, config_root, api_key_file, primary, secondary, polishing, model="gpt-x")

    rows = read_rows(config_root / "transcriptions.csv")
    assert rows[0] == CSV_HEADER
    assert len(rows) == 2
    _timestamp, audio_path, primary_asr, secondary_asr, polished, model, failed_step, *tail = rows[1]
    assert Path(audio_path) == recording.resolve()
    assert (primary_asr, secondary_asr, polished, model, failed_step) == ("主", "second", "终。", "gpt-x", "")
    assert tail == POLISH_ON_TAIL


def test_csv_is_appended_not_rebuilt(services, recording, config_root, api_key_file):
    config_root.mkdir()
    existing = ["2026-01-01 00:00:00", "/old.wav", "旧", "old", "旧。", "gemini-merge"]
    with open(config_root / "transcriptions.csv", "w", newline="", encoding="utf-8") as f:
        csv.writer(f).writerows([CSV_HEADER, existing])
    primary, secondary, polishing = services()

    run_cli(recording, config_root, api_key_file, primary, secondary, polishing)
    run_cli(recording, config_root, api_key_file, primary, secondary, polishing)

    rows = read_rows(config_root / "transcriptions.csv")
    assert rows[:2] == [CSV_HEADER, existing]
    assert len(rows) == 4


def test_length_guard_fails_polish(services, recording, config_root, api_key_file, capsys):
    primary, secondary, polishing = services(primary="短句", polished="这是一个远远超过两倍长度的回答")

    exit_code = run_cli(recording, config_root, api_key_file, primary, secondary, polishing)

    captured = capsys.readouterr()
    assert exit_code == 0
    assert captured.out.strip() == "短句"  # Polish failed: the primary text is the output
    assert "length guard" in captured.err.lower()
    assert "test-secret-key" not in captured.err


def test_output_at_exactly_twice_input_passes(services, recording, config_root, api_key_file, capsys):
    primary, secondary, polishing = services(primary="短句", polished="短句。。")

    assert run_cli(recording, config_root, api_key_file, primary, secondary, polishing) == 0
    assert capsys.readouterr().out.strip() == "短句。。"


def test_multi_line_polish_output_becomes_one_line(services, recording, config_root, api_key_file, capsys):
    """Typed into a terminal, each newline would press Enter and run half a command."""
    primary, secondary, polishing = services(primary="第一行第二行第三行都是比较长的主文本内容",
                                             polished="line one\nline two\r\n  line three ")

    assert run_cli(recording, config_root, api_key_file, primary, secondary, polishing) == 0

    assert capsys.readouterr().out == "line one line two line three\n"
    assert read_rows(config_root / "transcriptions.csv")[1][4] == "line one line two line three"


def test_multi_line_primary_text_becomes_one_line_when_polish_fails(services, recording, config_root,
                                                                     api_key_file, capsys, notifications):
    primary, secondary, polishing = services(primary="第一段\n第二段", polished="远远超过两倍长度的润色输出结果")

    assert run_cli(recording, config_root, api_key_file, primary, secondary, polishing) == 0

    assert capsys.readouterr().out == "第一段 第二段\n"
    assert len(notifications) == 1 and "length guard" in notifications[0][1]
    assert read_rows(config_root / "transcriptions.csv")[1][4] == "第一段 第二段"


def test_leading_clipping_is_trimmed_before_upload(services, tmp_path, config_root, api_key_file):
    clipped = write_wav(tmp_path / "clipped.wav", square(0.2, 32000) + tone(1.0, 3000))
    primary, secondary, polishing = services()

    run_cli(clipped, config_root, api_key_file, primary, secondary, polishing)

    for service in (primary, secondary):
        uploaded = tmp_path / "uploaded.wav"
        uploaded.write_bytes(service.requests[0].multipart_fields()["file"])
        with wave.open(str(uploaded)) as wav:
            seconds = wav.getnframes() / wav.getframerate()
        assert 0.95 <= seconds <= 1.05, f"expected ~1.0s after trim, got {seconds:.3f}s"
    assert clipped.stat().st_size > 0  # original Recording kept intact
    with wave.open(str(clipped)) as wav:
        assert wav.getnframes() == int(1.2 * 16000)


def test_clean_recording_is_uploaded_unchanged(services, recording, config_root, api_key_file):
    primary, secondary, polishing = services()

    run_cli(recording, config_root, api_key_file, primary, secondary, polishing)

    assert primary.requests[0].multipart_fields()["file"] == recording.read_bytes()


def test_missing_recording_exits_non_zero(services, tmp_path, config_root, api_key_file, capsys):
    primary, secondary, polishing = services()

    exit_code = run_cli(tmp_path / "nope.wav", config_root, api_key_file, primary, secondary, polishing)

    assert exit_code != 0
    assert primary.requests == [] and polishing.requests == []


def test_module_entrypoint_runs_transcribe(services, recording, config_root, api_key_file):
    primary, secondary, polishing = services(polished="终。")

    result = subprocess.run(
        [sys.executable, "-m", "votype", "--root", str(config_root),
         "transcribe", str(recording),
         "--primary-asr", primary.base_url, "--secondary-asr", secondary.base_url,
         "--polishing-endpoint", polishing.base_url, "--api-key-file", str(api_key_file)],
        cwd=REPO_ROOT, capture_output=True, text=True, timeout=30,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "终。"
    assert polishing.requests[0].json()["model"] == "gpt-5.6-terra"  # default Polishing model
