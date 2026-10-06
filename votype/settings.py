"""User Settings: the services (base URL and on/off), the Polishing model, the API key file, the single ASR
and the ASR and Polish timeouts.

Stored only in SQLite under the config root; the code holds no service addresses and no
default values, except for the timeouts: a timeout with no row is the module constant in
votype.asr / votype.polish (R9). Nothing is configured until the primary ASR service's URL is stored
(by `votype setup`). Every `load` reads the database afresh, so a change applies to the
next Recording without restarting the daemon.

This module only stores and validates the shape of Settings. Every change path (Setup,
`votype settings set`, the settings page) goes through `votype.checks.save_checked`, which
checks every service that is on before saving.

Schema rule (downgrade safety): only additive changes. A new setting is a new row in the
key/value table; unknown rows, columns and tables are ignored, never dropped or rewritten.
"""

import math
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, fields, replace
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

from votype import asr, polish
from votype.config import ConfigRoot
from votype.http_client import ServiceError, get
from votype.polish import SERVICE_NAME as POLISHING_SERVICE_NAME

PRIMARY_ASR = "primary-asr"
SECONDARY_ASR = "secondary-asr"
SECONDARY_ASR_STATE = "secondary-asr-state"
POLISHING_ENDPOINT = "polishing-endpoint"
POLISH = "polish"  # the Polishing endpoint's on/off switch ("Polish off")
POLISHING_MODEL = "polishing-model"
API_KEY_FILE = "api-key-file"
PHONEME_SERVICE = "phoneme-service"
PHONEME_SERVICE_STATE = "phoneme-service-state"
SINGLE_ASR = "single-asr"
ASR_TIMEOUT = "asr-timeout-s"
ASR_TIMEOUT_PER_AUDIO = "asr-timeout-s-per-audio-s"
POLISH_TIMEOUT = "polish-timeout-s"
LONG_POLISH_BASE = "long-polish-base-s"
LONG_POLISH_PER_CHAR = "long-polish-s-per-char"
TIMEOUT_KEYS = (ASR_TIMEOUT, ASR_TIMEOUT_PER_AUDIO, POLISH_TIMEOUT, LONG_POLISH_BASE, LONG_POLISH_PER_CHAR)
RATE_KEYS = (ASR_TIMEOUT_PER_AUDIO, LONG_POLISH_PER_CHAR)  # seconds per unit: 0 is allowed
ON = "on"
OFF = "off"
ASR_KEYS = (PRIMARY_ASR, SECONDARY_ASR)
URL_KEYS = (PRIMARY_ASR, SECONDARY_ASR, POLISHING_ENDPOINT, PHONEME_SERVICE)
# The on/off row of each optional service; the primary ASR service is always on.
SWITCHES = {SECONDARY_ASR: SECONDARY_ASR_STATE, POLISHING_ENDPOINT: POLISH, PHONEME_SERVICE: PHONEME_SERVICE_STATE}
SWITCH_KEYS = tuple(SWITCHES.values())
KEYS = (PRIMARY_ASR, SECONDARY_ASR, SECONDARY_ASR_STATE, POLISHING_ENDPOINT, POLISH, POLISHING_MODEL,
        API_KEY_FILE, PHONEME_SERVICE, PHONEME_SERVICE_STATE, SINGLE_ASR, *TIMEOUT_KEYS)
SERVICE_NAMES = {
    PRIMARY_ASR: "primary ASR service",
    SECONDARY_ASR: "secondary ASR service",
    POLISHING_ENDPOINT: "Polishing endpoint",
    PHONEME_SERVICE: "Phoneme service",
}
SETUP_HINT = "Votype is not set up: run `votype setup` first."

BUSY_TIMEOUT_S = 10.0
MODELS_TIMEOUT_S = 15.0
ASR_MODELS_TIMEOUT_S = 5.0
_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS settings ("
    "key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL)"
)


@dataclass(frozen=True)
class Settings:
    """Exactly what settings.db holds. An empty string is a setting that is not set; a timeout that is
    None has no row, and its default applies."""

    primary_asr: str
    secondary_asr: str = ""
    secondary_asr_on: bool = False
    polishing_endpoint: str = ""
    polish_enabled: bool = False
    polishing_model: str = ""
    api_key_file: str = ""
    phoneme_service: str = ""
    phoneme_service_on: bool = False
    single_asr: str = PRIMARY_ASR  # the ASR service (a key of ASR_KEYS) used alone when Polish is off
    asr_timeout_s: float | None = None
    asr_timeout_s_per_audio_s: float | None = None
    polish_timeout_s: float | None = None
    long_polish_base_s: float | None = None
    long_polish_s_per_char: float | None = None

    def get(self, key: str) -> str:
        """The stored text of one row ("on"/"off" for the switches, "" for a timeout with no row)."""
        value = getattr(self, _FIELDS[key])
        if isinstance(value, bool):
            return ON if value else OFF
        if isinstance(value, (int, float)):
            return seconds_text(float(value))
        return "" if value is None else value

    def is_on(self, service: str) -> bool:
        """Whether a service (a key of URL_KEYS) is on."""
        return service == PRIMARY_ASR or self.get(SWITCHES[service]) == ON

    def as_rows(self) -> dict[str, str]:
        """Every setting's text; a timeout with no row is left out (its default applies)."""
        return {key: self.get(key) for key in KEYS if key not in TIMEOUT_KEYS or self.get(key)}


