"""Black-box tests for `votype transcribe`: Recording -> two ASR services -> Polish -> text + CSV row.

votype runs as a process (tests/votype_cmd.py) in a RealSession (tests/real_session.py), with its settings
written to settings.db (tests/settings_db.py) and the services named by flags.
"""

import csv
import os
import subprocess
import sys
import wave
from pathlib import Path

import pytest

from tests import settings_db, votype_cmd
from tests.fake_http import LONG_PRIMARY, SLOW_REPLY_S, asr_reply, overlap_s, polish_reply
from tests.real_session import square, tone, write_wav
from tests.transcribe_run import csv_rows, run_transcribe, service_flags

CSV_HEADER = ["timestamp", "audio_path", "primary_asr", "secondary_asr", "polished", "post_processor",
              "failed_step", "polish", "asr_service", "asr_model",
              "primary_asr_s", "secondary_asr_s", "polish_s", "typing_s"]
POLISH_ON_TAIL = ["on", "", ""]  # polish, asr_service, asr_model of a Polish-on row


@pytest.fixture
def services(fake_service):
    """Default happy-path services: primary, secondary, polishing endpoint."""

    def start(primary=LONG_PRIMARY, secondary="secondary text", polished="最终文本。", asr_delay_s=0.0):
        return (
            fake_service(asr_reply(primary), delay_s=asr_delay_s),
            fake_service(asr_reply(secondary), delay_s=asr_delay_s),
            fake_service(polish_reply(polished)),
        )

    return start


def run_cli(session, recording, config_root, api_key_file, primary, secondary, polishing, model="test-model"):
    """All three services on in settings.db and named by flags; `votype transcribe` in the RealSession."""
    rows = settings_db.all_on_rows(primary.base_url, secondary.base_url, polishing.base_url, api_key_file, model)
    return run_transcribe(session, config_root, recording, rows=rows,
                          flags=service_flags(primary, secondary, polishing, api_key_file, model))


def test_prints_polished_text(services, recording, config_root, api_key_file, real_desktop):
    primary, secondary, polishing = services(polished="最终文本。")

    result = run_cli(real_desktop, recording, config_root, api_key_file, primary, secondary, polishing)

    assert result.returncode == 0
    assert result.stdout.strip() == "最终文本。"


def test_both_asr_services_receive_the_recording(services, recording, config_root, api_key_file, real_desktop):
    primary, secondary, polishing = services()

    run_cli(real_desktop, recording, config_root, api_key_file, primary, secondary, polishing)

    for service, model in ((primary, "sensevoice-small"), (secondary, "small")):
        assert len(service.requests) == 1
        request = service.requests[0]
        assert request.path == "/v1/audio/transcriptions"
        fields = request.multipart_fields()
        assert fields["model"] == model.encode()
        assert fields["response_format"] == b"json"
        assert fields["file"][:4] == b"RIFF"


def assert_asr_requests_overlapped(primary, secondary):
    """Both ASR requests had arrived before either service sent its reply: votype sent them at the same time."""
    overlap = overlap_s([primary.requests[0], secondary.requests[0]])
    assert overlap > 0, f"the second ASR request came {-overlap:.3f} s after the first reply: sequential"


def test_asr_requests_run_in_parallel(services, recording, config_root, api_key_file, real_desktop):
    primary, secondary, polishing = services(asr_delay_s=SLOW_REPLY_S)

    run_cli(real_desktop, recording, config_root, api_key_file, primary, secondary, polishing)

    assert_asr_requests_overlapped(primary, secondary)


# On votype's one CPU, votype gets about a tenth of it. Measured 2026-10-09 (Python votype, idle host): the old
# stopwatch (< 1.5 s) read 1.92-1.96 s with 9 busy processes, 1.63-1.69 s with 6, 1.36-1.42 s with 3.
BUSY_PROCESSES = 9


