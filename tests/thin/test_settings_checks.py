"""Black-box tests for `votype settings ...` without defaults: show, set (every service that is on is
checked before saving), models, and `transcribe` reading the stored Settings.

votype runs as a process (tests/votype_cmd.py: every run is checked for a crash); settings.db is written
and read with plain sqlite3 (tests/settings_db.py).
"""

import csv
import io
import wave
from pathlib import Path

import pytest

from tests import settings_db, votype_cmd
from tests.thin.conftest import LONG_PRIMARY, asr_reply, openai_endpoint

SECRET = "test-secret-key"
MODELS = ("gpt-5.6-terra", "gpt-6-mini", "gpt-5.5")


def votype(config_root, *args):
    return votype_cmd.run("--root", config_root, *args)


def show(config_root) -> dict:
    result = votype(config_root, "settings", "show")
    assert result.returncode == 0, result.stderr
    return dict(line.split(" = ", 1) for line in result.stdout.splitlines())


def set_setting(config_root, key, value, *extra):
    return votype(config_root, "settings", "set", key, value, *extra)


def read_csv(csv_path: Path) -> list[list[str]]:
    with open(csv_path, newline="", encoding="utf-8") as f:
        return list(csv.reader(f))


def posts(service):
    return [r for r in service.requests if r.method == "POST"]


@pytest.fixture
def services(fake_service, config_root, api_key_file):
    """Fake primary, secondary and Polishing endpoint, all on and stored (without checks)."""

    def start(polished="最终。", model_ids=MODELS, model=None):
        primary = fake_service(asr_reply(LONG_PRIMARY))
        secondary = fake_service(asr_reply("secondary text"))
        polishing = fake_service(openai_endpoint(polished, list(model_ids)))
        settings_db.write_rows(config_root, settings_db.all_on_rows(
            primary.base_url, secondary.base_url, polishing.base_url, api_key_file,
            model_ids[0] if model is None else model))
        return primary, secondary, polishing

    return start


# --- show ------------------------------------------------------------------


def test_show_without_settings_points_to_setup(config_root):
    result = votype(config_root, "settings", "show")

    assert result.returncode == 1
    assert "votype setup" in result.stderr
    assert not config_root.exists()


def test_show_prints_every_stored_row(services, config_root, api_key_file):
    primary, secondary, polishing = services()

    assert show(config_root) == {
        "primary-asr": primary.base_url,
        "secondary-asr": secondary.base_url,
        "secondary-asr-state": "on",
        "polishing-endpoint": polishing.base_url,
        "polish": "on",
        "polishing-model": "gpt-5.6-terra",
        "api-key-file": str(api_key_file),
        "phoneme-service": "(not set)",
        "phoneme-service-state": "off",
        "single-asr": "primary-asr",
    }


# --- set: checked before saving ----------------------------------------------


@pytest.mark.parametrize("key", ["primary-asr", "secondary-asr", "polishing-endpoint", "phoneme-service"])
def test_set_url_checks_the_new_service_and_stores_it(services, fake_service, config_root, key):
    services()
    if key == "polishing-endpoint":
        new_service, check = fake_service(openai_endpoint("x", list(MODELS))), ("GET", "/v1/models")
    else:
        new_service, check = fake_service(asr_reply("")), ("POST", "/v1/audio/transcriptions")
    if key == "phoneme-service":
        assert set_setting(config_root, "phoneme-service-state", "on").returncode != 0  # on without a URL: refused

    assert set_setting(config_root, key, new_service.base_url).returncode == 0
    if key == "phoneme-service":
        assert set_setting(config_root, "phoneme-service-state", "on").returncode == 0

    assert show(config_root)[key] == new_service.base_url
    assert [(r.method, r.path) for r in new_service.requests] == [check]


def test_asr_check_sends_one_second_of_16khz_silence(services, fake_service, config_root):
    services()
    new_primary = fake_service(asr_reply(""))

    set_setting(config_root, "primary-asr", new_primary.base_url)

    audio = new_primary.requests[0].multipart_fields()["file"]
    with wave.open(io.BytesIO(audio)) as wav:
        assert (wav.getnchannels(), wav.getsampwidth(), wav.getframerate(), wav.getnframes()) == (1, 2, 16000, 16000)
        assert set(wav.readframes(16000)) == {0}


def test_failed_check_saves_nothing_and_names_the_service(services, config_root, closed_port_url):
    services()
    before = show(config_root)

    result = set_setting(config_root, "secondary-asr", closed_port_url)

    assert result.returncode == 1
    assert "nothing was saved" in result.stderr and "secondary ASR service failed its check" in result.stderr
    assert closed_port_url in result.stderr
    assert show(config_root) == before