_FIELDS = dict(zip(KEYS, (f.name for f in fields(Settings)), strict=True))
_CHOICES = {key: (ON, OFF) for key in SWITCH_KEYS} | {SINGLE_ASR: ASR_KEYS}


class SettingsDamaged(sqlite3.DatabaseError):
    """The settings database is not a readable SQLite database; Votype refuses to work until it is repaired."""


class InvalidSettingError(ValueError):
    """A setting name or value was rejected; nothing was stored."""


class NotSaved(InvalidSettingError):
    """Settings were rejected as a whole; `problems` says why. Nothing was stored."""

    def __init__(self, problems: Iterable[str]) -> None:
        self.problems = tuple(problems)
        super().__init__("nothing was saved:\n" + "\n".join(f"  {problem}" for problem in self.problems))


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


def validate_choice(key: str, value: str) -> str:
    """Return `value` if it is allowed for the fixed-choice setting `key`, else raise InvalidSettingError."""
    if value not in _CHOICES[key]:
        raise InvalidSettingError(f"invalid {key} {value!r} (expected one of {', '.join(_CHOICES[key])})")
    return value


def seconds_text(seconds: float) -> str:
    """A timeout as stored and shown: 30.0 -> "30", 0.03 -> "0.03"."""
    return repr(seconds).removesuffix(".0")


def validate_seconds(key: str, text: str) -> float | None:
    """The timeout `text` means for `key`: None when empty (the default), else a finite number of seconds,
    greater than 0 (0 or more for RATE_KEYS); raise InvalidSettingError otherwise."""
    if not text.strip():
        return None
    try:
        seconds = float(text)
    except ValueError:
        seconds = math.nan
    rate = key in RATE_KEYS
    if not math.isfinite(seconds) or seconds < 0 or (seconds == 0 and not rate):
        expected = "a number of seconds, 0 or more" if rate else "a number of seconds greater than 0"
        raise InvalidSettingError(f"invalid {key} {text!r} (expected {expected})")
    return seconds


def default_seconds() -> dict[str, float]:
    """The timeout each timeout setting falls back to when it has no row."""
    return {ASR_TIMEOUT: asr.ASR_TIMEOUT_S, ASR_TIMEOUT_PER_AUDIO: asr.ASR_TIMEOUT_S_PER_AUDIO_S,
            POLISH_TIMEOUT: polish.POLISH_TIMEOUT_S, LONG_POLISH_BASE: polish.LONG_POLISH_BASE_S,
            LONG_POLISH_PER_CHAR: polish.LONG_POLISH_S_PER_CHAR}


def key_file_path(text: str) -> str:
    """The API key file as stored: `~` expanded, absolute."""
    if not text.strip():
        raise InvalidSettingError("API key file path must not be empty")
    return str(Path(text.strip()).expanduser().absolute())


def with_value(current: Settings | None, key: str, value: str) -> Settings:
    """`current` with one row changed from its text form (as typed on the command line)."""
    if key not in KEYS:
        raise InvalidSettingError(f"unknown setting {key!r} (expected one of {', '.join(KEYS)})")
    if current is None and key != PRIMARY_ASR:
        raise InvalidSettingError(SETUP_HINT)
    if key in URL_KEYS:
        stored: str | bool = validate_url(value)
    elif key in SWITCH_KEYS:
        stored = validate_choice(key, value) == ON
    elif key in _CHOICES:
        stored = validate_choice(key, value)
    elif key == API_KEY_FILE:
        stored = key_file_path(value)
    elif key in TIMEOUT_KEYS:
        stored = validate_seconds(key, value)
    else:
        stored = value
    if current is None:
        return Settings(primary_asr=stored)
    return replace(current, **{_FIELDS[key]: stored})


def from_rows(rows: dict[str, str]) -> Settings:
    """Settings from their text rows (the settings page's form); missing rows are not set / off."""
    unknown = sorted(set(rows) - set(KEYS))
    if unknown:
        raise InvalidSettingError(f"unknown setting {unknown[0]!r}")
    primary = rows.get(PRIMARY_ASR, "").strip()
    if not primary:
        raise NotSaved(["the primary ASR service needs a URL"])
    current = Settings(primary_asr=primary)
    for key in KEYS:
        value = rows.get(key, "").strip()
        if not value or key == PRIMARY_ASR:  # an empty row keeps the default: not set, off, primary-asr
            continue
        if key in URL_KEYS:
            current = replace(current, **{_FIELDS[key]: value})  # syntax is checked by problems()
        else:
            current = with_value(current, key, value)
    return current


