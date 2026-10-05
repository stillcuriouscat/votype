"""Service checks run before any change to Settings is saved.

Each check is one real request, never retried:
  - an ASR service or the Phoneme service: POST the bundled 1 s silent 16 kHz WAV to
    /audio/transcriptions and expect a JSON reply with "text";
  - the Polishing endpoint: the API key file is readable and GET /models lists the chosen
    Polishing model (no generation request, so no quota is spent).

`save_checked` is the only way the change paths (Setup, `votype settings set`, the settings
page) store Settings: every service that is on must pass, otherwise nothing is saved.
"""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from importlib import resources

from votype import config, settings
from votype.asr import PHONEME_MODEL, PRIMARY_MODEL, SECONDARY_MODEL, AsrService, transcribe
from votype.config import ConfigRoot
from votype.http_client import ServiceError
from votype.reporting import REDACTED
from votype.settings import Settings

SILENT_WAV = "silence-1s.wav"
MODELS = {settings.PRIMARY_ASR: PRIMARY_MODEL, settings.SECONDARY_ASR: SECONDARY_MODEL,
          settings.PHONEME_SERVICE: PHONEME_MODEL}
# What a failed check raises: the service failed, or the key file is unreadable or empty.
CHECK_ERRORS = (ServiceError, OSError, ValueError)


@dataclass(frozen=True)
class CheckFailure:
    service: str  # a key of settings.URL_KEYS
    reason: str

    @property
    def message(self) -> str:
        return f"{settings.SERVICE_NAMES[self.service]} failed its check: {self.reason}"


class ChecksFailed(settings.NotSaved):
    """At least one service that is on failed its check; nothing was saved."""

    def __init__(self, failures: list[CheckFailure]) -> None:
        self.failures = tuple(failures)
        super().__init__(failure.message for failure in self.failures)


def failure_reason(exc: Exception) -> str:
    """Why a check failed (one of CHECK_ERRORS), without the service name."""
    return exc.reason if isinstance(exc, ServiceError) else str(exc)


def silent_wav() -> bytes:
    return resources.files("votype.resources").joinpath(SILENT_WAV).read_bytes()


def check_transcription(service: str, url: str) -> None:
    """An ASR service or the Phoneme service: transcribe 1 s of silence; raises ServiceError."""
    transcribe(AsrService(settings.SERVICE_NAMES[service], url, MODELS[service]), silent_wav())


def polishing_models(endpoint: str, api_key_file: str) -> list[str]:
    """The models the Polishing endpoint offers, read with the key from `api_key_file`.

    Raises ServiceError, OSError or ValueError (unreadable or empty key file); the key never
    appears in the error text.
    """
    api_key = config.read_api_key(api_key_file)
    try:
        return settings.list_polishing_models(endpoint, api_key)
    except ServiceError as exc:
        raise ServiceError(exc.service, exc.reason.replace(api_key, REDACTED), exc.status) from exc


def check_polishing(endpoint: str, api_key_file: str, model: str) -> None:
    """The Polishing endpoint offers `model`; raises ServiceError, OSError or ValueError."""
    offered = polishing_models(endpoint, api_key_file)
    if model not in offered:
        listing = ", ".join(offered) or "(none)"
        raise ValueError(f"the endpoint does not offer the Polishing model {model!r}; it offers: {listing}")


def _check(current: Settings, service: str, api_key_file: str) -> CheckFailure | None:
    url = current.get(service)
    try:
        if service == settings.POLISHING_ENDPOINT:
            check_polishing(url, api_key_file, current.polishing_model)
        else:
            check_transcription(service, url)
    except CHECK_ERRORS as exc:
        return CheckFailure(service, failure_reason(exc))
    return None


def run_checks(current: Settings, api_key_file: str | None = None) -> list[CheckFailure]:
    """Check every service that is on, all at once; returns the failures (empty when all pass).

    `api_key_file` replaces the stored key file for this check only (`--api-key-file`).
    """
    services = [key for key in settings.URL_KEYS if current.is_on(key)]
    key_file = api_key_file or current.api_key_file
    with ThreadPoolExecutor(max_workers=len(services)) as pool:
        results = list(pool.map(lambda service: _check(current, service, key_file), services))
    return [failure for failure in results if failure is not None]


def save_checked(root: ConfigRoot, new: Settings, api_key_file: str | None = None) -> Settings:
    """Save `new` only if it is complete and every service that is on passes its check.

    Raises NotSaved (ChecksFailed for failed checks); nothing is saved then.
    """
    found = settings.problems(new)
    if found:
        raise settings.NotSaved(found)
    failures = run_checks(new, api_key_file)
    if failures:
        raise ChecksFailed(failures)
    return settings.save(root, new)
