"""Config root. Settings (service addresses and the rest) live in <root>/settings.db.

Every file Votype writes lives under one config root: `--root`, else $VOTYPE_ROOT, else
~/.config/voice-input. Votype runs the same way wherever its code lives (the installed package, an
extracted Candidate or the source checkout); tests isolate themselves with their own root or container.
"""

import os
from dataclasses import dataclass
from pathlib import Path

CONFIG_ROOT_ENV = "VOTYPE_ROOT"
DEFAULT_CONFIG_ROOT = Path("~/.config/voice-input")
PRODUCT_NAME = "Votype"
PACKAGE_DIR = Path(__file__).resolve().parent


def resolve_config_root(explicit: Path | None) -> Path:
    """Explicit root (--root), else $VOTYPE_ROOT, else the default root."""
    if explicit is not None:
        return Path(explicit).expanduser()
    from_env = os.environ.get(CONFIG_ROOT_ENV)
    if from_env:
        return Path(from_env).expanduser()
    return DEFAULT_CONFIG_ROOT.expanduser()


@dataclass(frozen=True)
class ConfigRoot:
    """All paths under one config root."""

    path: Path

    @property
    def training_csv(self) -> Path:
        return self.path / "transcriptions.csv"

    @property
    def error_log(self) -> Path:
        return self.path / "errors.log"

    @property
    def settings_db(self) -> Path:
        return self.path / "settings.db"


def read_api_key(path: Path | str) -> str:
    """The Polishing endpoint API key from its file. Never print it."""
    key = Path(path).expanduser().read_text(encoding="utf-8").strip()
    if not key:
        raise ValueError(f"API key file is empty: {path}")
    return key


def read_api_key_for_polish(path: Path) -> tuple[str, str]:
    """(key, "") or ("", why the key cannot be used): a missing or empty key file fails Polish, not the Recording."""
    try:
        return read_api_key(path), ""
    except OSError as exc:
        return "", f"cannot read the API key file {path}: {exc.strerror or exc}"
    except ValueError as exc:
        return "", str(exc)
