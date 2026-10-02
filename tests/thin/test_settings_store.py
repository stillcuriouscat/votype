"""The settings module interface shared by the CLI and the settings dialog."""

import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from tests.thin.conftest import models_reply
from votype import config, settings
from votype.config import ConfigRoot
from votype.http_client import ServiceError

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def root(config_root) -> ConfigRoot:
    return ConfigRoot(config_root)


def test_defaults_match_ticket_01(root):
    assert settings.load(root) == settings.Settings(
        primary_asr=config.DEFAULT_PRIMARY_ASR_URL,
        secondary_asr=config.DEFAULT_SECONDARY_ASR_URL,
        polishing_endpoint=config.DEFAULT_POLISHING_ENDPOINT,
        polishing_model=config.DEFAULT_POLISHING_MODEL,
    )


def test_set_url_returns_and_persists_new_settings(root):
    updated = settings.set_url(root, settings.SECONDARY_ASR, "http://10.1.1.1:8050/v1")

    assert updated.secondary_asr == "http://10.1.1.1:8050/v1"
    assert settings.load(root) == updated


def test_set_url_rejects_non_url_keys(root):
    with pytest.raises(settings.InvalidSettingError):
        settings.set_url(root, settings.POLISHING_MODEL, "http://127.0.0.1:1/v1")


def test_set_polishing_model_checks_available_list(root):
    with pytest.raises(settings.UnknownModelError) as exc:
        settings.set_polishing_model(root, "nope", ["a", "b"])

    assert exc.value.model == "nope"
    assert exc.value.available == ("a", "b")
    assert settings.load(root).polishing_model == config.DEFAULT_POLISHING_MODEL
    assert settings.set_polishing_model(root, "b", ["a", "b"]).polishing_model == "b"


@pytest.mark.parametrize("name", ["", "   "])
def test_blank_model_rejected_even_if_listed(root, name):
    with pytest.raises(settings.InvalidSettingError):
        settings.set_polishing_model(root, name, [name])


def test_list_polishing_models(fake_service):
    service = fake_service(models_reply(["m1", "m2"]))

    assert settings.list_polishing_models(service.base_url, "k") == ["m1", "m2"]
    assert service.requests[0].headers["Authorization"] == "Bearer k"


@pytest.mark.parametrize("payload", [{"data": "x"}, {"nothing": []}, [], {"data": [{"no_id": 1}]}])
def test_list_polishing_models_rejects_malformed_reply(fake_service, payload):
    service = fake_service(lambda _r: (200, payload))

    with pytest.raises(ServiceError):
        settings.list_polishing_models(service.base_url, "k")


def test_load_reads_fresh_after_another_process_writes(root):
    """A long-lived process (the daemon) sees a CLI change on its next load, with no restart."""
    assert settings.load(root).primary_asr == config.DEFAULT_PRIMARY_ASR_URL

    subprocess.run(
        [sys.executable, "-m", "votype", "--root", str(root.path),
         "settings", "set", "primary-asr", "http://10.9.9.9:1/v1"],
        cwd=REPO_ROOT, check=True, capture_output=True, timeout=30,
    )

    assert settings.load(root).primary_asr == "http://10.9.9.9:1/v1"


def test_concurrent_writers_and_readers_do_not_fail(root):
    """Several processes writing and reading at once: no 'database is locked' errors, last write wins."""
    script = (
        "import sys\n"
        "from votype import settings\n"
        "from votype.config import ConfigRoot\n"
        "root = ConfigRoot(__import__('pathlib').Path(sys.argv[1]))\n"
        "for i in range(40):\n"
        "    settings.set_url(root, settings.PRIMARY_ASR, f'http://127.0.0.1:{1000 + i}/v1')\n"
        "    settings.load(root)\n"
    )
    procs = [
        subprocess.Popen([sys.executable, "-c", script, str(root.path)], cwd=REPO_ROOT,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        for _ in range(6)
    ]
    results = [(p.wait(timeout=120), p.stderr.read().decode()) for p in procs]

    assert all(code == 0 for code, _ in results), results
    assert settings.load(root).primary_asr == "http://127.0.0.1:1039/v1"


def test_newer_schema_with_extra_keys_and_columns_still_loads(root):
    """Downgrade safety: a database written by a newer version (extra rows, extra columns) still works."""
    settings.set_url(root, settings.PRIMARY_ASR, "http://10.0.0.1:1/v1")
    with sqlite3.connect(root.settings_db) as db:
        db.execute("ALTER TABLE settings ADD COLUMN future_column TEXT")
        db.execute("INSERT INTO settings (key, value, updated_at, future_column) "
                   "VALUES ('future-setting', 'x', 'now', 'y')")
        db.execute("CREATE TABLE future_table (id INTEGER)")

    settings.set_url(root, settings.SECONDARY_ASR, "http://10.0.0.2:1/v1")

    loaded = settings.load(root)
    assert (loaded.primary_asr, loaded.secondary_asr) == ("http://10.0.0.1:1/v1", "http://10.0.0.2:1/v1")
    with sqlite3.connect(root.settings_db) as db:
        assert db.execute("SELECT value FROM settings WHERE key = 'future-setting'").fetchone() == ("x",)
