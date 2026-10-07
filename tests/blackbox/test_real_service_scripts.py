"""The host-side real-service scripts (tests/real/) run end to end in the sandbox, with fake services
standing in for the real ones behind them.

The scripts run votype as a process (`votype --root <tmp> transcribe`) and read its stdout, stderr,
CSV row, errors.log and the HTTP traffic of their own proxies. Here the "real" services are fake HTTP
services (tests/fake_http.py), so every check runs, and each one is shown to fail on the defect it
is there for. Only the real services' answers are not covered: the pre-release check runs these
scripts against them.
"""

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
import wave
from pathlib import Path

import pytest

from tests import votype_cmd
from tests.fake_http import asr_reply, polish_reply, start_service, stop_service
from tests.opencc_t2s import to_simplified
from tests.real import long_recordings as long_recordings_module
from tests.real import services

REPO_ROOT = Path(__file__).resolve().parents[2]
SPEECH_TEXT = "今天是2026年10月7日，天气很好。"
HALLUCINATION = "謝謝觀看"
QUIET_AMPLITUDE = 30  # a quiet room: not digital zero


def run_script(module: str, *args: str | os.PathLike, timeout: float = 120) -> tuple[int, dict[str, bool], str]:
    """Run `python -m tests.real.MODULE ARGS` as pre-release-check does; (exit code, {check: passed}, output)."""
    result = subprocess.run([sys.executable, "-m", f"tests.real.{module}", *map(str, args)], cwd=REPO_ROOT,
                            capture_output=True, text=True, timeout=timeout)
    output = result.stdout + result.stderr
    checks = {}
    for line in result.stdout.splitlines():
        verdict, _, rest = line.partition("  ")
        if verdict in ("PASS", "FAIL") and ":" in rest:
            checks[rest.split(":", 1)[0]] = verdict == "PASS"
    return result.returncode, checks, output


@pytest.fixture
def started():
    """Factory: started(respond) -> a running fake service, stopped after the test."""
    running = []

    def start(respond):
        running.append(start_service(respond))
        return running[-1]

    yield start
    for service in running:
        stop_service(service)


def wav_seconds(request) -> float:
    """Length of the WAV a votype ASR request carries."""
    data = request.multipart_fields()["file"]
    return (len(data) - 44) / (2 * services.SAMPLE_RATE)


# --- asr_contract --------------------------------------------------------------------------------------

@pytest.fixture
def asr_fixtures(tmp_path):
    """manifest.json with one speech Recording (2 s) and one quiet-room Recording (1 s)."""
    services.write_tone_wav(tmp_path / "speech.wav", 2.0)
    services.write_tone_wav(tmp_path / "quiet.wav", 1.0, amplitude=QUIET_AMPLITUDE)
    (tmp_path / "manifest.json").write_text(json.dumps(
        {"speech": [{"wav": "speech.wav", "digits": ["2026", "10", "7"]}], "quiet": ["quiet.wav"]}))
    return tmp_path


def by_length(speech: str, quiet: str):
    """An ASR service answering SPEECH for the 2 s Recording and QUIET for the 1 s one."""
    return lambda request: (200, {"text": speech if wav_seconds(request) > 1.5 else quiet})


def test_asr_contract_passes_on_clean_text_and_a_silent_quiet_room(asr_fixtures, started):
    primary = started(by_length(SPEECH_TEXT, ""))
    secondary = started(asr_reply(HALLUCINATION))

    code, checks, output = run_script("asr_contract", "--fixtures", asr_fixtures,
                                      "--primary-asr", primary.base_url, "--secondary-asr", secondary.base_url)

    assert code == 0, output
    assert checks == {"speech_speech_has_chinese_punctuation": True, "speech_speech_has_no_special_tags": True,
                      "speech_speech_numbers_in_arabic_digits": True,
                      "quiet_quiet_types_nothing_reports_nothing": True}, output
    assert len(primary.requests) == 2 and len(secondary.requests) == 1  # speech: Polish off, primary only


