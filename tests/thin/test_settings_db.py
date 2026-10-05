"""The settings store without defaults: everything read from settings.db, saved all at once.

"""

import ast
import sqlite3
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from votype import settings
from votype.config import ConfigRoot

REPO_ROOT = Path(__file__).resolve().parents[2]
FULL = settings.Settings(
    primary_asr="http://10.0.0.1:8040/v1",
    secondary_asr="http://10.0.0.2:8050/v1", secondary_asr_on=True,
    polishing_endpoint="http://10.0.0.3:8317/v1", polish_enabled=True,
    polishing_model="gpt-x", api_key_file="/keys/client_api_key",
    phoneme_service="http://10.0.0.4:8060/v1", phoneme_service_on=False,
    single_asr=settings.PRIMARY_ASR,
)


@pytest.fixture
def root(config_root) -> ConfigRoot:
    return ConfigRoot(config_root)


def stored_rows(root) -> dict:
    with sqlite3.connect(root.settings_db) as db:
        return dict(db.execute("SELECT key, value FROM settings").fetchall())


def test_nothing_is_configured_without_a_database(root):
    assert settings.load(root) is None
    assert not root.path.exists()


def code_strings(path: Path) -> list[str]:
    """The string values a module uses: every string constant except docstrings (notes may name a model)."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    docstrings = {id(node.body[0].value) for node in ast.walk(tree)
                  if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
                  and node.body and isinstance(node.body[0], ast.Expr)
                  and isinstance(node.body[0].value, ast.Constant)}
    return [node.value for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings]


def test_the_code_holds_no_service_address():
    """Settings live only in settings.db: no value in the package names a service port, model or key file."""
    strings = [text for path in (REPO_ROOT / "votype").glob("*.py")
               if path.name != "setup.py"  # Setup's suggestions are prompts, never fallbacks
               for text in code_strings(path)]
    for needle in ("8040", "8050", "8060", "8317", "gpt-5", "client_api_key"):
        assert not [text for text in strings if needle in text], needle


def test_a_database_without_the_primary_asr_url_is_not_configured(root):
    root.path.mkdir(parents=True)
    with sqlite3.connect(root.settings_db) as db:
        db.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL)")
        db.execute("INSERT INTO settings VALUES ('polishing-model', 'gpt-x', 'now')")

    assert settings.load(root) is None


def test_save_then_load_returns_exactly_what_was_saved(root):
    settings.save(root, FULL)

    assert settings.load(root) == FULL
    assert stored_rows(root) == {key: value for key, value in FULL.as_rows().items()}


def test_settings_that_are_not_set_have_no_row(root):
    settings.save(root, FULL)
    settings.save(root, replace(FULL, phoneme_service="", api_key_file="", polish_enabled=False))

    rows = stored_rows(root)
    assert "phoneme-service" not in rows and "api-key-file" not in rows
    assert rows["polish"] == "off" and rows["phoneme-service-state"] == "off"


def test_save_is_all_or_nothing(root, monkeypatch):
    """A failure in the middle of a save leaves the previous Settings intact (one transaction)."""
    settings.save(root, FULL)
    changed = replace(FULL, primary_asr="http://10.9.9.9:1/v1", polishing_model="other")
    real_as_rows = settings.Settings.as_rows

    def rows_then_garbage(self):
        rows = real_as_rows(self)
        rows["single-asr"] = object()  # sqlite cannot bind it: fails after earlier rows were written
        return rows

    monkeypatch.setattr(settings.Settings, "as_rows", rows_then_garbage)
    with pytest.raises(sqlite3.Error):
        settings.save(root, changed)
    monkeypatch.undo()

    assert settings.load(root) == FULL


def test_a_missing_switch_row_is_on_when_the_service_has_a_url(root):
    """Databases written before the switches existed held only URLs, and every URL was used."""
    root.path.mkdir(parents=True)
    with sqlite3.connect(root.settings_db) as db:
        db.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL)")
        db.executemany("INSERT INTO settings VALUES (?, ?, 'now')",
                       [("primary-asr", "http://a:1/v1"), ("secondary-asr", "http://b:1/v1")])

    loaded = settings.load(root)

    assert loaded.secondary_asr_on
    assert not loaded.polish_enabled and not loaded.phoneme_service_on
    assert loaded.polishing_endpoint == "" and loaded.polishing_model == "" and loaded.api_key_file == ""


def test_unknown_stored_values_are_ignored(root):
    settings.save(root, FULL)
    with sqlite3.connect(root.settings_db) as db:
        db.execute("UPDATE settings SET value = 'later' WHERE key = 'secondary-asr-state'")
        db.execute("UPDATE settings SET value = 'tertiary-asr' WHERE key = 'single-asr'")

    loaded = settings.load(root)
    assert loaded.secondary_asr_on  # unknown switch value: decided by the stored URL
    assert loaded.single_asr == settings.PRIMARY_ASR


@pytest.mark.parametrize("change,problem", [
    ({"secondary_asr": "", "secondary_asr_on": True}, "secondary ASR service is on but has no URL"),
    ({"phoneme_service": "localhost:8060"}, "Phoneme service: invalid URL"),
    ({"polishing_model": ""}, "no Polishing model"),
    ({"api_key_file": ""}, "no API key file"),
    ({"polish_enabled": False, "single_asr": settings.SECONDARY_ASR, "secondary_asr_on": False},
     "single ASR (secondary-asr) is off"),
])
def test_problems_name_what_is_missing(change, problem):
    assert any(problem in found for found in settings.problems(replace(FULL, **change)))


def test_complete_settings_have_no_problems():
    assert settings.problems(FULL) == []
    assert settings.problems(settings.Settings(primary_asr="http://a:1/v1")) == []


def test_with_value_rejects_a_url_for_a_setting_that_is_not_a_url():
    for key in (settings.POLISH, settings.SINGLE_ASR, settings.SECONDARY_ASR_STATE):
        with pytest.raises(settings.InvalidSettingError):
            settings.with_value(FULL, key, "http://127.0.0.1:1/v1")
    with pytest.raises(settings.InvalidSettingError):
        settings.with_value(FULL, "tertiary-asr", "http://127.0.0.1:1/v1")


def test_with_value_parses_the_command_line_forms():
    off = settings.with_value(FULL, "secondary-asr-state", "off")
    keyed = settings.with_value(FULL, "api-key-file", "~/k")

    assert not off.secondary_asr_on
    assert keyed.api_key_file == str(Path("~/k").expanduser())
    with pytest.raises(settings.InvalidSettingError):
        settings.with_value(FULL, "polish", "maybe")
    with pytest.raises(settings.InvalidSettingError, match="votype setup"):
        settings.with_value(None, "polish", "on")


def test_load_reads_fresh_after_another_process_writes(root):
    """A long-lived process (the daemon) sees another process's save on its next load, with no restart."""
    settings.save(root, FULL)
    script = (
        "import sys, dataclasses\n"
        "from votype import settings\n"
        "from votype.config import ConfigRoot\n"
        "root = ConfigRoot(__import__('pathlib').Path(sys.argv[1]))\n"
        "settings.save(root, dataclasses.replace(settings.load(root), primary_asr='http://10.9.9.9:1/v1'))\n"
    )
    subprocess.run([sys.executable, "-c", script, str(root.path)], cwd=REPO_ROOT, check=True, timeout=30)

    assert settings.load(root).primary_asr == "http://10.9.9.9:1/v1"


