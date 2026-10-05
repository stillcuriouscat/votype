"""Config root, channel and default settings.

Every file Votype writes lives under one config root. Only the installed
package (code under /usr/share/votype) is Production and defaults to the
Production root. Anything else (the source checkout, an extracted Candidate)
is Development: it defaults to its own root and refuses to run on the
Production root, even when that root is given explicitly.
"""

import os
from dataclasses import dataclass
from pathlib import Path

CONFIG_ROOT_ENV = "VOTYPE_ROOT"
DEVELOPMENT_CONFIG_ROOT = Path("~/.config/votype-dev")
PRODUCTION_CONFIG_ROOT = Path("~/.config/voice-input")
PRODUCT_NAME = "Votype"
INSTALLED_PACKAGE_DIR = Path("/usr/share/votype")
PACKAGE_DIR = Path(__file__).resolve().parent

DEFAULT_PRIMARY_ASR_URL = "http://127.0.0.1:8040/v1"
DEFAULT_PRIMARY_ASR_MODEL = "sensevoice-small"
DEFAULT_SECONDARY_ASR_URL = "http://127.0.0.1:8050/v1"
DEFAULT_SECONDARY_ASR_MODEL = "small"
DEFAULT_POLISHING_ENDPOINT = "http://127.0.0.1:8317/v1"
DEFAULT_POLISHING_MODEL = "gpt-5.6-terra"
DEFAULT_API_KEY_FILE = Path("~/.config/cli-proxy-api/client_api_key")


class ProductionRootRefused(ValueError):
    """A Development run (source checkout or Candidate) was pointed at the Production root."""


def is_installed(package_dir: Path = PACKAGE_DIR) -> bool:
    """True when the votype package runs from the installed .deb location."""
    return Path(package_dir).resolve().parent == INSTALLED_PACKAGE_DIR


def resolve_config_root(explicit: Path | None, installed: bool = False) -> Path:
    """Explicit root (--root), else $VOTYPE_ROOT, else the channel's default root."""
    if explicit is not None:
        return Path(explicit).expanduser()
    from_env = os.environ.get(CONFIG_ROOT_ENV)
    if from_env:
        return Path(from_env).expanduser()
    return (PRODUCTION_CONFIG_ROOT if installed else DEVELOPMENT_CONFIG_ROOT).expanduser()


def _is_within_production_root(path: Path) -> bool:
    production = Path(os.path.realpath(PRODUCTION_CONFIG_ROOT.expanduser()))
    resolved = Path(os.path.realpath(path))
    return resolved == production or production in resolved.parents


def select_config_root(explicit: Path | None, installed: bool | None = None) -> "ConfigRoot":
    """The config root for this run; raises ProductionRootRefused for a Development run on the Production root."""
    installed = is_installed() if installed is None else installed
    path = resolve_config_root(explicit, installed)
    if not installed and _is_within_production_root(path):
        raise ProductionRootRefused(
            f"refusing the Production config root {path}: this is a Development run "
            f"(source checkout or Candidate) and only the installed package may use it; "
            f"pass another --root or unset ${CONFIG_ROOT_ENV}"
        )
    return ConfigRoot(path, installed)


@dataclass(frozen=True)
class ConfigRoot:
    """All paths under one config root, and whether the installed package owns it."""

    path: Path
    installed: bool = False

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
        """"production" for the installed package, "development" for anything else."""
        return "production" if self.installed else "development"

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


def read_api_key_for_polish(path: Path) -> tuple[str, str]:
    """(key, "") or ("", why the key cannot be used): a missing or empty key file fails Polish, not the Recording."""
    try:
        return read_api_key(path), ""
    except OSError as exc:
        return "", f"cannot read the API key file {path}: {exc.strerror or exc}"
    except ValueError as exc:
        return "", str(exc)