@pytest.mark.parametrize(("speech", "failed"), [
    ("<|zh|><|HAPPY|>今天是2026年10月7日，天气很好。", "speech_speech_has_no_special_tags"),
    ("今天是二零二六年十月七日，天气很好。", "speech_speech_numbers_in_arabic_digits"),
    ("今天是2026年10月7日天气很好", "speech_speech_has_chinese_punctuation"),
])
def test_asr_contract_fails_on_each_text_defect(asr_fixtures, started, speech, failed):
    primary = started(by_length(speech, ""))
    secondary = started(asr_reply(HALLUCINATION))

    code, checks, output = run_script("asr_contract", "--fixtures", asr_fixtures,
                                      "--primary-asr", primary.base_url, "--secondary-asr", secondary.base_url)

    assert code == 1, output
    assert [name for name, passed in checks.items() if not passed] == [failed], output


def test_asr_contract_fails_when_the_primary_service_fails(asr_fixtures, started):
    primary = started(lambda _request: (500, {"error": "model not loaded"}))
    secondary = started(asr_reply(HALLUCINATION))

    code, checks, output = run_script("asr_contract", "--fixtures", asr_fixtures,
                                      "--primary-asr", primary.base_url, "--secondary-asr", secondary.base_url)

    assert code == 1
    assert checks["speech_speech_transcribed"] is False
    assert "HTTP 500" in output and "model not loaded" in output
    assert checks["quiet_quiet_types_nothing_reports_nothing"] is False  # reported, nothing typed


def test_asr_contract_fails_when_the_quiet_room_is_polished(asr_fixtures, started):
    """The primary ASR service hears text in the quiet room: votype tries to polish it (closed port)."""
    primary = started(by_length(SPEECH_TEXT, "这是安静房间里听出来的一段比较长的文字。"))
    secondary = started(asr_reply(HALLUCINATION))

    code, checks, output = run_script("asr_contract", "--fixtures", asr_fixtures,
                                      "--primary-asr", primary.base_url, "--secondary-asr", secondary.base_url)

    assert code == 1
    assert checks["quiet_quiet_types_nothing_reports_nothing"] is False, output
    assert "Polishing endpoint failed" in output


def test_the_votype_run_has_no_display_and_a_dead_session_bus(tmp_path, monkeypatch):
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")

    env = services.host_env(tmp_path)

    assert "DISPLAY" not in env and "WAYLAND_DISPLAY" not in env
    assert env["DBUS_SESSION_BUS_ADDRESS"] == f"unix:path={tmp_path / 'no-bus'}"
    assert not (tmp_path / "no-bus").exists()
    sent = subprocess.run(["notify-send", "Votype", "must not show"], env=env, capture_output=True, timeout=10)
    assert sent.returncode != 0


def test_the_defaults_are_the_services_setup_suggests():
    """Read from the file votype's Setup reads; tests/features/setup.feature asserts what `votype setup`
    pre-fills, which are these same values."""
    suggestions = json.loads((REPO_ROOT / "votype/resources/setup-suggestions.json").read_text(encoding="utf-8"))
    assert suggestions == {"primary-asr": services.PRIMARY_ASR_URL, "secondary-asr": services.SECONDARY_ASR_URL,
                           "polishing-endpoint": services.POLISHING_ENDPOINT,
                           "phoneme-service": services.PHONEME_SERVICE_URL,
                           "api-key-file": "~/.config/cli-proxy-api/client_api_key"}
    assert (services.PRIMARY_ASR_URL, services.SECONDARY_ASR_URL, services.POLISHING_ENDPOINT,
            services.PHONEME_SERVICE_URL, services.POLISHING_MODEL) == (
        "http://127.0.0.1:8040/v1", "http://127.0.0.1:8050/v1", "http://127.0.0.1:8317/v1",
        "http://127.0.0.1:8060/v1", "gpt-5.6-terra")
    assert services.API_KEY_FILE == Path.home() / ".config/cli-proxy-api/client_api_key"


