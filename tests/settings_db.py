"""<root>/settings.db as any votype build reads and writes it, with plain sqlite3 (no votype import).

The schema is one table, settings(key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL),
one row per setting. `write_rows` writes exactly what votype's own save writes (`votype settings set`,
the settings page, Setup): one row for every non-empty setting, in one transaction, and a setting that
is empty has no row. The three switch rows are always written, "on" or "off": a service with a URL but no
switch row reads as on (an older version stored only URLs).
"""

import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path

PRIMARY_ASR = "primary-asr"
SECONDARY_ASR = "secondary-asr"
SECONDARY_ASR_STATE = "secondary-asr-state"
POLISHING_ENDPOINT = "polishing-endpoint"
POLISH = "polish"
POLISHING_MODEL = "polishing-model"
API_KEY_FILE = "api-key-file"
PHONEME_SERVICE = "phoneme-service"
PHONEME_SERVICE_STATE = "phoneme-service-state"
SINGLE_ASR = "single-asr"
# Seconds as votype stores them ("30", "0.5"); no row: votype's default timeout applies.
TIMEOUT_KEYS = ("asr-timeout-s", "asr-timeout-s-per-audio-s", "polish-timeout-s", "long-polish-base-s",
                "long-polish-s-per-char")
KEYS = (PRIMARY_ASR, SECONDARY_ASR, SECONDARY_ASR_STATE, POLISHING_ENDPOINT, POLISH, POLISHING_MODEL,
        API_KEY_FILE, PHONEME_SERVICE, PHONEME_SERVICE_STATE, SINGLE_ASR, *TIMEOUT_KEYS)
SWITCH_KEYS = (SECONDARY_ASR_STATE, POLISH, PHONEME_SERVICE_STATE)
ON, OFF = "on", "off"
# What a save of Settings with only the primary ASR service's URL writes (before the URL).
DEFAULT_ROWS = {key: "" for key in KEYS} | {key: OFF for key in SWITCH_KEYS} | {SINGLE_ASR: PRIMARY_ASR}
SCHEMA = "CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL)"
UPSERT = ("INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) "
          "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at")


def db_path(root: Path) -> Path:
    return Path(root) / "settings.db"


def full_rows(given: dict[str, str] | None = None, **named: str) -> dict[str, str]:
    """Every setting: DEFAULT_ROWS with `given` ({key: value}) and `named` (primary_asr="...") on top."""
    rows = dict(DEFAULT_ROWS)
    for key, value in {**(given or {}), **{name.replace("_", "-"): value for name, value in named.items()}}.items():
        if key not in KEYS:
            raise KeyError(f"unknown setting {key!r}")
        rows[key] = value
    return rows


def all_on_rows(primary: str, secondary: str, polishing: str, key_file: Path | str, model: str = "test-model",
                **override: str) -> dict[str, str]:
    """The primary, the secondary ASR service and the Polishing endpoint on; the Phoneme service off."""
    return full_rows({SECONDARY_ASR_STATE: ON, POLISH: ON}, primary_asr=primary, secondary_asr=secondary,
                     polishing_endpoint=polishing, polishing_model=model, api_key_file=str(key_file), **override)


def _connect(root: Path) -> sqlite3.Connection:
    return sqlite3.connect(db_path(root), timeout=10, isolation_level=None)


def _apply(root: Path, rows: dict[str, str]) -> None:
    Path(root).mkdir(parents=True, exist_ok=True)
    now = datetime.now().isoformat(timespec="seconds")
    with closing(_connect(root)) as db:
        db.execute(SCHEMA)
        db.execute("BEGIN IMMEDIATE")
        try:
            for key, value in rows.items():
                if value:
                    db.execute(UPSERT, (key, value, now))
                else:
                    db.execute("DELETE FROM settings WHERE key = ?", (key,))
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise


def write_rows(root: Path, given: dict[str, str] | None = None, **named: str) -> dict[str, str]:
    """Store all settings as votype's save does (full_rows of the arguments); returns the rows written.

    Creates the root. Rows of keys outside KEYS that are already stored stay, as votype keeps them.
    """
    rows = full_rows(given, **named)
    for key in SWITCH_KEYS:
        if rows[key] not in (ON, OFF):
            raise ValueError(f"switch {key} must be {ON!r} or {OFF!r}, not {rows[key]!r}")
    _apply(root, rows)
    return rows


def update_rows(root: Path, changes: dict[str, str]) -> None:
    """Change only these rows (any key, also one votype does not know); an empty value removes the row.

    For states a save never writes, such as an older version's database without switch rows.
    """
    _apply(root, changes)


def read_rows(root: Path) -> dict[str, str] | None:
    """{key: value} of every stored row, or None when there is no settings.db."""
    rows = read_rows_with_times(root)
    return None if rows is None else {key: value for key, (value, _) in rows.items()}


def read_rows_with_times(root: Path) -> dict[str, tuple[str, str]] | None:
    """{key: (value, updated_at)} of every stored row, or None when there is no settings.db."""
    if not db_path(root).exists():
        return None
    with closing(_connect(root)) as db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'settings'").fetchone() is None:
            return {}
        return {key: (value, updated) for key, value, updated in
                db.execute("SELECT key, value, updated_at FROM settings ORDER BY key")}


def configured(root: Path) -> bool:
    """Whether votype counts as set up: settings.db holds a primary ASR service URL."""
    rows = read_rows(root)
    return bool(rows and rows.get(PRIMARY_ASR))


INJECTED_FAILURE = "test: injected failure"


def inject_write_failure(root: Path, after: int) -> None:
    """From now on, the row write (INSERT or UPDATE of a settings row) after the first `after` ones fails
    with SQLITE_CONSTRAINT ("test: injected failure"), inside the writer's own transaction.

    SQLite triggers do it, so it works for any votype build: a counter table counts the row writes; a BEFORE
    trigger aborts the statement once the count reaches `after`. The count is part of the writer's
    transaction: when the writer rolls back, it is back at 0.
    """
    Path(root).mkdir(parents=True, exist_ok=True)
    with closing(_connect(root)) as db:
        db.execute(SCHEMA)
        db.executescript(f"""
            CREATE TABLE IF NOT EXISTS test_row_writes (count INTEGER NOT NULL);
            DELETE FROM test_row_writes;
            INSERT INTO test_row_writes VALUES (0);
            CREATE TRIGGER IF NOT EXISTS test_count_insert AFTER INSERT ON settings
                BEGIN UPDATE test_row_writes SET count = count + 1; END;
            CREATE TRIGGER IF NOT EXISTS test_count_update AFTER UPDATE ON settings
                BEGIN UPDATE test_row_writes SET count = count + 1; END;
            CREATE TRIGGER IF NOT EXISTS test_fail_insert BEFORE INSERT ON settings
                WHEN (SELECT count FROM test_row_writes) >= {int(after)}
                BEGIN SELECT RAISE(ABORT, '{INJECTED_FAILURE}'); END;
            CREATE TRIGGER IF NOT EXISTS test_fail_update BEFORE UPDATE ON settings
                WHEN (SELECT count FROM test_row_writes) >= {int(after)}
                BEGIN SELECT RAISE(ABORT, '{INJECTED_FAILURE}'); END;
        """)