def test_concurrent_writers_and_readers_do_not_fail(root):
    """Several processes writing and reading at once: no 'database is locked' errors, last write wins."""
    script = (
        "import sys\n"
        "from votype import settings\n"
        "from votype.config import ConfigRoot\n"
        "root = ConfigRoot(__import__('pathlib').Path(sys.argv[1]))\n"
        "for i in range(40):\n"
        "    settings.save(root, settings.Settings(primary_asr=f'http://127.0.0.1:{1000 + i}/v1'))\n"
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
    settings.save(root, FULL)
    with sqlite3.connect(root.settings_db) as db:
        db.execute("ALTER TABLE settings ADD COLUMN future_column TEXT")
        db.execute("INSERT INTO settings (key, value, updated_at, future_column) "
                   "VALUES ('future-setting', 'x', 'now', 'y')")
        db.execute("CREATE TABLE future_table (id INTEGER)")

    settings.save(root, replace(FULL, secondary_asr="http://10.0.0.9:1/v1"))

    loaded = settings.load(root)
    assert (loaded.primary_asr, loaded.secondary_asr) == (FULL.primary_asr, "http://10.0.0.9:1/v1")
    with sqlite3.connect(root.settings_db) as db:
        assert db.execute("SELECT value FROM settings WHERE key = 'future-setting'").fetchone() == ("x",)