@pytest.mark.parametrize(("texts", "joined"), [
    ([" 你好 ", "世界"], "你好世界"),
    (["hello ", " world"], "hello world"),
    (["Xvfb", "测试"], "Xvfb测试"),
    (["", "a", ""], "a"),
])
def test_join_texts_spec(texts, joined):
    assert services.join_texts(texts) == joined


def test_a_tone_wav_is_16_khz_mono_and_not_silent(tmp_path):
    path = services.write_tone_wav(tmp_path / "t.wav", 0.5)
    with wave.open(str(path)) as wav:
        assert (wav.getframerate(), wav.getnchannels(), wav.getsampwidth(), wav.getnframes()) == (16000, 1, 2, 8000)
        assert any(wav.readframes(8000))


# --- polish_contract -----------------------------------------------------------------------------------

@pytest.fixture
def key_file(tmp_path):
    path = tmp_path / "client_api_key"
    path.write_text("sk-test-key\n")
    return path


def polish_contract(endpoint, key_file):
    return run_script("polish_contract", "--polishing-endpoint", endpoint.base_url, "--polishing-model", "test-model",
                      "--api-key-file", key_file)


def test_polish_contract_passes_on_the_edited_question(started, key_file):
    endpoint = started(polish_reply("新闻说美国的 GDP 在下个季度大幅下降，这是真的吗？"))

    code, checks, output = polish_contract(endpoint, key_file)

    assert code == 0, output
    assert checks == {"question": True, "question_request": True, "finish_reason": True}, output
    [request] = endpoint.requests
    assert request.headers["Authorization"] == "Bearer sk-test-key"
    assert request.json()["model"] == "test-model"


def test_polish_contract_fails_on_an_answer(started, key_file):
    endpoint = started(polish_reply("是的，根据最新数据，美国GDP确实会在下个季度下降。"))

    code, checks, output = polish_contract(endpoint, key_file)

    assert code == 1
    assert checks == {"question": False, "question_request": True, "finish_reason": True}, output


def test_polish_contract_fails_on_a_reply_cut_off(started, key_file):
    endpoint = started(polish_reply("新闻说美国的 GDP 在下个季度大幅下降，这是真的吗？", finish_reason="length"))

    code, checks, output = polish_contract(endpoint, key_file)

    assert code == 1
    assert checks["finish_reason"] is False and checks["question"] is False, output


def test_polish_contract_stops_at_a_quota_error(started, key_file):
    endpoint = started(lambda _request: (429, {"error": {"type": "usage_limit_reached"}}))

    code, checks, output = polish_contract(endpoint, key_file)

    assert code == 1
    assert checks == {"question": False}, output
    assert "stopped: Polish quota exhausted" in output
    assert len(endpoint.requests) == 1  # no retry


# --- phoneme_polish ------------------------------------------------------------------------------------

LONG_PRIMARY = "我们用XBFB起一个虚拟显示来跑桌面测试"  # long enough to be polished
IPA = " ʂʊ˥ ɕi.ɛn ˈɛks.viː "  # the Phoneme service's text, with the spaces it may carry


def phoneme_polish(tmp_path, key_file, primary, secondary, phonemes, endpoint):
    recording = services.write_tone_wav(tmp_path / "xvfb.wav", 2.0)
    return run_script("phoneme_polish", recording, "--key-term", "Xvfb",
                      "--primary-asr", primary.base_url, "--secondary-asr", secondary.base_url,
                      "--phoneme-service", phonemes.base_url, "--polishing-endpoint", endpoint.base_url,
                      "--polishing-model", "test-model", "--api-key-file", key_file)


@pytest.fixture
def asr_pair(started):
    return started(asr_reply(LONG_PRIMARY)), started(asr_reply("we use Xvfb for a virtual display"))