def test_a_reply_without_text_fails_the_check(services, fake_service, config_root):
    services()
    not_asr = fake_service(lambda _r: (200, {"status": "ok"}))

    result = set_setting(config_root, "primary-asr", not_asr.base_url)

    assert result.returncode == 1
    assert "primary ASR service failed its check" in result.stderr


def test_every_service_that_is_on_is_checked_on_any_change(services, config_root, closed_port_url):
    """Changing one setting still checks the others: a dead secondary blocks a model change."""
    primary, _secondary, _polishing = services()
    settings_db.update_rows(config_root, {"secondary-asr": closed_port_url})

    result = set_setting(config_root, "polishing-model", "gpt-6-mini")

    assert result.returncode == 1
    assert "secondary ASR service failed its check" in result.stderr
    assert show(config_root)["polishing-model"] == "gpt-5.6-terra"
    assert len(posts(primary)) == 1  # checked too, and passed


def test_turning_a_failing_service_off_needs_no_check_of_it(services, config_root, closed_port_url):
    services()
    settings_db.update_rows(config_root, {"secondary-asr": closed_port_url})

    assert set_setting(config_root, "secondary-asr-state", "off").returncode == 0

    shown = show(config_root)
    assert shown["secondary-asr-state"] == "off" and shown["secondary-asr"] == closed_port_url


def test_polishing_check_lists_models_and_never_generates(services, config_root):
    _primary, _secondary, polishing = services()

    assert set_setting(config_root, "polishing-model", "gpt-6-mini").returncode == 0

    assert show(config_root)["polishing-model"] == "gpt-6-mini"
    assert [(r.method, r.path) for r in polishing.requests] == [("GET", "/v1/models")]
    assert polishing.requests[0].headers["Authorization"] == f"Bearer {SECRET}"


def test_unknown_model_rejected_lists_the_offered_ones(services, config_root):
    services()

    result = set_setting(config_root, "polishing-model", "gpt-nope")

    assert result.returncode == 1
    assert "Polishing endpoint failed its check" in result.stderr and "gpt-nope" in result.stderr
    assert all(model in result.stderr for model in MODELS)
    assert show(config_root)["polishing-model"] == "gpt-5.6-terra"


@pytest.mark.parametrize("name", ["", "   "])
def test_blank_model_rejected_even_if_listed(services, config_root, name):
    services(model_ids=(name, "gpt-6-mini"), model="gpt-6-mini")

    result = set_setting(config_root, "polishing-model", name)

    assert result.returncode == 1
    assert "no Polishing model" in result.stderr
    assert show(config_root)["polishing-model"] == "gpt-6-mini"


def test_set_model_fails_when_endpoint_unreachable(services, config_root, closed_port_url):
    services()
    settings_db.update_rows(config_root, {"polishing-endpoint": closed_port_url})

    result = set_setting(config_root, "polishing-model", "gpt-6-mini")

    assert result.returncode == 1
    assert "Polishing endpoint failed its check" in result.stderr
    assert show(config_root)["polishing-model"] == "gpt-5.6-terra"


def test_unreadable_key_file_fails_the_polishing_check(services, config_root, tmp_path):
    services()

    result = set_setting(config_root, "api-key-file", tmp_path / "missing-key")

    assert result.returncode == 1
    assert "Polishing endpoint failed its check" in result.stderr and "missing-key" in result.stderr


def test_endpoint_error_is_reported_without_leaking_the_key(services, fake_service, config_root):
    services()
    echo = fake_service(lambda r: (401, {"error": f"bad key {r.headers['Authorization']}"}))

    result = set_setting(config_root, "polishing-endpoint", echo.base_url)

    assert result.returncode == 1
    assert "401" in result.stderr and SECRET not in result.stderr


@pytest.mark.parametrize("bad_url", [
    "", "localhost:8040", "127.0.0.1:8040/v1", "ftp://127.0.0.1/v1", "http://", "http:///v1",
    "http://127.0.0.1:99999/v1", "http://127.0.0.1:port/v1", "http://host name/v1",
    "http://127.0.0.1:8040/v1 ", "http://127.0.0.1:8040/v1?x=1", "http://127.0.0.1:8040/v1#frag",
])
def test_malformed_url_is_rejected_and_nothing_changes(services, config_root, bad_url):
    _primary, secondary, _polishing = services()
    before = show(config_root)
    requests_before = len(secondary.requests)

    result = set_setting(config_root, "secondary-asr", bad_url)  # one argv element, spaces and all

    assert result.returncode == 1
    assert "url" in result.stderr.lower() and "votype:" in result.stderr
    assert len(secondary.requests) == requests_before
    assert show(config_root) == before


