"""The voice pipeline: Recording -> both ASR services in parallel -> Polish -> final text.

Service URLs and models arrive as parameters; this module never decides where they come from.

No step is retried and no other service is tried. Each failure is reported once
(notification + log) and the pipeline degrades as follows:
  - primary ASR fails: no final text, no Polish request;
  - secondary ASR fails: Polish the primary text alone;
  - Polish fails: the final text is the primary text.
"""

from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from votype import config, training_data
from votype.asr import AsrService, transcribe
from votype.audio import trim_leading_clipping
from votype.config import ConfigRoot
from votype.http_client import ServiceError
from votype.polish import PolishingSettings, Transcript, default_system_prompt, polish
from votype.reporting import Reporter
from votype.settings import Settings

STEP_PRIMARY_ASR = "primary_asr"
STEP_SECONDARY_ASR = "secondary_asr"
STEP_POLISH = "polish"

CONSEQUENCE = {
    STEP_PRIMARY_ASR: "Nothing was typed.",
    STEP_SECONDARY_ASR: "Polishing the primary ASR text alone.",
    STEP_POLISH: "Using the primary ASR text unpolished.",
}


@dataclass(frozen=True)
class PipelineSettings:
    primary: AsrService
    secondary: AsrService
    polishing: PolishingSettings
    system_prompt: str


def settings_from(user_settings: Settings, api_key: str) -> PipelineSettings:
    """Pipeline settings for one Recording from the user settings (load them fresh per Recording)."""
    return PipelineSettings(
        primary=AsrService("primary ASR service", user_settings.primary_asr, config.DEFAULT_PRIMARY_ASR_MODEL),
        secondary=AsrService("secondary ASR service", user_settings.secondary_asr,
                             config.DEFAULT_SECONDARY_ASR_MODEL),
        polishing=PolishingSettings(user_settings.polishing_endpoint, user_settings.polishing_model, api_key),
        system_prompt=default_system_prompt(),
    )


@dataclass(frozen=True)
class Failure:
    step: str
    message: str  # the text that was reported (secrets redacted)


@dataclass(frozen=True)
class PipelineResult:
    transcript: Transcript | None  # None when the primary ASR service failed
    final_text: str  # empty when there is nothing to type
    failures: tuple[Failure, ...] = ()

    @property
    def failed_steps(self) -> tuple[str, ...]:
        return tuple(failure.step for failure in self.failures)

    @property
    def has_output(self) -> bool:
        return STEP_PRIMARY_ASR not in self.failed_steps


def _outcome(future: Future) -> tuple[str | None, ServiceError | None]:
    try:
        return future.result(), None
    except ServiceError as exc:
        return None, exc


def transcribe_both(primary: AsrService, secondary: AsrService,
                    wav_bytes: bytes) -> tuple[tuple[str | None, ServiceError | None], ...]:
    """Send the Recording to both ASR services at once; return (text, error) for each."""
    with ThreadPoolExecutor(max_workers=2) as pool:
        primary_future = pool.submit(transcribe, primary, wav_bytes)
        secondary_future = pool.submit(transcribe, secondary, wav_bytes)
        return _outcome(primary_future), _outcome(secondary_future)


def _default_reporter(settings: PipelineSettings, config_root: ConfigRoot) -> Reporter:
    return Reporter(config_root.error_log, secrets=(settings.polishing.api_key,))


def _report(reporter: Reporter, step: str, error: ServiceError) -> Failure:
    message = f"{error.service} failed: {error.reason}. {CONSEQUENCE[step]}"
    return Failure(step=step, message=reporter.report(message))


def _polish_or_primary(settings: PipelineSettings, transcript: Transcript,
                       reporter: Reporter) -> tuple[str, Failure | None]:
    try:
        return polish(settings.polishing, settings.system_prompt, transcript), None
    except ServiceError as exc:
        return transcript.primary, _report(reporter, STEP_POLISH, exc)


def run(recording: Path, settings: PipelineSettings, config_root: ConfigRoot,
        reporter: Reporter | None = None, on_polishing: Callable[[], None] | None = None) -> PipelineResult:
    """Run the whole pipeline once, report each failure, and append the Training data row.

    `on_polishing` is called right before the Polish request (the daemon shows it in the tray).
    """
    reporter = reporter or _default_reporter(settings, config_root)
    recording = recording.resolve()
    wav_bytes = trim_leading_clipping(recording)
    (primary_text, primary_error), (secondary_text, secondary_error) = transcribe_both(
        settings.primary, settings.secondary, wav_bytes)

    failures = []
    if primary_error is not None:
        failures.append(_report(reporter, STEP_PRIMARY_ASR, primary_error))
    if secondary_error is not None:
        failures.append(_report(reporter, STEP_SECONDARY_ASR, secondary_error))

    transcript = None
    final_text = ""
    if primary_text is not None:
        transcript = Transcript(primary=primary_text, secondary=secondary_text)
    if primary_text is not None and primary_text.strip():  # silence: nothing to polish or type
        if on_polishing is not None:
            on_polishing()
        final_text, polish_failure = _polish_or_primary(settings, transcript, reporter)
        if polish_failure is not None:
            failures.append(polish_failure)

    result = PipelineResult(transcript=transcript, final_text=final_text, failures=tuple(failures))
    training_data.append_row(
        config_root.training_csv, recording, primary_text or "", secondary_text or "",
        final_text, settings.polishing.model, "+".join(result.failed_steps),
    )
    return result