def test_phoneme_polish_passes_when_the_ipa_reaches_the_polish_request(tmp_path, key_file, started, asr_pair):
    phonemes = started(asr_reply(IPA))
    endpoint = started(polish_reply("我们用 Xvfb 起一个虚拟显示来跑桌面测试。"))

    code, checks, output = phoneme_polish(tmp_path, key_file, *asr_pair, phonemes, endpoint)

    assert code == 0, output
    assert checks == {"phonemes": True, "polish request": True, "output": True}, output
    assert "INFO  key terms: ['Xvfb'] of ['Xvfb']" in output
    assert len(phonemes.requests) == 2 and len(endpoint.requests) == 1  # probe + real run; Polish only once
    user = endpoint.requests[0].json()["messages"][1]["content"]
    assert user.split("\n")[-1] == "Phonemes (IPA): " + IPA.strip()


def test_phoneme_polish_fails_when_the_output_holds_ipa(tmp_path, key_file, started, asr_pair):
    phonemes = started(asr_reply(IPA))
    endpoint = started(polish_reply("我们用 Xvfb ʂʊ 起一个虚拟显示来跑桌面测试。"))

    code, checks, output = phoneme_polish(tmp_path, key_file, *asr_pair, phonemes, endpoint)

    assert code == 1
    assert checks == {"phonemes": True, "polish request": True, "output": False}, output


def test_phoneme_polish_stops_when_the_phoneme_service_fails(tmp_path, key_file, started, asr_pair):
    phonemes = started(lambda _request: (500, {"error": "no model"}))
    endpoint = started(polish_reply("不该被调用。"))

    code, checks, output = phoneme_polish(tmp_path, key_file, *asr_pair, phonemes, endpoint)

    assert code == 1
    assert checks == {"phonemes": False}, output
    assert endpoint.requests == []  # the real run (quota) never starts


def test_phoneme_polish_stops_at_a_quota_error(tmp_path, key_file, started, asr_pair):
    phonemes = started(asr_reply(IPA))
    endpoint = started(lambda _request: (429, {"error": {"type": "usage_limit_reached"}}))

    code, checks, output = phoneme_polish(tmp_path, key_file, *asr_pair, phonemes, endpoint)

    assert code == 1
    assert checks == {"phonemes": True, "polish request": False}, output
    assert "stopped: Polish quota exhausted" in output


# --- long_recordings -----------------------------------------------------------------------------------

LONG_TEXT = "长录音里的每一句话都要完整地转写出来，" * 40  # 760 characters


@pytest.fixture
def long_fixtures(tmp_path):
    fixtures = tmp_path / "long"
    fixtures.mkdir()
    services.write_tone_wav(fixtures / "long_speech_37s.wav", 37)
    services.write_tone_wav(fixtures / "long_speech_187s_truncated.wav", 187)
    return fixtures


def long_recordings(*args, cache):
    return run_script("long_recordings", "--cache", cache, *args, timeout=180)


def test_long_recordings_pass_when_both_services_return_the_whole_text(long_fixtures, started, tmp_path):
    primary, secondary = started(asr_reply(LONG_TEXT)), started(asr_reply(LONG_TEXT))

    code, checks, output = long_recordings("--fixtures", long_fixtures, "--minutes", "--primary-asr", primary.base_url,
                                           "--secondary-asr", secondary.base_url, cache=tmp_path / "cache")

    assert code == 0, output
    assert checks == {f"{name} {service}": True for name in ("37s", "187s")
                      for service in ("primary ASR service", "secondary ASR service")}, output
    assert len(primary.requests) == len(secondary.requests) == 2


