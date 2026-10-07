"""The Polishing endpoint's model list, as `votype settings models` reads it (the store itself:
test_settings_db.py). Black-box: votype runs as a process (tests/votype_cmd.py)."""

import pytest

from tests import settings_db, votype_cmd
from tests.fake_http import asr_reply, models_reply


@pytest.fixture
def key_file(tmp_path):
    path = tmp_path / "key"
    path.write_text("k")
    return path


def store(root, primary, endpoint, key_file):
    settings_db.write_rows(root, primary_asr=primary.base_url, polishing_endpoint=endpoint.base_url, polish="on",
                           polishing_model="m0", api_key_file=str(key_file))


def test_list_polishing_models(fake_service, tmp_path, key_file):
    primary = fake_service(asr_reply(""))
    service = fake_service(models_reply(["m1", "m2"]))
    root = tmp_path / "root"
    store(root, primary, service, key_file)

    result = votype_cmd.run("--root", root, "settings", "models", "--api-key-file", key_file)

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["  m1", "  m2"]  # m0, the stored model, is not offered: no "*"
    assert service.requests[0].headers["Authorization"] == "Bearer k"


@pytest.mark.parametrize("payload", [{"data": "x"}, {"nothing": []}, [], {"data": [{"no_id": 1}]}])
def test_list_polishing_models_rejects_malformed_reply(fake_service, tmp_path, key_file, payload):
    primary = fake_service(asr_reply(""))
    service = fake_service(lambda _r: (200, payload))
    root = tmp_path / "root"
    store(root, primary, service, key_file)

    result = votype_cmd.run("--root", root, "settings", "models", "--api-key-file", key_file)

    assert result.returncode == 1
    assert result.stdout == ""
    assert "votype: Polishing endpoint: " in result.stderr
    assert "unexpected /models response" in result.stderr