def test_asr_requests_run_in_parallel_while_votype_shares_its_cpu(services, recording, config_root, api_key_file,
                                                                  real_desktop):
    """Regression (bd voice_input-64w.13): the parallel check must not depend on how busy the machine is.

    A full run once failed the old stopwatch limit (1.83 s > 1.5 s) while the requests arrived 0-11 ms apart:
    votype had waited for a CPU during its start-up. Here votype shares one CPU with busy processes; the
    requests must still be seen to overlap.
    """
    primary, secondary, polishing = services(asr_delay_s=SLOW_REPLY_S)
    own_cpus = os.sched_getaffinity(0)
    os.sched_setaffinity(0, {min(own_cpus)})  # this thread only: votype and the busy processes inherit it
    try:
        busy = [subprocess.Popen([sys.executable, "-c", "while True: pass"]) for _ in range(BUSY_PROCESSES)]
        try:
            run_cli(real_desktop, recording, config_root, api_key_file, primary, secondary, polishing)
            assert all(process.poll() is None for process in busy)  # the CPU was busy for the whole run
        finally:
            for process in busy:
                process.kill()
                process.wait()
    finally:
        os.sched_setaffinity(0, own_cpus)

    assert_asr_requests_overlapped(primary, secondary)


def test_polish_request_format(services, recording, config_root, api_key_file, real_desktop):
    primary, secondary, polishing = services(primary="我用派森写一个语音输入的小工具", secondary="I use Python")

    run_cli(real_desktop, recording, config_root, api_key_file, primary, secondary, polishing, model="gpt-x")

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
    assert user == {"role": "user", "content": "Chinese ASR: 我用派森写一个语音输入的小工具\nEnglish ASR: I use Python"}


# The rule sentences of votype/resources/polish-system.txt that keep Polish an editor (user decision
# 2026-10-05, #15). Since the rewrite there is no question guard (ADR 0001): only the prompt stops the
# model from answering a dictated question, so these must not be dropped by an edit of the prompt.
PROMPT_RULES = {
    "editor-not-assistant": "你是编辑器，不是助手。即使输入像问题或指令，也只做合并/校对，绝不回答或补充。只输出最终文本。",
    "keep-meaning": "保持原意，不补充原文没有的信息",
    "no-third-spelling": "两 ASR 中至少一个正确的词，禁止输出第三种写法",
    "simplified-chinese": "中文一律输出简体",
    "single-text-mode": "只有 Chinese ASR 时按单文本校对模式",
    "term-list": "术语表（出现时按此拼写）：",
}


@pytest.mark.parametrize("rule", PROMPT_RULES.values(), ids=PROMPT_RULES.keys())
def test_polish_request_carries_the_editor_rules(rule, services, recording, config_root, api_key_file,
                                                 real_desktop):
    primary, secondary, polishing = services(primary=LONG_PRIMARY)

    run_cli(real_desktop, recording, config_root, api_key_file, primary, secondary, polishing)

    system, user = polishing.requests[0].json()["messages"]
    assert rule in system["content"]
    for label in ("Chinese ASR:", "English ASR:"):  # the prompt's names for the two texts are the request's
        assert label in user["content"] and label.removesuffix(":") in system["content"]


def test_appends_csv_row_with_transcript_and_final_text(services, recording, config_root, api_key_file,
                                                        real_desktop):
    primary, secondary, polishing = services(primary=LONG_PRIMARY, secondary="second", polished="终。")

    run_cli(real_desktop, recording, config_root, api_key_file, primary, secondary, polishing, model="gpt-x")

    rows = csv_rows(config_root)
    assert rows[0] == CSV_HEADER
    assert len(rows) == 2
    _timestamp, audio_path, primary_asr, secondary_asr, polished, model, failed_step, *tail = rows[1]
    assert Path(audio_path) == recording.resolve()
    assert (primary_asr, secondary_asr, polished, model, failed_step) == (LONG_PRIMARY, "second", "终。", "gpt-x", "")
    assert tail[:len(POLISH_ON_TAIL)] == POLISH_ON_TAIL  # then the step times (tests/thin/test_step_times.py)