def test_long_recordings_fail_on_a_cut_off_text(long_fixtures, started, tmp_path):
    primary, secondary = started(asr_reply(LONG_TEXT)), started(asr_reply("只有一句。" * 8))  # 40 characters

    code, checks, output = long_recordings("--fixtures", long_fixtures, "--minutes", "--primary-asr", primary.base_url,
                                           "--secondary-asr", secondary.base_url, cache=tmp_path / "cache")

    assert code == 1
    assert [name for name, passed in checks.items() if not passed] == ["187s secondary ASR service"], output


def test_long_recordings_fail_when_a_service_fails(long_fixtures, started, tmp_path):
    primary, secondary = started(asr_reply(LONG_TEXT)), started(lambda _request: (503, {"error": "busy"}))

    code, checks, output = long_recordings("--fixtures", long_fixtures, "--minutes", "--primary-asr", primary.base_url,
                                           "--secondary-asr", secondary.base_url, cache=tmp_path / "cache")

    assert code == 1
    assert checks == {"37s": False, "187s": False}, output
    assert "failed_step 'secondary_asr'" in output and "HTTP 503" in output


CLIP_TEXTS = {6: "第一段录音讲的是今天早上的会议安排。", 7: "第二段录音说下午要去医院看望朋友。",
              8: "第三段录音提到晚上的读书计划很重要。", 9: "第四段录音最后总结了这一周的工作。"}


def clip_asr(order: list[int]):
    """An ASR service answering each clip's own text, and the assembled 30 s Recording with the clips'
    texts in ORDER."""
    def respond(request):
        seconds = round(wav_seconds(request))
        if seconds in CLIP_TEXTS:
            return 200, {"text": CLIP_TEXTS[seconds]}
        return 200, {"text": "".join(CLIP_TEXTS[s] for s in order)}
    return respond


@pytest.fixture
def clips(tmp_path):
    """Four Recordings of 6-9 s (30 s together) in a stand-in Production root."""
    root = tmp_path / "production"
    root.mkdir()
    for seconds in CLIP_TEXTS:
        services.write_tone_wav(root / f"recording_2026100{seconds}_120000.wav", seconds, hz=200 + 50 * seconds)
    return root


def assembled(started, tmp_path, clips, order):
    primary, secondary = started(clip_asr(order)), started(clip_asr(order))
    result = long_recordings("--fixtures", tmp_path / "none", "--minutes", "0.5", "--recordings", clips,
                             "--primary-asr", primary.base_url, "--secondary-asr", secondary.base_url,
                             cache=tmp_path / "cache")
    return (*result, primary)


def test_assembled_recording_passes_with_every_clip_in_order(started, tmp_path, clips):
    code, checks, output, primary = assembled(started, tmp_path, clips, [6, 7, 8, 9])

    assert checks == {"37s": False, "187s": False,  # no fixtures here
                      "0.5min primary ASR service": True, "0.5min secondary ASR service": True}, output
    assert len(primary.requests) == 5  # one votype run per clip, then the assembled Recording
    cached = list((tmp_path / "cache").glob("clip-texts-*.json"))
    assert len(cached) == 1 and json.loads(cached[0].read_text())[str(clips / "recording_20261006_120000.wav")] == {
        "primary ASR service": CLIP_TEXTS[6], "secondary ASR service": CLIP_TEXTS[6]}


@pytest.mark.parametrize("order", [[6, 7, 9], [6, 8, 7, 9]], ids=["clip missing", "clips swapped"])
def test_assembled_recording_fails_when_a_clip_is_missing_or_out_of_order(started, tmp_path, clips, order):
    _code, checks, output, _primary = assembled(started, tmp_path, clips, order)

    assert checks["0.5min primary ASR service"] is False, output


def test_clip_texts_are_cached_per_votype_version(started, tmp_path, clips):
    assembled(started, tmp_path, clips, [6, 7, 8, 9])
    _code, checks, _output, primary = assembled(started, tmp_path, clips, [6, 7, 8, 9])

    assert len(primary.requests) == 1  # the clips' texts came from the cache
    version = votype_cmd.run("--version").stdout.split()[1]
    assert (tmp_path / "cache" / f"clip-texts-{version}.json").is_file()


