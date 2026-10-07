"""Black-box tests for `votype settings ...` and for `transcribe` reading the stored settings.

votype runs as a process (tests/votype_cmd.py: every run is checked for a crash); settings.db is written
and read with plain sqlite3 (tests/settings_db.py).
"""

import csv
from pathlib import Path

import pytest

from tests import settings_db, votype_cmd
from tests.thin.conftest import LONG_PRIMARY, asr_reply, openai_endpoint

SECRET = "test-secret-key"


def votype(config_root, *args):
    return votype_cmd.run("--root", config_root, *args)


def show(config_root) -> dict:
    result = votype(config_root, "settings", "show")
    assert result.returncode == 0, result.stderr
    return {line.split(" = ")[0]: line.split(" = ")[1].removesuffix(" (default)") for line in result.stdout.splitlines()}


def set_setting(config_root, key, value, *extra):
    return votype(config_root, "settings", "set", key, value, *extra)


def read_csv(csv_path: Path) -> list[list[str]]:
    with open(csv_path, newline="", encoding="utf-8") as f:
        return list(csv.reader(f))


# --- show / defaults -------------------------------------------------------


def test_show_does_not_create_files(config_root):
    result = votype(config_root, "settings", "show")

    assert result.returncode == 1
    assert "votype setup" in result.stderr
    assert not config_root.exists()


# --- set URLs --------------------------------------------------------------


def test_unknown_setting_name_is_rejected(config_root):
    result = set_setting(config_root, "tertiary-asr", "http://127.0.0.1:1/v1")

    assert result.returncode == 2  # a usage error; the crash check rules out a traceback or panic
    assert "tertiary-asr" in result.stderr
    assert not config_root.exists()


# --- Polishing models ------------------------------------------------------


@pytest.fixture
def endpoint(fake_service, config_root, api_key_file):
    """A fake Polishing endpoint stored as the polishing-endpoint setting, with gpt-5.6-terra chosen.

    Settings are stored explicitly (there are no defaults); the primary ASR service is a fake
    that passes its check, the secondary ASR service is off.
    """

    def start(model_ids=("gpt-5.6-terra", "gpt-6-mini", "gpt-5.5"), polished="最终。"):
        service = fake_service(openai_endpoint(polished, list(model_ids)))
        primary = fake_service(asr_reply(""))
        settings_db.write_rows(config_root, primary_asr=primary.base_url, polishing_endpoint=service.base_url,
                               polish="on", polishing_model="gpt-5.6-terra", api_key_file=str(api_key_file))
        return service

    return start


def test_models_lists_endpoint_models_with_current_marked(endpoint, config_root, api_key_file):
    service = endpoint()

    result = votype(config_root, "settings", "models", "--api-key-file", api_key_file)

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["* gpt-5.6-terra", "  gpt-6-mini", "  gpt-5.5"]
    request = service.requests[0]
    assert (request.method, request.path) == ("GET", "/v1/models")
    assert request.headers["Authorization"] == f"Bearer {SECRET}"
    assert SECRET not in result.stdout + result.stderr


def test_set_known_model(endpoint, config_root, api_key_file):
    endpoint()

    assert set_setting(config_root, "polishing-model", "gpt-6-mini", "--api-key-file", api_key_file).returncode == 0

    assert show(config_root)["polishing-model"] == "gpt-6-mini"


def test_set_unknown_model_rejected_lists_available(endpoint, config_root, api_key_file):
    endpoint()

    result = set_setting(config_root, "polishing-model", "gpt-nope", "--api-key-file", api_key_file)

    assert result.returncode != 0
    assert "gpt-nope" in result.stderr
    for model in ("gpt-5.6-terra", "gpt-6-mini", "gpt-5.5"):
        assert model in result.stderr
    assert show(config_root)["polishing-model"] == "gpt-5.6-terra"


def test_empty_model_name_rejected(endpoint, config_root, api_key_file):
    endpoint(model_ids=["", "gpt-6-mini"])

    result = set_setting(config_root, "polishing-model", "", "--api-key-file", api_key_file)

    assert result.returncode == 1
    assert "no Polishing model" in result.stderr
    assert show(config_root)["polishing-model"] == "gpt-5.6-terra"


# --- transcribe uses the stored settings ------------------------------------


@pytest.fixture
def stored_services(fake_service, endpoint, config_root):
    """Fake primary, secondary and Polishing endpoint, all stored as settings."""

    def start(polished="最终。"):
        primary = fake_service(asr_reply(LONG_PRIMARY))
        secondary = fake_service(asr_reply("secondary text"))
        polishing = endpoint(polished=polished)
        settings_db.update_rows(config_root, {"primary-asr": primary.base_url, "secondary-asr": secondary.base_url,
                                              "secondary-asr-state": "on"})
        return primary, secondary, polishing

    return start


def transcribe(config_root, recording, api_key_file, *extra):
    return votype(config_root, "transcribe", recording, "--api-key-file", api_key_file, *extra)


def chat_requests(service):
    return [r for r in service.requests if r.method == "POST"]


def test_flags_override_stored_settings_for_one_run(stored_services, fake_service, config_root, recording,
                                                    api_key_file):
    primary, _secondary, polishing = stored_services()
    other_primary = fake_service(asr_reply("另一个主识别服务返回的足够长文本"))

    transcribe(config_root, recording, api_key_file,
               "--primary-asr", other_primary.base_url, "--polishing-model", "gpt-override")

    assert primary.requests == [] and len(other_primary.requests) == 1
    assert chat_requests(polishing)[0].json()["model"] == "gpt-override"
    assert read_csv(config_root / "transcriptions.csv")[1][5] == "gpt-override"
    stored = show(config_root)
    assert stored["primary-asr"] == primary.base_url
    assert stored["polishing-model"] == "gpt-5.6-terra"


def test_transcribe_rejects_malformed_override_url(stored_services, config_root, recording, api_key_file):
    primary, _secondary, polishing = stored_services()

    result = transcribe(config_root, recording, api_key_file, "--primary-asr", "localhost:1")

    assert result.returncode == 1
    assert "votype:" in result.stderr and "invalid URL" in result.stderr
    assert primary.requests == [] and chat_requests(polishing) == []


@pytest.mark.parametrize("command", [["settings", "show"], ["settings", "set", "primary-asr", "http://h:1/v1"],
                                     ["status"]])
def test_damaged_settings_database_names_the_file_and_votype_setup(config_root, command):
    """Decision 6a: refuse to work on a damaged settings.db; say which file and how to repair it."""
    config_root.mkdir()
    damaged = config_root / "settings.db"
    damaged.write_bytes(b"not an SQLite database" * 200)

    result = votype(config_root, *command)

    assert result.returncode == 1
    assert str(damaged) in result.stderr and "votype setup" in result.stderr
    assert damaged.read_bytes() == b"not an SQLite database" * 200  # never overwritten