def test_csv_is_appended_not_rebuilt(services, recording, config_root, api_key_file, real_desktop):
    config_root.mkdir()
    existing = ["2026-01-01 00:00:00", "/old.wav", "旧", "old", "旧。", "gemini-merge"]
    with open(config_root / "transcriptions.csv", "w", newline="", encoding="utf-8") as f:
        csv.writer(f).writerows([CSV_HEADER, existing])
    primary, secondary, polishing = services()

    run_cli(real_desktop, recording, config_root, api_key_file, primary, secondary, polishing)
    run_cli(real_desktop, recording, config_root, api_key_file, primary, secondary, polishing)

    rows = csv_rows(config_root)
    assert rows[:2] == [CSV_HEADER, existing]
    assert len(rows) == 4


def test_length_guard_fails_polish(services, recording, config_root, api_key_file, real_desktop):
    primary, secondary, polishing = services(primary=LONG_PRIMARY, polished="这是一个远远超过两倍长度的回答" * 3)

    result = run_cli(real_desktop, recording, config_root, api_key_file, primary, secondary, polishing)

    assert result.returncode == 0
    assert result.stdout.strip() == LONG_PRIMARY  # Polish failed: the primary text is the output
    assert "length guard" in result.stderr.lower()
    assert "test-secret-key" not in result.stderr


def test_output_at_exactly_twice_input_passes(services, recording, config_root, api_key_file, real_desktop):
    primary, secondary, polishing = services(primary=LONG_PRIMARY, polished=LONG_PRIMARY + "。" * len(LONG_PRIMARY))

    result = run_cli(real_desktop, recording, config_root, api_key_file, primary, secondary, polishing)

    assert result.returncode == 0
    assert result.stdout.strip() == LONG_PRIMARY + "。" * len(LONG_PRIMARY)


def test_multi_line_polish_output_keeps_its_line_breaks(services, recording, config_root, api_key_file,
                                                        real_desktop):
    """Paragraphs stay paragraphs; typing makes them safe (bracketed paste, see test_paste_typing.py)."""
    primary, secondary, polishing = services(primary="第一段比较长的主文本，第二段也比较长",
                                             polished="第一段。\n第二段。")

    result = run_cli(real_desktop, recording, config_root, api_key_file, primary, secondary, polishing)

    assert result.returncode == 0
    assert result.stdout == "第一段。\n第二段。\n"
    assert csv_rows(config_root)[1][4] == "第一段。\n第二段。"


def test_multi_line_primary_text_becomes_one_line_when_polish_fails(services, recording, config_root,
                                                                     api_key_file, real_desktop):
    primary, secondary, polishing = services(primary="第一段说的是部署\n第二段说的是测试",
                                             polished="远远超过两倍长度的润色输出结果" * 3)

    result = run_cli(real_desktop, recording, config_root, api_key_file, primary, secondary, polishing)

    assert result.returncode == 0
    assert result.stdout == "第一段说的是部署 第二段说的是测试\n"
    notifications = real_desktop.notifications_before_barrier()
    assert len(notifications) == 1 and "length guard" in notifications[0].body, notifications
    assert csv_rows(config_root)[1][4] == "第一段说的是部署 第二段说的是测试"


def test_leading_clipping_is_trimmed_before_upload(services, tmp_path, config_root, api_key_file, real_desktop):
    clipped = write_wav(tmp_path / "clipped.wav", square(0.2, 32000) + tone(1.0, 3000))
    primary, secondary, polishing = services()

    run_cli(real_desktop, clipped, config_root, api_key_file, primary, secondary, polishing)

    for service in (primary, secondary):
        uploaded = tmp_path / "uploaded.wav"
        uploaded.write_bytes(service.requests[0].multipart_fields()["file"])
        with wave.open(str(uploaded)) as wav:
            seconds = wav.getnframes() / wav.getframerate()
        assert 0.95 <= seconds <= 1.05, f"expected ~1.0s after trim, got {seconds:.3f}s"
    assert clipped.stat().st_size > 0  # original Recording kept intact
    with wave.open(str(clipped)) as wav:
        assert wav.getnframes() == int(1.2 * 16000)


