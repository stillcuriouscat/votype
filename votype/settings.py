"""User settings: the two ASR service URLs, the Polishing endpoint URL and the Polishing model.

Stored in SQLite under the config root and shared by the CLI and the settings dialog.
Every `load` reads the database afresh, so a change applies to the next Recording
without restarting the daemon.

Schema rule (downgrade safety): only additive changes. A new setting is a new row in the
key/value table; unknown rows, columns and tables are ignored, never dropped or rewritten.
"""

import sqlite3
from collections.abc import Iterable
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import datetime
from urllib.parse import urlsplit

from votype import config
from votype.config import ConfigRoot
from votype.http_client import ServiceError, get
from votype.polish import SERVICE_NAME as POLISHING_SERVICE_NAME

PRIMARY_ASR = "primary-asr"
SECONDARY_ASR = "secondary-asr"
POLISHING_ENDPOINT = "polishing-endpoint"
POLISHING_MODEL = "polishing-model"
URL_KEYS = (PRIMARY_ASR, SECONDARY_ASR, POLISHING_ENDPOINT)
KEYS = (*URL_KEYS, POLISHING_MODEL)

_FIELDS = {
    PRIMARY_ASR: "primary_asr",
    SECONDARY_ASR: "secondary_asr",
    POLISHING_ENDPOINT: "polishing_endpoint",
    POLISHING_MODEL: "polishing_model",
}
BUSY_TIMEOUT_S = 10.0
MODELS_TIMEOUT_S = 15.0
_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS settings ("
    "key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL)"
)


@dataclass(frozen=True)
class Settings:
    primary_asr: str
    secondary_asr: str
    polishing_endpoint: str
    polishing_model: str

    def get(self, key: str) -> str:
        return getattr(self, _FIELDS[key])


DEFAULTS = Settings(
    primary_asr=config.DEFAULT_PRIMARY_ASR_URL,
    secondary_asr=config.DEFAULT_SECONDARY_ASR_URL,
    polishing_endpoint=config.DEFAULT_POLISHING_ENDPOINT,
    polishing_model=config.DEFAULT_POLISHING_MODEL,
)


class InvalidSettingError(ValueError):
    """A setting name or value was rejected; nothing was stored."""


class UnknownModelError(InvalidSettingError):
    """The Polishing endpoint does not offer the requested model; nothing was stored."""

    def __init__(self, model: str, available: Iterable[str]) -> None:
        self.model = model
        self.available = tuple(available)
        listing = "\n".join(f"  {name}" for name in self.available) or "  (none)"
        super().__init__(f"unknown Polishing model {model!r}; the Polishing endpoint offers:\n{listing}")


def validate_url(url: str) -> str:
    """Return the URL unchanged if it is an http(s) base URL, else raise InvalidSettingError."""
    try:
        parts = urlsplit(url)
        port_ok = parts.port is None or parts.port > 0
    except ValueError:
        port_ok = False
    if (
        not port_ok
        or parts.scheme not in ("http", "https")
        or not parts.hostname
        or parts.query or parts.fragment
        or any(ch.isspace() for ch in url)
    ):
        raise InvalidSettingError(f"invalid URL {url!r}: expected http(s)://host[:port][/path]")
    return url


def load(root: ConfigRoot) -> Settings:
    """Current settings: stored values over the defaults. Never creates files."""
    if not root.settings_db.exists():
        return DEFAULTS
    with closing(_connect(root)) as db:
        db.execute(_SCHEMA)  # the file may exist before its first writer created the table
        rows = db.execute("SELECT key, value FROM settings").fetchall()
    stored = {_FIELDS[key]: value for key, value in rows if key in _FIELDS}
    return replace(DEFAULTS, **stored)


def set_url(root: ConfigRoot, key: str, url: str) -> Settings:
    """Store one of the URL settings and return the new settings."""
    if key not in URL_KEYS:
        raise InvalidSettingError(f"not a URL setting: {key!r} (expected one of {', '.join(URL_KEYS)})")
    _store(root, key, validate_url(url))
    return load(root)


def set_polishing_model(root: ConfigRoot, model: str, available: Iterable[str]) -> Settings:
    """Store the Polishing model if it is one of `available` (from `list_polishing_models`)."""
    available = tuple(available)
    if not model.strip():
        raise InvalidSettingError("Polishing model name must not be empty")
    if model not in available:
        raise UnknownModelError(model, available)
    _store(root, POLISHING_MODEL, model)
    return load(root)


def list_polishing_models(endpoint: str, api_key: str) -> list[str]:
    """Model names the Polishing endpoint offers (GET /v1/models); raises ServiceError."""
    url = f"{endpoint.rstrip('/')}/models"
    reply = get(POLISHING_SERVICE_NAME, url, {"Authorization": f"Bearer {api_key}"}, MODELS_TIMEOUT_S)
    data = reply.get("data") if isinstance(reply, dict) else None
    if not isinstance(data, list) or not all(isinstance(m, dict) and isinstance(m.get("id"), str) for m in data):
        raise ServiceError(POLISHING_SERVICE_NAME, f"unexpected /models response: {str(reply)[:200]}")
    return [m["id"] for m in data]


def _connect(root: ConfigRoot) -> sqlite3.Connection:
    db = sqlite3.connect(root.settings_db, timeout=BUSY_TIMEOUT_S, isolation_level=None)
    db.execute(f"PRAGMA busy_timeout = {int(BUSY_TIMEOUT_S * 1000)}")
    return db


def _store(root: ConfigRoot, key: str, value: str) -> None:
    root.path.mkdir(parents=True, exist_ok=True)
    with closing(_connect(root)) as db:
        db.execute("PRAGMA journal_mode = WAL")
        db.execute(_SCHEMA)
        db.execute(
            "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            (key, value, datetime.now().isoformat(timespec="seconds")),
        )
