"""User settings: the ASR service URLs, the Polishing endpoint and model, Polish on/off and the single ASR.

Stored in SQLite under the config root and shared by the CLI and the settings dialog.
Every `load` reads the database afresh, so a change applies to the next Recording
without restarting the daemon.

Schema rule (downgrade safety): only additive changes. A new setting is a new row in the
key/value table; unknown rows, columns and tables are ignored, never dropped or rewritten.
"""

import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import closing, contextmanager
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
POLISH = "polish"
SINGLE_ASR = "single-asr"
URL_KEYS = (PRIMARY_ASR, SECONDARY_ASR, POLISHING_ENDPOINT)
ASR_KEYS = (PRIMARY_ASR, SECONDARY_ASR)
KEYS = (*URL_KEYS, POLISHING_MODEL, POLISH, SINGLE_ASR)
POLISH_ON = "on"
POLISH_OFF = "off"

_FIELDS = {
    PRIMARY_ASR: "primary_asr",
    SECONDARY_ASR: "secondary_asr",
    POLISHING_ENDPOINT: "polishing_endpoint",
    POLISHING_MODEL: "polishing_model",
    POLISH: "polish",
    SINGLE_ASR: "single_asr",
}
# Settings with a fixed set of values; a stored value outside it (from another version) is ignored.
_CHOICES = {POLISH: (POLISH_ON, POLISH_OFF), SINGLE_ASR: ASR_KEYS}
BUSY_TIMEOUT_S = 10.0
MODELS_TIMEOUT_S = 15.0
ASR_MODELS_TIMEOUT_S = 5.0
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
    polish: str = POLISH_ON  # "off": each Recording goes to the single ASR only, no Polish
    single_asr: str = PRIMARY_ASR  # the ASR service (a key of ASR_KEYS) used when Polish is off

    def get(self, key: str) -> str:
        return getattr(self, _FIELDS[key])

    @property
    def polish_enabled(self) -> bool:
        return self.polish != POLISH_OFF


DEFAULTS = Settings(
    primary_asr=config.DEFAULT_PRIMARY_ASR_URL,
    secondary_asr=config.DEFAULT_SECONDARY_ASR_URL,
    polishing_endpoint=config.DEFAULT_POLISHING_ENDPOINT,
    polishing_model=config.DEFAULT_POLISHING_MODEL,
)


class SettingsDamaged(sqlite3.DatabaseError):
    """The settings database is not a readable SQLite database; Votype refuses to work until it is repaired."""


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
    with _database(root) as db:
        db.execute(_SCHEMA)  # the file may exist before its first writer created the table
        rows = db.execute("SELECT key, value FROM settings").fetchall()
    stored = {
        _FIELDS[key]: value for key, value in rows
        if key in _FIELDS and (key not in _CHOICES or value in _CHOICES[key])
    }
    return replace(DEFAULTS, **stored)


def set_url(root: ConfigRoot, key: str, url: str) -> Settings:
    """Store one of the URL settings and return the new settings."""
    if key not in URL_KEYS:
        raise InvalidSettingError(f"not a URL setting: {key!r} (expected one of {', '.join(URL_KEYS)})")
    _store(root, key, validate_url(url))
    return load(root)


def validate_choice(key: str, value: str) -> str:
    """Return `value` if it is allowed for the fixed-choice setting `key`, else raise InvalidSettingError."""
    if value not in _CHOICES[key]:
        raise InvalidSettingError(f"invalid {key} {value!r} (expected one of {', '.join(_CHOICES[key])})")
    return value


def set_polish(root: ConfigRoot, enabled: bool) -> Settings:
    """Turn Polish on or off. The stored Polishing model is kept either way."""
    _store(root, POLISH, POLISH_ON if enabled else POLISH_OFF)
    return load(root)


def set_single_asr(root: ConfigRoot, key: str) -> Settings:
    """Choose the ASR service (primary-asr or secondary-asr) used alone when Polish is off."""
    _store(root, SINGLE_ASR, validate_choice(SINGLE_ASR, key))
    return load(root)


def set_choice(root: ConfigRoot, key: str, value: str) -> Settings:
    """Store a fixed-choice setting given as text (`polish on|off`, `single-asr <ASR key>`)."""
    if key == POLISH:
        return set_polish(root, validate_choice(POLISH, value) == POLISH_ON)
    if key == SINGLE_ASR:
        return set_single_asr(root, value)
    raise InvalidSettingError(f"not a choice setting: {key!r}")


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


@dataclass(frozen=True)
class AsrChoice:
    """One configured ASR service as offered for Polish off.

    `label` is the model id(s) the service reports on GET /models, or its base URL when it
    reports none (whisper.cpp answers 404) or cannot be reached (then `error` says why).
    """

    key: str
    url: str
    label: str
    error: str | None = None


def _asr_choice(key: str, url: str) -> AsrChoice:
    try:
        reply = get(f"{key} service", f"{url.rstrip('/')}/models", {}, ASR_MODELS_TIMEOUT_S)
    except ServiceError as exc:
        return AsrChoice(key, url, url, None if exc.status == 404 else str(exc))
    data = reply.get("data") if isinstance(reply, dict) else None
    ids = [m["id"] for m in data if isinstance(m, dict) and isinstance(m.get("id"), str)] \
        if isinstance(data, list) else []
    return AsrChoice(key, url, ", ".join(ids) or url)


def list_asr_choices(current: Settings) -> list[AsrChoice]:
    """The configured ASR services, labelled by what they report. Blocks on the network."""
    return [_asr_choice(key, current.get(key)) for key in ASR_KEYS]


def _connect(root: ConfigRoot) -> sqlite3.Connection:
    db = sqlite3.connect(root.settings_db, timeout=BUSY_TIMEOUT_S, isolation_level=None)
    db.execute(f"PRAGMA busy_timeout = {int(BUSY_TIMEOUT_S * 1000)}")
    return db


@contextmanager
def _database(root: ConfigRoot) -> Iterator[sqlite3.Connection]:
    """An open settings database; a damaged file raises SettingsDamaged naming it and the repair.

    OperationalError (locked, unable to open) is not damage and passes through unchanged.
    """
    try:
        with closing(_connect(root)) as db:
            yield db
    except sqlite3.OperationalError:
        raise
    except sqlite3.DatabaseError as exc:
        raise SettingsDamaged(f"the settings database {root.settings_db} is damaged ({exc}); "
                              f"run `votype setup` to repair it") from exc


def _store(root: ConfigRoot, key: str, value: str) -> None:
    root.path.mkdir(parents=True, exist_ok=True)
    with _database(root) as db:
        db.execute(_SCHEMA)
        db.execute(
            "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            (key, value, datetime.now().isoformat(timespec="seconds")),
        )