def polishing_model_text(current: Settings | None) -> str:
    """The Polishing model as `votype status` shows it."""
    if current is None:
        return "not set up"
    return current.polishing_model or "not set"


def problems(current: Settings) -> list[str]:
    """What makes these Settings unusable, before any service is contacted (empty when none)."""
    found = []
    for key in URL_KEYS:
        url = current.get(key)
        if current.is_on(key) and not url:
            found.append(f"{SERVICE_NAMES[key]} is on but has no URL")
        elif url:
            try:
                validate_url(url)
            except InvalidSettingError as exc:
                found.append(f"{SERVICE_NAMES[key]}: {exc}")
    if current.polish_enabled:
        if not current.polishing_model.strip():
            found.append("Polishing endpoint is on but no Polishing model is chosen")
        if not current.api_key_file.strip():
            found.append("Polishing endpoint is on but no API key file is set")
    if current.single_asr not in ASR_KEYS:
        found.append(f"invalid single-asr {current.single_asr!r}")
    elif not current.polish_enabled and not current.is_on(current.single_asr):
        found.append(f"Polish is off and the single ASR ({current.single_asr}) is off; "
                     f"choose an ASR service that is on")
    return found


def load(root: ConfigRoot) -> Settings | None:
    """The stored Settings, or None when nothing is configured (no primary ASR URL). Never creates files.

    A service switch with no row yet is on when the service has a stored URL (older versions
    stored only URLs and used them all). A row this version does not know is ignored.
    """
    if not root.settings_db.exists():
        return None
    with _database(root) as db:
        db.execute(_SCHEMA)  # the file may exist before its first writer created the table
        rows = dict(db.execute("SELECT key, value FROM settings").fetchall())
    if not rows.get(PRIMARY_ASR):
        return None
    for service, switch in SWITCHES.items():
        if rows.get(switch) not in (ON, OFF):
            rows[switch] = ON if rows.get(service) else OFF
    if rows.get(SINGLE_ASR) not in ASR_KEYS:
        rows.pop(SINGLE_ASR, None)
    stored = {_FIELDS[key]: (value == ON if key in SWITCH_KEYS else value)
              for key, value in rows.items() if key in _FIELDS and key not in TIMEOUT_KEYS}
    for key in TIMEOUT_KEYS:
        try:
            stored[_FIELDS[key]] = validate_seconds(key, rows.get(key, ""))
        except InvalidSettingError:
            pass  # a row no version could have written: its default applies
    return Settings(**stored)


def set_aside_damaged(root: ConfigRoot) -> Path:
    """Rename a damaged settings database out of the way (never deleted); returns its new path."""
    aside = root.settings_db.with_name(f"{root.settings_db.name}.damaged-{datetime.now():%Y%m%d-%H%M%S}")
    root.settings_db.rename(aside)
    return aside


def save(root: ConfigRoot, new: Settings) -> Settings:
    """Store all of `new` in one transaction, unchecked. Change paths use checks.save_checked instead.

    A text setting that is empty, or a timeout that is None, is not set: its row is removed. Rows of
    other versions stay.
    """
    root.path.mkdir(parents=True, exist_ok=True)
    now = datetime.now().isoformat(timespec="seconds")
    rows = new.as_rows()
    with _database(root) as db:
        db.execute(_SCHEMA)
        db.execute("BEGIN IMMEDIATE")
        try:
            for key in KEYS:
                value = rows.get(key, "")
                if value:
                    db.execute(
                        "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                        (key, value, now),
                    )
                else:
                    db.execute("DELETE FROM settings WHERE key = ?", (key,))
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise
    return new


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
    """One ASR service that is on, as offered for Polish off.

    `label` is the model id(s) the service reports on GET /models, or its base URL when it
    reports none (whisper.cpp answers 404) or cannot be reached (then `error` says why).
    """

    key: str
    url: str
    label: str
    error: str | None = None


def _asr_choice(key: str, url: str) -> AsrChoice:
    try:
        reply = get(SERVICE_NAMES[key], f"{url.rstrip('/')}/models", {}, ASR_MODELS_TIMEOUT_S)
    except ServiceError as exc:
        return AsrChoice(key, url, url, None if exc.status == 404 else str(exc))
    data = reply.get("data") if isinstance(reply, dict) else None
    ids = [m["id"] for m in data if isinstance(m, dict) and isinstance(m.get("id"), str)] \
        if isinstance(data, list) else []
    return AsrChoice(key, url, ", ".join(ids) or url)


def list_asr_choices(current: Settings) -> list[AsrChoice]:
    """The ASR services that are on and have a valid URL, labelled by what they report. Blocks on the network."""
    return [_asr_choice(key, current.get(key)) for key in ASR_KEYS
            if current.is_on(key) and _is_valid_url(current.get(key))]


def _is_valid_url(url: str) -> bool:
    try:
        validate_url(url)
    except InvalidSettingError:
        return False
    return True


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

