"""Black-box tests for `votype settings ...` without defaults: show, set (every service that is on is
checked before saving), models, and `transcribe` reading the stored Settings.

New tests next to test_settings_cli.py; see tests/thin/awaiting_approval.py for which old test each replaces.
"""

import csv
import io
import subprocess
import sys
import wave
from dataclasses import replace
from pathlib import Path

import pytest

from tests.thin.conftest import all_on, asr_reply, openai_endpoint, store
from votype import cli, settings
from votype.config import ConfigRoot

REPO_ROOT = Path(__file__).resolve().parents[2]
SECRET = "test-secret-key"
MODELS = ("gpt-5.6-terra", "gpt-6-mini", "gpt-5.5")


def votype(config_root, *args):
    return cli.main(["--root", str(config_root), *args])


def show(config_root, capsys) -> dict:
    capsys.readouterr()
    assert votype(config_root, "settings", "show") == 0
    return dict(line.split(" = ", 1) for line in capsys.readouterr().out.splitlines())


def set_setting(config_root, key, value, *extra):
    return votype(config_root, "settings", "set", key, value, *extra)


def read_rows(csv_path: Path) -> list[list[str]]:
    with open(csv_path, newline="", encoding="utf-8") as f:
        return list(csv.reader(f))


def posts(service):
    return [r for r in service.requests if r.method == "POST"]


@pytest.fixture
def services(fake_service, config_root, api_key_file):
    """Fake primary, secondary and Polishing endpoint, all on and stored (without checks)."""

    def start(polished="最终。", model_ids=MODELS):
        primary = fake_service(asr_reply("主文本"))
        secondary = fake_service(asr_reply("secondary text"))
        polishing = fake_service(openai_endpoint(polished, list(model_ids)))
        store(config_root, all_on(primary.base_url, secondary.base_url, polishing.base_url, api_key_file,
                                  model_ids[0]))
        return primary, secondary, polishing

    return start


# --- show ------------------------------------------------------------------


def test_show_without_settings_points_to_setup(config_root, capsys):
    assert votype(config_root, "settings", "show") == 1

    assert "votype setup" in capsys.readouterr().err
    assert not config_root.exists()