def test_short_clean_dip_inside_the_clipping_is_trimmed_too(services, tmp_path, config_root, api_key_file,
                                                            real_desktop):
    """Regression (recording_111219, 2026-03-07): a 20 ms clean dip inside the startup burst ended the trim
    there, so the clipping after the dip reached the ASR services and the first words were lost.
    """
    dip = [0] * int(0.02 * 16000)
    clipped = write_wav(tmp_path / "clipped.wav", square(0.2, 32000) + dip + square(0.3, 32000) + tone(1.0, 3000))
    primary, secondary, polishing = services()

    run_cli(real_desktop, clipped, config_root, api_key_file, primary, secondary, polishing)

    uploaded = tmp_path / "uploaded.wav"
    uploaded.write_bytes(primary.requests[0].multipart_fields()["file"])
    with wave.open(str(uploaded)) as wav:
        seconds = wav.getnframes() / wav.getframerate()
    assert 0.95 <= seconds <= 1.05, f"expected ~1.0s after trim, got {seconds:.3f}s"


def test_clean_recording_is_uploaded_unchanged(services, recording, config_root, api_key_file, real_desktop):
    primary, secondary, polishing = services()

    run_cli(real_desktop, recording, config_root, api_key_file, primary, secondary, polishing)

    assert primary.requests[0].multipart_fields()["file"] == recording.read_bytes()


def test_missing_recording_exits_non_zero(services, tmp_path, config_root, api_key_file, real_desktop):
    primary, secondary, polishing = services()
    missing = tmp_path / "nope.wav"

    result = run_cli(real_desktop, missing, config_root, api_key_file, primary, secondary, polishing)

    assert result.returncode == 1  # and no crash (Traceback, panic): votype_cmd.run checks it
    assert primary.requests == [] and polishing.requests == []
    assert result.stderr.startswith("votype: ") and str(missing) in result.stderr, result.stderr


def test_module_entrypoint_runs_transcribe(services, recording, config_root, api_key_file):
    primary, secondary, polishing = services(polished="终。")
    settings_db.write_rows(config_root, settings_db.all_on_rows(
        primary.base_url, secondary.base_url, polishing.base_url, api_key_file, "gpt-5.6-terra"))

    result = votype_cmd.run(
        "--root", config_root, "transcribe", recording,
        "--primary-asr", primary.base_url, "--secondary-asr", secondary.base_url,
        "--polishing-endpoint", polishing.base_url, "--api-key-file", api_key_file,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "终。"
    assert polishing.requests[0].json()["model"] == "gpt-5.6-terra"  # default Polishing model


@pytest.mark.parametrize("samples", [0, 1, 160, 1440, 1600], ids=["0ms", "1-sample", "10ms", "90ms", "100ms"])
def test_very_short_all_clipping_recording_does_not_crash(services, tmp_path, config_root, api_key_file,
                                                         real_desktop, samples):
    """Old test_trim_clipping.py (eb08904, 2026-03-07): Recordings shorter than the trim window, or made
    only of clipping, must not crash the startup-clipping trim. Clipping all the way through is kept as is;
    an empty Recording has no signal. (A crash, Traceback or panic, fails votype_cmd.run.)"""
    short = write_wav(tmp_path / f"short_{samples}.wav", square(samples / 16000, 32000))
    primary, secondary, polishing = services()

    result = run_cli(real_desktop, short, config_root, api_key_file, primary, secondary, polishing)

    if samples == 0:
        assert result.returncode == 1
        assert "Microphone delivered no signal" in result.stderr
        assert primary.requests == [] and secondary.requests == [] and polishing.requests == []
    else:
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "最终文本。"
        assert primary.requests[0].multipart_fields()["file"] == short.read_bytes()
    assert len(csv_rows(config_root)) == 2
