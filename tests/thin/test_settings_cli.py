"""Black-box tests for `votype settings ...` and for `transcribe` reading the stored settings."""

import csv
import subprocess
import sys
from pathlib import Path

import pytest

from tests.thin.conftest import LONG_PRIMARY, asr_reply, models_reply, openai_endpoint
from votype import cli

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


def test_show_prints_ticket_01_defaults(config_root, capsys):
    assert votype(config_root, "settings", "show") == 0

    assert capsys.readouterr().out.splitlines() == DEFAULT_LINES


def test_show_does_not_create_files(config_root):
    votype(config_root, "settings", "show")

    assert not config_root.exists()


# --- set URLs --------------------------------------------------------------


@pytest.mark.parametrize("key", ["primary-asr", "secondary-asr", "polishing-endpoint"])
def test_set_url_is_stored_and_shown(config_root, capsys, key):
    assert set_setting(config_root, key, "http://10.0.0.5:9000/v1") == 0

    settings = show(config_root, capsys)
    assert settings[key] == "http://10.0.0.5:9000/v1"
    others = {k: v for k, v in settings.items() if k != key}
    assert all(f"{k} = {v} (default)" in DEFAULT_LINES for k, v in others.items())


def test_stored_setting_survives_a_new_process(config_root):
    set_setting(config_root, "primary-asr", "https://asr.example.com/v1")

    result = subprocess.run(
        [sys.executable, "-m", "votype", "--root", str(config_root), "settings", "show"],
        cwd=REPO_ROOT, capture_output=True, text=True, timeout=30,
    )

    assert result.returncode == 0, result.stderr
    assert "primary-asr = https://asr.example.com/v1\n" in result.stdout


@pytest.mark.parametrize("bad_url", [
    "",
    "localhost:8040",
    "127.0.0.1:8040/v1",
    "ftp://127.0.0.1/v1",
    "http://",
    "http:///v1",
    "http://127.0.0.1:99999/v1",
    "http://127.0.0.1:port/v1",
    "http://host name/v1",
    "http://127.0.0.1:8040/v1 ",
    "http://127.0.0.1:8040/v1?x=1",
    "http://127.0.0.1:8040/v1#frag",
])
def test_malformed_url_is_rejected_and_setting_unchanged(config_root, capsys, bad_url):
    set_setting(config_root, "secondary-asr", "http://10.0.0.5:9000/v1")
    capsys.readouterr()

    exit_code = set_setting(config_root, "secondary-asr", bad_url)

    assert exit_code != 0
    assert "url" in capsys.readouterr().err.lower()
    assert show(config_root, capsys)["secondary-asr"] == "http://10.0.0.5:9000/v1"


def test_unknown_setting_name_is_rejected(config_root, capsys):
    with pytest.raises(SystemExit) as exc:
        set_setting(config_root, "tertiary-asr", "http://127.0.0.1:1/v1")

    assert exc.value.code != 0


# --- Polishing models ------------------------------------------------------


@pytest.fixture
def endpoint(fake_service, config_root):
    """A fake Polishing endpoint stored as the polishing-endpoint setting."""

    def start(model_ids=("gpt-5.6-terra", "gpt-6-mini", "gpt-5.5"), polished="最终。"):
        service = fake_service(openai_endpoint(polished, list(model_ids)))
        assert set_setting(config_root, "polishing-endpoint", service.base_url) == 0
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


def test_models_reports_endpoint_error_without_leaking_key(fake_service, config_root, api_key_file, capsys):
    service = fake_service(lambda _r: (401, {"error": "unauthorized"}))
    set_setting(config_root, "polishing-endpoint", service.base_url)
    capsys.readouterr()

    exit_code = votype(config_root, "settings", "models", "--api-key-file", str(api_key_file))

    captured = capsys.readouterr()
    assert exit_code != 0
    assert "401" in captured.err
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


def test_set_model_fails_when_endpoint_unreachable(fake_service, config_root, api_key_file, capsys):
    service = fake_service(models_reply(["x"]))
    dead_url = service.base_url
    service.server.shutdown()
    service.server.server_close()
    set_setting(config_root, "polishing-endpoint", dead_url)
    capsys.readouterr()

    exit_code = set_setting(config_root, "polishing-model", "x", "--api-key-file", str(api_key_file))

    assert exit_code != 0
    assert "Polishing endpoint" in capsys.readouterr().err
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
        assert set_setting(config_root, "primary-asr", primary.base_url) == 0
        assert set_setting(config_root, "secondary-asr", secondary.base_url) == 0
        return primary, secondary, polishing

    return start


def transcribe(config_root, recording, api_key_file, *extra):
    return votype(config_root, "transcribe", str(recording), "--api-key-file", str(api_key_file), *extra)


def chat_requests(service):
    return [r for r in service.requests if r.method == "POST"]


def test_transcribe_uses_stored_urls_and_model(stored_services, config_root, recording, api_key_file, capsys):
    primary, secondary, polishing = stored_services(polished="终。")
    set_setting(config_root, "polishing-model", "gpt-6-mini", "--api-key-file", str(api_key_file))
    capsys.readouterr()

    assert transcribe(config_root, recording, api_key_file) == 0

    assert capsys.readouterr().out.strip() == "终。"
    assert len(primary.requests) == 1 and len(secondary.requests) == 1
    assert chat_requests(polishing)[0].json()["model"] == "gpt-6-mini"
    assert read_rows(config_root / "transcriptions.csv")[1][5] == "gpt-6-mini"


def test_setting_change_applies_to_next_transcription(stored_services, fake_service, config_root, recording,
                                                      api_key_file):
    primary, _secondary, polishing = stored_services()
    transcribe(config_root, recording, api_key_file)
    new_primary = fake_service(asr_reply("新的主识别服务返回的足够长的文本"))

    set_setting(config_root, "primary-asr", new_primary.base_url)
    set_setting(config_root, "polishing-model", "gpt-5.5", "--api-key-file", str(api_key_file))
    transcribe(config_root, recording, api_key_file)

    assert len(primary.requests) == 1 and len(new_primary.requests) == 1
    assert [r.json()["model"] for r in chat_requests(polishing)] == ["gpt-5.6-terra", "gpt-5.5"]
    assert [row[5] for row in read_rows(config_root / "transcriptions.csv")[1:]] == ["gpt-5.6-terra", "gpt-5.5"]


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