def test_show_prints_every_stored_row(services, config_root, api_key_file, capsys):
    primary, secondary, polishing = services()

    assert show(config_root, capsys) == {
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
def test_set_url_checks_the_new_service_and_stores_it(services, fake_service, config_root, capsys, key):
    services()
    if key == "polishing-endpoint":
        new_service, check = fake_service(openai_endpoint("x", list(MODELS))), ("GET", "/v1/models")
    else:
        new_service, check = fake_service(asr_reply("")), ("POST", "/v1/audio/transcriptions")
    if key == "phoneme-service":
        assert set_setting(config_root, "phoneme-service-state", "on") != 0  # on without a URL: refused

    assert set_setting(config_root, key, new_service.base_url) == 0
    if key == "phoneme-service":
        assert set_setting(config_root, "phoneme-service-state", "on") == 0

    assert show(config_root, capsys)[key] == new_service.base_url
    assert [(r.method, r.path) for r in new_service.requests] == [check]


def test_asr_check_sends_one_second_of_16khz_silence(services, fake_service, config_root):
    services()
    new_primary = fake_service(asr_reply(""))

    set_setting(config_root, "primary-asr", new_primary.base_url)

    audio = new_primary.requests[0].multipart_fields()["file"]
    with wave.open(io.BytesIO(audio)) as wav:
        assert (wav.getnchannels(), wav.getsampwidth(), wav.getframerate(), wav.getnframes()) == (1, 2, 16000, 16000)
        assert set(wav.readframes(16000)) == {0}


def test_failed_check_saves_nothing_and_names_the_service(services, config_root, closed_port_url, capsys):
    services()
    before = show(config_root, capsys)

    assert set_setting(config_root, "secondary-asr", closed_port_url) == 1

    err = capsys.readouterr().err
    assert "nothing was saved" in err and "secondary ASR service failed its check" in err
    assert closed_port_url in err
    assert show(config_root, capsys) == before


def test_a_reply_without_text_fails_the_check(services, fake_service, config_root, capsys):
    services()
    not_asr = fake_service(lambda _r: (200, {"status": "ok"}))

    assert set_setting(config_root, "primary-asr", not_asr.base_url) == 1

    assert "primary ASR service failed its check" in capsys.readouterr().err


def test_every_service_that_is_on_is_checked_on_any_change(services, config_root, closed_port_url,
                                                           api_key_file, capsys):
    """Changing one setting still checks the others: a dead secondary blocks a model change."""
    primary, secondary, polishing = services()
    store(config_root, replace(settings.load(ConfigRoot(config_root)), secondary_asr=closed_port_url))

    assert set_setting(config_root, "polishing-model", "gpt-6-mini") == 1

    assert "secondary ASR service failed its check" in capsys.readouterr().err
    assert show(config_root, capsys)["polishing-model"] == "gpt-5.6-terra"
    assert len(posts(primary)) == 1  # checked too, and passed


def test_turning_a_failing_service_off_needs_no_check_of_it(services, config_root, closed_port_url, capsys):
    services()
    store(config_root, replace(settings.load(ConfigRoot(config_root)), secondary_asr=closed_port_url))

    assert set_setting(config_root, "secondary-asr-state", "off") == 0

    shown = show(config_root, capsys)
    assert shown["secondary-asr-state"] == "off" and shown["secondary-asr"] == closed_port_url


def test_polishing_check_lists_models_and_never_generates(services, config_root, capsys):
    _primary, _secondary, polishing = services()

    assert set_setting(config_root, "polishing-model", "gpt-6-mini") == 0

    assert show(config_root, capsys)["polishing-model"] == "gpt-6-mini"
    assert [(r.method, r.path) for r in polishing.requests] == [("GET", "/v1/models")]
    assert polishing.requests[0].headers["Authorization"] == f"Bearer {SECRET}"


def test_unknown_model_rejected_lists_the_offered_ones(services, config_root, capsys):
    services()

    assert set_setting(config_root, "polishing-model", "gpt-nope") == 1

    err = capsys.readouterr().err
    assert "Polishing endpoint failed its check" in err and "gpt-nope" in err
    assert all(model in err for model in MODELS)
    assert show(config_root, capsys)["polishing-model"] == "gpt-5.6-terra"


@pytest.mark.parametrize("name", ["", "   "])
def test_blank_model_rejected_even_if_listed(services, config_root, capsys, name):
    services(model_ids=(name, "gpt-6-mini"))
    store(config_root, replace(settings.load(ConfigRoot(config_root)), polishing_model="gpt-6-mini"))

    assert set_setting(config_root, "polishing-model", name) == 1

    assert "no Polishing model" in capsys.readouterr().err
    assert show(config_root, capsys)["polishing-model"] == "gpt-6-mini"


def test_set_model_fails_when_endpoint_unreachable(services, config_root, closed_port_url, capsys):
    services()
    store(config_root, replace(settings.load(ConfigRoot(config_root)), polishing_endpoint=closed_port_url))

    assert set_setting(config_root, "polishing-model", "gpt-6-mini") == 1

    assert "Polishing endpoint failed its check" in capsys.readouterr().err
    assert show(config_root, capsys)["polishing-model"] == "gpt-5.6-terra"


def test_unreadable_key_file_fails_the_polishing_check(services, config_root, tmp_path, capsys):
    services()

    assert set_setting(config_root, "api-key-file", str(tmp_path / "missing-key")) == 1

    err = capsys.readouterr().err
    assert "Polishing endpoint failed its check" in err and "missing-key" in err


def test_endpoint_error_is_reported_without_leaking_the_key(services, fake_service, config_root, capsys):
    services()
    echo = fake_service(lambda r: (401, {"error": f"bad key {r.headers['Authorization']}"}))

    assert set_setting(config_root, "polishing-endpoint", echo.base_url) == 1

    err = capsys.readouterr().err
    assert "401" in err and SECRET not in err


@pytest.mark.parametrize("bad_url", [
    "", "localhost:8040", "127.0.0.1:8040/v1", "ftp://127.0.0.1/v1", "http://", "http:///v1",
    "http://127.0.0.1:99999/v1", "http://127.0.0.1:port/v1", "http://host name/v1",
    "http://127.0.0.1:8040/v1 ", "http://127.0.0.1:8040/v1?x=1", "http://127.0.0.1:8040/v1#frag",
])
def test_malformed_url_is_rejected_and_nothing_changes(services, config_root, capsys, bad_url):
    services()
    before = show(config_root, capsys)

    assert set_setting(config_root, "secondary-asr", bad_url) != 0

    assert "url" in capsys.readouterr().err.lower()
    assert show(config_root, capsys) == before


def test_set_before_setup_points_to_setup(config_root, capsys):
    assert set_setting(config_root, "polish", "off") == 1

    assert "votype setup" in capsys.readouterr().err
    assert not config_root.exists()


def test_setting_the_primary_asr_on_an_empty_root_configures_it(fake_service, config_root, capsys):
    primary = fake_service(asr_reply(""))

    assert set_setting(config_root, "primary-asr", primary.base_url) == 0

    shown = show(config_root, capsys)
    assert shown["primary-asr"] == primary.base_url
    assert shown["polish"] == shown["secondary-asr-state"] == shown["phoneme-service-state"] == "off"


def test_stored_setting_survives_a_new_process(services, config_root, fake_service):
    services()
    new_primary = fake_service(asr_reply(""))
    set_setting(config_root, "primary-asr", new_primary.base_url)

    result = subprocess.run(
        [sys.executable, "-m", "votype", "--root", str(config_root), "settings", "show"],
        cwd=REPO_ROOT, capture_output=True, text=True, timeout=30,
    )

    assert result.returncode == 0, result.stderr
    assert f"primary-asr = {new_primary.base_url}\n" in result.stdout


# --- models --------------------------------------------------------------------


def test_models_reports_endpoint_error_without_leaking_key(fake_service, config_root, api_key_file, capsys):
    service = fake_service(lambda _r: (401, {"error": "unauthorized"}))
    store(config_root, all_on("http://a:1/v1", "http://b:1/v1", service.base_url, api_key_file))
    capsys.readouterr()

    assert votype(config_root, "settings", "models") != 0

    captured = capsys.readouterr()
    assert "401" in captured.err
    assert SECRET not in captured.out + captured.err


# --- transcribe uses the stored Settings ---------------------------------------


def transcribe(config_root, recording, *extra):
    return votype(config_root, "transcribe", str(recording), *extra)


def test_transcribe_without_settings_points_to_setup(config_root, recording, capsys):
    assert transcribe(config_root, recording) == 1

    assert "votype setup" in capsys.readouterr().err


def test_transcribe_uses_stored_urls_model_and_key_file(services, config_root, recording, capsys):
    primary, secondary, polishing = services(polished="终。")
    set_setting(config_root, "polishing-model", "gpt-6-mini")
    capsys.readouterr()

    assert transcribe(config_root, recording) == 0

    assert capsys.readouterr().out.strip() == "终。"
    assert len(posts(primary)) == 2 and len(posts(secondary)) == 2  # the check, then the Recording
    chat = [r for r in posts(polishing)]
    assert chat[0].json()["model"] == "gpt-6-mini"
    assert chat[0].headers["Authorization"] == f"Bearer {SECRET}"
    assert read_rows(config_root / "transcriptions.csv")[1][5] == "gpt-6-mini"


def test_setting_change_applies_to_next_transcription(services, fake_service, config_root, recording):
    primary, _secondary, polishing = services()
    transcribe(config_root, recording)
    new_primary = fake_service(asr_reply("新主文本"))

    assert set_setting(config_root, "primary-asr", new_primary.base_url) == 0
    assert set_setting(config_root, "polishing-model", "gpt-5.5") == 0
    new_primary.requests.clear()  # the checks; only the next Recording counts below
    transcribe(config_root, recording)

    assert len(posts(primary)) == 1 and len(posts(new_primary)) == 1
    assert [r.json()["model"] for r in posts(polishing)] == ["gpt-5.6-terra", "gpt-5.5"]
    assert [row[5] for row in read_rows(config_root / "transcriptions.csv")[1:]] == ["gpt-5.6-terra", "gpt-5.5"]


def test_api_key_file_flag_overrides_the_stored_key_file_for_one_command(services, config_root, tmp_path, capsys):
    """`--api-key-file` (kept from the old CLI) checks with another key file; the stored one is unchanged."""
    _primary, _secondary, polishing = services()
    other_key = tmp_path / "other-key"
    other_key.write_text("other-secret\n")

    assert set_setting(config_root, "polishing-model", "gpt-5.5", "--api-key-file", str(other_key)) == 0

    assert polishing.requests[-1].headers["Authorization"] == "Bearer other-secret"
    assert show(config_root, capsys)["api-key-file"] != str(other_key)


def test_secondary_off_sends_only_to_the_primary(services, config_root, recording, capsys):
    primary, secondary, polishing = services()
    set_setting(config_root, "secondary-asr-state", "off")
    secondary.requests.clear()

    assert transcribe(config_root, recording) == 0

    assert secondary.requests == []
    assert posts(polishing)[0].json()["messages"][1]["content"] == "Chinese ASR: 主文本"