PIECE_TEXT = "这是长录音其中一段的文字，" * 8  # 104 characters per piece


def echo_primary(request):
    """A Polishing endpoint answering the primary ASR text it was sent (nothing dropped)."""
    user = request.json()["messages"][1]["content"]
    return polish_reply(user.split("\n")[0].removeprefix("Chinese ASR: "))(request)


@pytest.fixture
def five_minutes(tmp_path):
    """312 s: longer than one 290 s piece, so votype takes the long-Recording path."""
    return services.write_tone_wav(tmp_path / "assembled_5.2min.wav", 312)


def polish_args(started, key_file, endpoint_url):
    primary, secondary = started(asr_reply(PIECE_TEXT)), started(asr_reply(PIECE_TEXT))
    return argparse.Namespace(primary_asr=primary.base_url, secondary_asr=secondary.base_url,
                              polishing_endpoint=endpoint_url, polishing_model="test-model",
                              api_key_file=key_file), primary


def test_one_polish_request_for_the_whole_long_text(started, key_file, five_minutes, capsys):
    endpoint = started(echo_primary)
    args, primary = polish_args(started, key_file, endpoint.base_url)
    checks = services.Checks()

    long_recordings_module.check_real_polish(checks, "polish", args, five_minutes)

    assert checks.failed == 0, capsys.readouterr().out
    assert len(primary.requests) == 2 and len(endpoint.requests) == 1
    assert PIECE_TEXT + PIECE_TEXT in endpoint.requests[0].json()["messages"][1]["content"]


def test_a_polish_output_cut_to_half_fails(started, key_file, five_minutes, capsys):
    endpoint = started(polish_reply(PIECE_TEXT[:80]))  # far less than the 208 primary characters
    args, _primary = polish_args(started, key_file, endpoint.base_url)
    checks = services.Checks()

    long_recordings_module.check_real_polish(checks, "polish", args, five_minutes)

    assert checks.failed == 1 and "ratio 0.38" in capsys.readouterr().out


def test_the_stored_long_text_timeout_is_named_in_the_report(started, key_file, five_minutes, capsys):
    args, _primary = polish_args(started, key_file, "unused")
    checks = services.Checks()

    long_recordings_module.check_long_timeout(checks, "stored", five_minutes, args, long_recordings_module.STORED_TIMEOUTS,
                                              1, 0.001)

    output = capsys.readouterr().out
    assert checks.failed == 0, output
    assert "'no response within 1.208 s'" in output  # 1 + 0.001 x 208 characters


def test_a_timeout_other_than_the_long_text_one_fails(started, key_file, five_minutes, capsys):
    args, _primary = polish_args(started, key_file, "unused")
    checks = services.Checks()

    long_recordings_module.check_long_timeout(checks, "stored", five_minutes, args, long_recordings_module.STORED_TIMEOUTS,
                                              2, 0.001)  # expects 2.208 s; votype waits 1.208 s

    assert checks.failed == 1, capsys.readouterr().out


def test_the_endpoint_that_never_answers_holds_the_request_until_the_client_hangs_up():
    with services.BlackHoleEndpoint() as endpoint:
        request = urllib.request.Request(endpoint.endpoint + "/chat/completions", b"{}", method="POST")
        started_at = time.monotonic()
        with pytest.raises((TimeoutError, urllib.error.URLError)):
            urllib.request.urlopen(request, timeout=0.5)
        assert time.monotonic() - started_at >= 0.5
        assert wait_until(lambda: len(endpoint.closes) == 1)
    assert endpoint.requests == 1


def wait_until(predicate, timeout_s: float = 5) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def test_opencc_makes_traditional_text_simplified():
    assert to_simplified("謝謝觀看，這個軟體很好用。abc 123") == "谢谢观看，这个软体很好用。abc 123"