def test_set_before_setup_points_to_setup(config_root):
    result = set_setting(config_root, "polish", "off")

    assert result.returncode == 1
    assert "votype setup" in result.stderr
    assert not config_root.exists()


def test_setting_the_primary_asr_on_an_empty_root_configures_it(fake_service, config_root):
    primary = fake_service(asr_reply(""))

    assert set_setting(config_root, "primary-asr", primary.base_url).returncode == 0

    shown = show(config_root)
    assert shown["primary-asr"] == primary.base_url
    assert shown["polish"] == shown["secondary-asr-state"] == shown["phoneme-service-state"] == "off"


def test_stored_setting_survives_a_new_process(services, config_root, fake_service):
    services()
    new_primary = fake_service(asr_reply(""))
    set_setting(config_root, "primary-asr", new_primary.base_url)

    result = votype(config_root, "settings", "show")  # another votype process

    assert result.returncode == 0, result.stderr
    assert f"primary-asr = {new_primary.base_url}\n" in result.stdout


# --- models --------------------------------------------------------------------


def test_models_reports_endpoint_error_without_leaking_key(fake_service, config_root, api_key_file):
    service = fake_service(lambda _r: (401, {"error": "unauthorized"}))
    settings_db.write_rows(config_root, settings_db.all_on_rows("http://a:1/v1", "http://b:1/v1", service.base_url,
                                                                api_key_file))

    result = votype(config_root, "settings", "models")

    assert result.returncode != 0
    assert "401" in result.stderr
    assert SECRET not in result.stdout + result.stderr


# --- transcribe uses the stored Settings ---------------------------------------


def transcribe(config_root, recording, *extra):
    return votype(config_root, "transcribe", recording, *extra)


def test_transcribe_without_settings_points_to_setup(config_root, recording):
    result = transcribe(config_root, recording)

    assert result.returncode == 1
    assert "votype setup" in result.stderr


def test_transcribe_uses_stored_urls_model_and_key_file(services, config_root, recording):
    primary, secondary, polishing = services(polished="终。")
    set_setting(config_root, "polishing-model", "gpt-6-mini")

    result = transcribe(config_root, recording)

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "终。"
    assert len(posts(primary)) == 2 and len(posts(secondary)) == 2  # the check, then the Recording
    chat = posts(polishing)
    assert chat[0].json()["model"] == "gpt-6-mini"
    assert chat[0].headers["Authorization"] == f"Bearer {SECRET}"
    assert read_csv(config_root / "transcriptions.csv")[1][5] == "gpt-6-mini"


def test_setting_change_applies_to_next_transcription(services, fake_service, config_root, recording):
    primary, _secondary, polishing = services()
    transcribe(config_root, recording)
    new_primary = fake_service(asr_reply("新的主识别服务返回的足够长的文本"))

    assert set_setting(config_root, "primary-asr", new_primary.base_url).returncode == 0
    assert set_setting(config_root, "polishing-model", "gpt-5.5").returncode == 0
    new_primary.requests.clear()  # the checks; only the next Recording counts below
    transcribe(config_root, recording)

    assert len(posts(primary)) == 1 and len(posts(new_primary)) == 1
    assert [r.json()["model"] for r in posts(polishing)] == ["gpt-5.6-terra", "gpt-5.5"]
    assert [row[5] for row in read_csv(config_root / "transcriptions.csv")[1:]] == ["gpt-5.6-terra", "gpt-5.5"]


def test_api_key_file_flag_overrides_the_stored_key_file_for_one_command(services, config_root, tmp_path):
    """`--api-key-file` (kept from the old CLI) checks with another key file; the stored one is unchanged."""
    _primary, _secondary, polishing = services()
    other_key = tmp_path / "other-key"
    other_key.write_text("other-secret\n")

    assert set_setting(config_root, "polishing-model", "gpt-5.5", "--api-key-file", other_key).returncode == 0

    assert polishing.requests[-1].headers["Authorization"] == "Bearer other-secret"
    assert show(config_root)["api-key-file"] != str(other_key)


def test_secondary_off_sends_only_to_the_primary(services, config_root, recording):
    _primary, secondary, polishing = services()
    set_setting(config_root, "secondary-asr-state", "off")
    secondary.requests.clear()

    assert transcribe(config_root, recording).returncode == 0

    assert secondary.requests == []
    assert posts(polishing)[0].json()["messages"][1]["content"] == f"Chinese ASR: {LONG_PRIMARY}"
