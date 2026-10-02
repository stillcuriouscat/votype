"""Config root and default settings.

Every file Votype writes lives under one config root. Development defaults to
its own root so that nothing run from the source checkout touches Production.
"""

import os
from dataclasses import dataclass
from pathlib import Path

CONFIG_ROOT_ENV = "VOTYPE_ROOT"
DEVELOPMENT_CONFIG_ROOT = Path("~/.config/votype-dev")
PRODUCTION_CONFIG_ROOT = Path("~/.config/voice-input")
PRODUCT_NAME = "Votype"

DEFAULT_PRIMARY_ASR_URL = "http://127.0.0.1:8040/v1"
DEFAULT_PRIMARY_ASR_MODEL = "sensevoice-small"
DEFAULT_SECONDARY_ASR_URL = "http://127.0.0.1:8050/v1"
DEFAULT_SECONDARY_ASR_MODEL = "small"
DEFAULT_POLISHING_ENDPOINT = "http://127.0.0.1:8317/v1"
DEFAULT_POLISHING_MODEL = "gpt-5.6-terra"
DEFAULT_API_KEY_FILE = Path("~/.config/cli-proxy-api/client_api_key")


def resolve_config_root(explicit: Path | None) -> Path:
    """Explicit root (--root), else $VOTYPE_ROOT, else the Development default."""
    if explicit is not None:
        return Path(explicit).expanduser()
    from_env = os.environ.get(CONFIG_ROOT_ENV)
    if from_env:
        return Path(from_env).expanduser()
    return DEVELOPMENT_CONFIG_ROOT.expanduser()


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

    @property
    def channel(self) -> str:
        """"production" for the Production config root, "development" for any other root."""
        production = os.path.realpath(PRODUCTION_CONFIG_ROOT.expanduser())
        return "production" if os.path.realpath(self.path) == production else "development"

    @property
    def display_name(self) -> str:
        """Tray and notification name, so a Development daemon is never mistaken for Production."""
        return PRODUCT_NAME if self.channel == "production" else f"{PRODUCT_NAME} (dev)"


def read_api_key(path: Path) -> str:
    """The Polishing endpoint API key from its file. Never print it."""
    key = Path(path).expanduser().read_text(encoding="utf-8").strip()
    if not key:
        raise ValueError(f"API key file is empty: {path}")
    return key
