"""Logic behind the settings dialog: fetch the offered Polishing models, pick one, save it.

GTK-free so it runs headless. It reads and writes only through votype.settings, the
store the CLI uses, so a change from either side shows up in the other.
"""

import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from votype import config, settings
from votype.config import ConfigRoot
from votype.http_client import ServiceError
from votype.reporting import REDACTED

LOADING_MESSAGE = "Loading models from the Polishing endpoint..."


@dataclass(frozen=True)
class PickerState:
    """What the dialog shows. `models` is empty while loading or when the fetch failed."""

    current_model: str
    urls: tuple[tuple[str, str], ...]
    models: tuple[str, ...] = ()
    error: str | None = None
    loading: bool = False

    @property
    def selected_index(self) -> int | None:
        """Index of the current model in `models`, or None when it is not offered."""
        return self.models.index(self.current_model) if self.current_model in self.models else None

    @property
    def can_save(self) -> bool:
        return not self.loading and self.error is None and bool(self.models)


def _base_state(current: settings.Settings, **fields) -> PickerState:
    urls = tuple((key, current.get(key)) for key in settings.URL_KEYS)
    return PickerState(current_model=current.polishing_model, urls=urls, **fields)


def loading_state(root: ConfigRoot) -> PickerState:
    """The state shown while the model list is being fetched."""
    return _base_state(settings.load(root), loading=True)


def fetch_state(root: ConfigRoot, api_key_file: Path) -> PickerState:
    """Read the current settings and the endpoint's models. Blocks on the network: never call on the GTK thread."""
    current = settings.load(root)
    api_key = ""
    try:
        api_key = config.read_api_key(api_key_file)
        models = settings.list_polishing_models(current.polishing_endpoint, api_key)
    except (ServiceError, OSError, ValueError) as exc:
        error = str(exc).replace(api_key, REDACTED) if api_key else str(exc)
        return _base_state(current, error=error)
    if not models:
        return _base_state(current, error=f"the Polishing endpoint {current.polishing_endpoint} offers no models")
    return _base_state(current, models=tuple(models))


def fetch_in_background(root: ConfigRoot, api_key_file: Path,
                        deliver: Callable[[PickerState], None]) -> threading.Thread:
    """Run `fetch_state` on a worker thread and hand the result to `deliver` (called on that thread)."""
    thread = threading.Thread(target=lambda: deliver(fetch_state(root, api_key_file)),
                              name="model-picker-fetch", daemon=True)
    thread.start()
    return thread


def save(root: ConfigRoot, state: PickerState, chosen: str | None) -> settings.Settings:
    """Store `chosen` as the Polishing model; raises InvalidSettingError and stores nothing otherwise."""
    if not state.can_save:
        raise settings.InvalidSettingError(state.error or "the model list has not been loaded")
    return settings.set_polishing_model(root, chosen or "", state.models)
