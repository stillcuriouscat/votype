"""The voice pipeline: Recording -> both ASR services in parallel -> Polish -> final text.

A Short Transcript (primary text under SHORT_TRANSCRIPT_CHARS characters) skips Polish: the
primary text is the final text. A primary text with no letter or digit is silence: no final text.

With Polish off: Recording -> the single chosen ASR service -> Traditional-to-Simplified
conversion -> final text; the other ASR service and the Polishing endpoint are not called.

Service URLs and models arrive as parameters; this module never decides where they come from.

No step is retried and no other service is tried. Each failure is reported once
(notification + log) and the pipeline degrades as follows:
  - the Recording is digital silence (dead microphone): no final text, no service is called;
  - primary ASR fails: no final text, no Polish request;
  - secondary ASR fails: Polish the primary text alone (a Short Transcript: type it as is);
  - Polish fails (including empty output): the final text is the primary text;
  - Polish off, the single ASR fails: no final text;
  - Polish off, the conversion is unavailable: the final text is the unconverted ASR text.
"""

from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from votype import chinese, config, training_data
from votype.asr import AsrService, transcribe
from votype.audio import is_digital_silence, trim_leading_clipping
from votype.config import ConfigRoot
from votype.http_client import ServiceError
from votype.polish import PolishingSettings, Transcript, default_system_prompt, polish
from votype.reporting import Reporter
from votype.settings import PRIMARY_ASR, Settings

STEP_PRIMARY_ASR = "primary_asr"
STEP_SECONDARY_ASR = "secondary_asr"
STEP_POLISH = "polish"
STEP_SINGLE_ASR = "single_asr"
STEP_SIMPLIFY = "simplify"
STEP_NO_SIGNAL = "no_signal"
NO_OUTPUT_STEPS = (STEP_PRIMARY_ASR, STEP_SINGLE_ASR, STEP_NO_SIGNAL)
SHORT_TRANSCRIPT_CHARS = 15  # a primary text with fewer characters (len of the stripped text) is not polished

CONSEQUENCE = {
    STEP_PRIMARY_ASR: "Nothing was typed.",
    STEP_SECONDARY_ASR: "Polishing the primary ASR text alone.",
    STEP_POLISH: "Using the primary ASR text unpolished.",
    STEP_SINGLE_ASR: "Nothing was typed.",
    STEP_SIMPLIFY: "Typing the ASR text unconverted.",
    STEP_NO_SIGNAL: "Nothing was typed.",
}
SHORT_SECONDARY_CONSEQUENCE = "Typing the short primary ASR text as is."
SILENCE_SECONDARY_CONSEQUENCE = "Nothing was typed (no speech in the primary ASR text)."
NO_SIGNAL_MESSAGE = ("Microphone delivered no signal: every sample of the Recording is zero. "
                     "Check that the microphone is switched on and connected.")


@dataclass(frozen=True)
class PipelineSettings:
    primary: AsrService
    secondary: AsrService
    polishing: PolishingSettings
    system_prompt: str
    polish_enabled: bool = True
    single_asr: str = PRIMARY_ASR  # which of primary/secondary is used alone when Polish is off

    @property
    def single(self) -> AsrService:
        return self.primary if self.single_asr == PRIMARY_ASR else self.secondary


def settings_from(user_settings: Settings, api_key: str) -> PipelineSettings:
    """Pipeline settings for one Recording from the user settings (load them fresh per Recording).

    `api_key` may be empty when Polish is off: no Polish request is made then.
    """
    return PipelineSettings(
        primary=AsrService("primary ASR service", user_settings.primary_asr, config.DEFAULT_PRIMARY_ASR_MODEL),
        secondary=AsrService("secondary ASR service", user_settings.secondary_asr,
                             config.DEFAULT_SECONDARY_ASR_MODEL),
        polishing=PolishingSettings(user_settings.polishing_endpoint, user_settings.polishing_model, api_key),
        system_prompt=default_system_prompt(),
        polish_enabled=user_settings.polish_enabled,
        single_asr=user_settings.single_asr,
    )


@dataclass(frozen=True)
class Failure:
    step: str
    message: str  # the text that was reported (secrets redacted)


@dataclass(frozen=True)
class PipelineResult:
    transcript: Transcript | None  # None when the primary ASR service failed or Polish is off
    final_text: str  # empty when there is nothing to type
    failures: tuple[Failure, ...] = ()

    @property
    def failed_steps(self) -> tuple[str, ...]:
        return tuple(failure.step for failure in self.failures)

    @property
    def has_output(self) -> bool:
        return not any(step in NO_OUTPUT_STEPS for step in self.failed_steps)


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


def _one_line(text: str) -> str:
    """Join the ASR service's per-segment lines (segment breaks are not paragraphs)."""
    return " ".join(line.strip() for line in text.splitlines() if line.strip())


def _simplified_or_unchanged(text: str, reporter: Reporter) -> tuple[str, Failure | None]:
    try:
        return chinese.to_simplified(text), None
    except chinese.ConversionUnavailable as exc:
        message = f"Traditional-to-Simplified conversion failed: {exc}. {CONSEQUENCE[STEP_SIMPLIFY]}"
        return text, Failure(step=STEP_SIMPLIFY, message=reporter.report(message))


