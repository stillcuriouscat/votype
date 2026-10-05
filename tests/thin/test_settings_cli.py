"""Black-box tests for `votype settings ...` and for `transcribe` reading the stored settings."""

import csv
from dataclasses import replace
from pathlib import Path

import pytest

from tests.thin.conftest import LONG_PRIMARY, asr_reply, openai_endpoint, store
from votype import cli, settings
from votype.config import ConfigRoot

REPO_ROOT = Path(__file__).resolve().parents[2]
SECRET = "test-secret-key"
DEFAULT_LINES = [
    "primary-asr = http://127.0.0.1:8040/v1 (default)",
    "secondary-asr = http://127.0.0.1:8050/v1 (default)",
    "polishing-endpoint = http://127.0.0.1:8317/v1 (default)",
    "polishing-model = gpt-5.6-terra (default)",
    "polish = on (default)",
    "single-asr = primary-asr (default)",
]


def votype(config_root, *args):
    return cli.main(["--root", str(config_root), *args])


def show(config_root, capsys) -> dict:
    capsys.readouterr()
    assert votype(config_root, "settings", "show") == 0
    lines = capsys.readouterr().out.splitlines()
    return {line.split(" = ")[0]: line.split(" = ")[1].removesuffix(" (default)") for line in lines}


def set_setting(config_root, key, value, *extra):
    return votype(config_root, "settings", "set", key, value, *extra)


def read_rows(csv_path: Path) -> list[list[str]]:
    with open(csv_path, newline="", encoding="utf-8") as f:
        return list(csv.reader(f))


# --- show / defaults -------------------------------------------------------


def test_show_does_not_create_files(config_root):
    votype(config_root, "settings", "show")

    assert not config_root.exists()


# --- set URLs --------------------------------------------------------------


def test_unknown_setting_name_is_rejected(config_root, capsys):
    with pytest.raises(SystemExit) as exc:
        set_setting(config_root, "tertiary-asr", "http://127.0.0.1:1/v1")

    assert exc.value.code != 0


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
        store(config_root, settings.Settings(
            primary_asr=primary.base_url, polishing_endpoint=service.base_url, polish_enabled=True,
            polishing_model="gpt-5.6-terra", api_key_file=str(api_key_file)))
        return service

    return start


def test_models_lists_endpoint_models_with_current_marked(endpoint, config_root, api_key_file, capsys):
    service = endpoint()
    capsys.readouterr()

    assert votype(config_root, "settings", "models", "--api-key-file", str(api_key_file)) == 0

    captured = capsys.readouterr()
    assert captured.out.splitlines() == ["* gpt-5.6-terra", "  gpt-6-mini", "  gpt-5.5"]
    request = service.requests[0]
    assert (request.method, request.path) == ("GET", "/v1/models")
    assert request.headers["Authorization"] == f"Bearer {SECRET}"
    assert SECRET not in captured.out + captured.err


def test_set_known_model(endpoint, config_root, api_key_file, capsys):
    endpoint()

    assert set_setting(config_root, "polishing-model", "gpt-6-mini", "--api-key-file", str(api_key_file)) == 0

    assert show(config_root, capsys)["polishing-model"] == "gpt-6-mini"


def test_set_unknown_model_rejected_lists_available(endpoint, config_root, api_key_file, capsys):
    endpoint()
    capsys.readouterr()

    exit_code = set_setting(config_root, "polishing-model", "gpt-nope", "--api-key-file", str(api_key_file))

    captured = capsys.readouterr()
    assert exit_code != 0
    assert "gpt-nope" in captured.err
    for model in ("gpt-5.6-terra", "gpt-6-mini", "gpt-5.5"):
        assert model in captured.err
    assert show(config_root, capsys)["polishing-model"] == "gpt-5.6-terra"


def test_empty_model_name_rejected(endpoint, config_root, api_key_file, capsys):
    endpoint(model_ids=["", "gpt-6-mini"])

    assert set_setting(config_root, "polishing-model", "", "--api-key-file", str(api_key_file)) != 0
    assert show(config_root, capsys)["polishing-model"] == "gpt-5.6-terra"


# --- transcribe uses the stored settings ------------------------------------


@pytest.fixture
def stored_services(fake_service, endpoint, config_root):
    """Fake primary, secondary and Polishing endpoint, all stored as settings."""

    def start(polished="最终。"):
        primary = fake_service(asr_reply(LONG_PRIMARY))
        secondary = fake_service(asr_reply("secondary text"))
        polishing = endpoint(polished=polished)
        stored = settings.load(ConfigRoot(config_root))
        store(config_root, replace(stored, primary_asr=primary.base_url, secondary_asr=secondary.base_url,
                                   secondary_asr_on=True))
        return primary, secondary, polishing

    return start


def transcribe(config_root, recording, api_key_file, *extra):
    return votype(config_root, "transcribe", str(recording), "--api-key-file", str(api_key_file), *extra)


def chat_requests(service):
    return [r for r in service.requests if r.method == "POST"]


def test_flags_override_stored_settings_for_one_run(stored_services, fake_service, config_root, recording,
                                                    api_key_file, capsys):
    primary, _secondary, polishing = stored_services()
    other_primary = fake_service(asr_reply("另一个主识别服务返回的足够长文本"))

    transcribe(config_root, recording, api_key_file,
               "--primary-asr", other_primary.base_url, "--polishing-model", "gpt-override")

    assert primary.requests == [] and len(other_primary.requests) == 1
    assert chat_requests(polishing)[0].json()["model"] == "gpt-override"
    assert read_rows(config_root / "transcriptions.csv")[1][5] == "gpt-override"
    stored = show(config_root, capsys)
    assert stored["primary-asr"] == primary.base_url
    assert stored["polishing-model"] == "gpt-5.6-terra"


def test_transcribe_rejects_malformed_override_url(stored_services, config_root, recording, api_key_file, capsys):
    primary, _secondary, polishing = stored_services()

    exit_code = transcribe(config_root, recording, api_key_file, "--primary-asr", "localhost:1")

    assert exit_code != 0
    assert primary.requests == [] and chat_requests(polishing) == []


@pytest.mark.parametrize("command", [["settings", "show"], ["settings", "set", "primary-asr", "http://h:1/v1"],
                                     ["status"]])
def test_damaged_settings_database_names_the_file_and_votype_setup(config_root, capsys, command):
    """Decision 6a: refuse to work on a damaged settings.db; say which file and how to repair it."""
    config_root.mkdir()
    damaged = config_root / "settings.db"
    damaged.write_bytes(b"not an SQLite database" * 200)

    exit_code = votype(config_root, *command)

    captured = capsys.readouterr()
    assert exit_code == 1
    assert str(damaged) in captured.err and "votype setup" in captured.err
    assert damaged.read_bytes() == b"not an SQLite database" * 200  # never overwritten
