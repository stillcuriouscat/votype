"""Logic behind the settings dialog: Polish on/off, the Polishing model, the single ASR for Polish off.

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

LOADING_MESSAGE = "Loading models from the ASR services and the Polishing endpoint..."


@dataclass(frozen=True)
class PickerState:
    """What the dialog shows. `models` is empty while loading or when the fetch failed."""

    current_model: str
    urls: tuple[tuple[str, str], ...]
    models: tuple[str, ...] = ()
    error: str | None = None
    loading: bool = False
    polish_enabled: bool = True
    single_asr: str = settings.PRIMARY_ASR
    asr_choices: tuple[settings.AsrChoice, ...] = ()

    @property
    def selected_index(self) -> int | None:
        """Index of the current model in `models`, or None when it is not offered."""
        return self.models.index(self.current_model) if self.current_model in self.models else None

    @property
    def can_save(self) -> bool:
        """Saving with Polish on needs the Polishing endpoint's model list."""
        return not self.loading and self.error is None and bool(self.models)

    @property
    def can_save_polish_off(self) -> bool:
        """Saving with Polish off needs no Polishing endpoint, only the ASR list."""
        return not self.loading and bool(self.asr_choices)

    @property
    def polishing_model_sensitive(self) -> bool:
        """The Polishing model list is greyed out while Polish is off (the stored model is kept)."""
        return self.polish_enabled and self.can_save

    @property
    def selected_asr_index(self) -> int | None:
        keys = [choice.key for choice in self.asr_choices]
        return keys.index(self.single_asr) if self.single_asr in keys else None


def _base_state(current: settings.Settings, **fields) -> PickerState:
    urls = tuple((key, current.get(key)) for key in settings.URL_KEYS)
    return PickerState(current_model=current.polishing_model, urls=urls, polish_enabled=current.polish_enabled,
                       single_asr=current.single_asr, **fields)


def loading_state(root: ConfigRoot) -> PickerState:
    """The state shown while the model list is being fetched."""
    return _base_state(settings.load(root), loading=True)


def fetch_state(root: ConfigRoot, api_key_file: Path) -> PickerState:
    """Read the current settings, the ASR services' and the endpoint's models.

    Blocks on the network: never call on the GTK thread.
    """
    current = settings.load(root)
    asr_choices = tuple(settings.list_asr_choices(current))
    api_key = ""
    try:
        api_key = config.read_api_key(api_key_file)
        models = settings.list_polishing_models(current.polishing_endpoint, api_key)
    except (ServiceError, OSError, ValueError) as exc:
        error = str(exc).replace(api_key, REDACTED) if api_key else str(exc)
        return _base_state(current, error=error, asr_choices=asr_choices)
    if not models:
        return _base_state(current, error=f"the Polishing endpoint {current.polishing_endpoint} offers no models",
                           asr_choices=asr_choices)
    return _base_state(current, models=tuple(models), asr_choices=asr_choices)


def fetch_in_background(root: ConfigRoot, api_key_file: Path,
                        deliver: Callable[[PickerState], None]) -> threading.Thread:
    """Run `fetch_state` on a worker thread and hand the result to `deliver` (called on that thread)."""
    thread = threading.Thread(target=lambda: deliver(fetch_state(root, api_key_file)),
                              name="model-picker-fetch", daemon=True)
    thread.start()
    return thread


def save(root: ConfigRoot, state: PickerState, chosen: str | None, polish_enabled: bool | None = None,
         single_asr: str | None = None) -> settings.Settings:
    """Store the dialog's choices; raises InvalidSettingError and stores nothing when any is invalid.

    `polish_enabled`/`single_asr` of None leave those settings unchanged. With Polish on, `chosen`
    must be one of the offered Polishing models; with Polish off the stored model is left as it is.
    """
    polish_on = state.polish_enabled if polish_enabled is None else polish_enabled
    if single_asr is not None:
        settings.validate_choice(settings.SINGLE_ASR, single_asr)
    if polish_on:
        if not state.can_save:
            raise settings.InvalidSettingError(state.error or "the model list has not been loaded")
        if not (chosen or "").strip():
            raise settings.InvalidSettingError("Polishing model name must not be empty")
        if chosen not in state.models:
            raise settings.UnknownModelError(chosen, state.models)
    elif state.loading:
        raise settings.InvalidSettingError("the ASR list has not been loaded")
    if single_asr is not None:
        settings.set_single_asr(root, single_asr)
    if polish_on:
        settings.set_polishing_model(root, chosen, state.models)
    if polish_enabled is not None:
        settings.set_polish(root, polish_enabled)
    return settings.load(root)


def asr_choice_text(choice: settings.AsrChoice) -> str:
    """How the dialog lists an ASR service: its reported model, or its address."""
    text = f"{choice.label} ({choice.key})"
    return f"{text} - unreachable" if choice.error else text


def saved_message(updated: settings.Settings) -> str:
    if updated.polish_enabled:
        return f"Saved. The next Recording is polished with {updated.polishing_model}."
    return f"Saved. Polish is off: the next Recording uses only {updated.single_asr}."


def current_message(state: PickerState) -> str:
    if state.polish_enabled:
        return f"Current: Polish on, {state.current_model}"
    return f"Current: Polish off, {state.single_asr} only (Polishing model {state.current_model} kept)"