def _run_single_asr(recording: Path, wav_bytes: bytes, settings: PipelineSettings, config_root: ConfigRoot,
                    reporter: Reporter) -> PipelineResult:
    """Polish off: the chosen ASR service alone, converted to Simplified Chinese, no Polish request."""
    service = settings.single
    failures = []
    text, final_text = "", ""
    try:
        text = transcribe(service, wav_bytes)
    except ServiceError as exc:
        failures.append(_report(reporter, STEP_SINGLE_ASR, exc))
    if text.strip():
        final_text, simplify_failure = _simplified_or_unchanged(_one_line(text), reporter)
        if simplify_failure is not None:
            failures.append(simplify_failure)
    result = PipelineResult(transcript=None, final_text=final_text, failures=tuple(failures))
    is_primary = settings.single_asr == PRIMARY_ASR
    training_data.append_row(
        config_root.training_csv, recording, text if is_primary else "", "" if is_primary else text,
        final_text, "", "+".join(result.failed_steps),
        polish=training_data.POLISH_OFF, asr_service=service.base_url, asr_model=service.model,
    )
    return result


def _no_signal(recording: Path, settings: PipelineSettings, config_root: ConfigRoot,
               reporter: Reporter) -> PipelineResult:
    """Dead microphone: report it once and call no service (there is nothing to transcribe)."""
    failure = Failure(step=STEP_NO_SIGNAL,
                      message=reporter.report(f"{NO_SIGNAL_MESSAGE} {CONSEQUENCE[STEP_NO_SIGNAL]}"))
    if settings.polish_enabled:
        polishing_model, polish_state = settings.polishing.model, training_data.POLISH_ON
    else:
        polishing_model, polish_state = "", training_data.POLISH_OFF
    training_data.append_row(config_root.training_csv, recording, "", "", "", polishing_model, STEP_NO_SIGNAL,
                             polish=polish_state)
    return PipelineResult(transcript=None, final_text="", failures=(failure,))


def _report(reporter: Reporter, step: str, error: ServiceError, consequence: str | None = None) -> Failure:
    message = f"{error.service} failed: {error.reason}. {consequence or CONSEQUENCE[step]}"
    return Failure(step=step, message=reporter.report(message))


def _is_silence(text: str) -> bool:
    """No letter or digit: empty, or only punctuation such as "." or "。" (an ASR service hearing nothing)."""
    return not any(char.isalnum() for char in text)


def _is_short_transcript(primary_text: str) -> bool:
    return not _is_silence(primary_text) and len(primary_text.strip()) < SHORT_TRANSCRIPT_CHARS


def _polish_or_primary(settings: PipelineSettings, transcript: Transcript,
                       reporter: Reporter) -> tuple[str, Failure | None]:
    """The Polish output with its line breaks (paragraphs), or the primary text in one line when Polish fails."""
    try:
        return polish(settings.polishing, settings.system_prompt, transcript), None
    except ServiceError as exc:
        return _one_line(transcript.primary), _report(reporter, STEP_POLISH, exc)


def run(recording: Path, settings: PipelineSettings, config_root: ConfigRoot,
        reporter: Reporter | None = None, on_polishing: Callable[[], None] | None = None) -> PipelineResult:
    """Run the whole pipeline once, report each failure, and append the Training data row.

    `on_polishing` is called right before the Polish request (the daemon shows it in the tray).
    """
    reporter = reporter or _default_reporter(settings, config_root)
    recording = recording.resolve()
    wav_bytes = trim_leading_clipping(recording)
    if is_digital_silence(wav_bytes):
        return _no_signal(recording, settings, config_root, reporter)
    if not settings.polish_enabled:
        return _run_single_asr(recording, wav_bytes, settings, config_root, reporter)
    (primary_text, primary_error), (secondary_text, secondary_error) = transcribe_both(
        settings.primary, settings.secondary, wav_bytes)

    short = primary_text is not None and _is_short_transcript(primary_text)
    silence = primary_text is not None and _is_silence(primary_text)
    failures = []
    if primary_error is not None:
        failures.append(_report(reporter, STEP_PRIMARY_ASR, primary_error))
    if secondary_error is not None:
        consequence = None
        if short:
            consequence = SHORT_SECONDARY_CONSEQUENCE
        elif silence:
            consequence = SILENCE_SECONDARY_CONSEQUENCE
        failures.append(_report(reporter, STEP_SECONDARY_ASR, secondary_error, consequence))

    transcript = None
    final_text = ""
    if primary_text is not None:
        transcript = Transcript(primary=primary_text, secondary=secondary_text)
    if short:
        final_text = _one_line(primary_text)
    elif primary_text is not None and not silence:
        if on_polishing is not None:
            on_polishing()
        final_text, polish_failure = _polish_or_primary(settings, transcript, reporter)
        if polish_failure is not None:
            failures.append(polish_failure)

    result = PipelineResult(transcript=transcript, final_text=final_text, failures=tuple(failures))
    training_data.append_row(
        config_root.training_csv, recording, primary_text or "", secondary_text or "",
        final_text, "" if short or silence else settings.polishing.model, "+".join(result.failed_steps),
        polish=training_data.POLISH_SHORT if short else training_data.POLISH_ON,
    )
    return result
