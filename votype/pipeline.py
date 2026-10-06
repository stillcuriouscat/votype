"""The voice pipeline: Recording -> both ASR services in parallel -> Polish -> final text.

When the Phoneme service is on, the Recording goes to it at the same time as to the ASR services, and
its IPA phonemes go into the Polish request (R7); it is never asked with Polish off.

A long Recording is cut at pauses into pieces of at most audio.PIECE_MAX_S seconds, as long as the
ASR services take (R1 in docs/requirements.md); each piece goes to the ASR services, and the texts
are joined in order (the Phoneme service gets the same pieces, and its phonemes are joined the same
way). Only the audio is cut: the joined Transcript is polished in one request, whose
timeout grows with the text. A Recording no longer than one piece is sent as it is. Pieces exist
only in memory: the Training data keeps the whole Recording and one CSV row with the joined texts.

A Short Transcript (primary text under SHORT_TRANSCRIPT_CHARS characters) skips Polish: the
primary text is the final text. A primary text with no letter or digit is silence: no final text.
No code removes filler words: only Polish does (R2), so text typed without Polish is the ASR text.

With Polish off: Recording -> the single chosen ASR service -> Traditional-to-Simplified
conversion -> final text; the other ASR service and the Polishing endpoint are not called.

Service URLs and models arrive as parameters; this module never decides where they come from.

When the caller passes `type_text`, the final text is typed before the Training data row is written,
so the row holds how long each step took (training_data.StepTimes), typing included.

No other service is tried, and no step is retried except one: an ASR request for a piece of a long
Recording is retried PIECE_RETRIES times (user decision 2026-10-05, R1). Each failure is reported
once (notification + log) and the pipeline degrades as follows:
  - the Recording is digital silence (dead microphone): no final text, no service is called;
  - primary ASR fails: no final text, no Polish request;
  - secondary ASR fails: Polish the primary text alone (a Short Transcript: type it as is);
  - the Phoneme service fails: Polish without phonemes (a Short Transcript: type it as is);
  - Polish fails (including empty output): the final text is the primary text;
  - Polish off, the single ASR fails: no final text;
  - Polish off, the conversion is unavailable: the final text is the unconverted ASR text.
In a long Recording, a piece that still fails after its retries is reported once per step, naming
its time range, and the other pieces' text is typed; only when the primary (or, with Polish off,
the single) ASR service fails for every piece is nothing typed.
"""

import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from votype import chinese, config, training_data
from votype.asr import PHONEME_MODEL, PRIMARY_MODEL, SECONDARY_MODEL, AsrService, transcribe
from votype.audio import Piece, cut, is_digital_silence, trim_leading_clipping
from votype.config import ConfigRoot
from votype.http_client import ServiceError
from votype.polish import PolishingSettings, Transcript, default_system_prompt, long_polish_timeout_s, polish
from votype.reporting import Reporter
from votype.settings import PHONEME_SERVICE, PRIMARY_ASR, SECONDARY_ASR, SERVICE_NAMES, Settings

STEP_PRIMARY_ASR = "primary_asr"
STEP_SECONDARY_ASR = "secondary_asr"
STEP_PHONEMES = "phonemes"
STEP_POLISH = "polish"
STEP_SINGLE_ASR = "single_asr"
STEP_SIMPLIFY = "simplify"
STEP_NO_SIGNAL = "no_signal"
STEP_PRIMARY_ASR_PIECES = "primary_asr_pieces"  # the primary ASR failed for some pieces, not all
STEP_SINGLE_ASR_PIECES = "single_asr_pieces"  # Polish off: the single ASR failed for some pieces, not all
NO_OUTPUT_STEPS = (STEP_PRIMARY_ASR, STEP_SINGLE_ASR, STEP_NO_SIGNAL)
SHORT_TRANSCRIPT_CHARS = 15  # a primary text with fewer characters (len of the stripped text) is not polished
# One piece in flight per ASR service (both services at once): with ~5 minute pieces a second request
# in flight only doubles each request's time (measured 2026-10-05: SenseVoice 4 pieces in 50.1 s with
# 1 in flight, 47.7 s with 2, while its slowest request went from 15.7 s to 28.1 s).
ASR_REQUESTS_PER_SERVICE = 1
PIECE_RETRIES = 3  # an ASR request for a piece of a long Recording is retried this often (R1)
PIECE_RETRY_DELAYS_S = (1.0, 2.0, 4.0)  # before each retry: a crashed service restarts after 3 s (RestartSec)

CONSEQUENCE = {
    STEP_PRIMARY_ASR: "Nothing was typed.",
    STEP_SECONDARY_ASR: "Polishing the primary ASR text alone.",
    STEP_PHONEMES: "Polishing without phonemes.",
    STEP_POLISH: "Using the primary ASR text unpolished.",
    STEP_SINGLE_ASR: "Nothing was typed.",
    STEP_SIMPLIFY: "Typing the ASR text unconverted.",
    STEP_NO_SIGNAL: "Nothing was typed.",
    STEP_PRIMARY_ASR_PIECES: "Their text is missing; typing the other pieces.",
    STEP_SINGLE_ASR_PIECES: "Their text is missing; typing the other pieces.",
}
PIECES_CONSEQUENCE = {  # a step that failed for pieces of a long Recording (the others are in CONSEQUENCE)
    STEP_SECONDARY_ASR: "Polishing without the secondary ASR text of those pieces.",
    STEP_PHONEMES: "Polishing without the phonemes of those pieces.",
}
SHORT_SECONDARY_CONSEQUENCE = "Typing the short primary ASR text as is."
SILENCE_SECONDARY_CONSEQUENCE = "Nothing was typed (no speech in the primary ASR text)."
NO_SIGNAL_MESSAGE = ("Microphone delivered no signal: every sample of the Recording is zero. "
                     "Check that the microphone is switched on and connected.")


@dataclass(frozen=True)
class PipelineSettings:
    primary: AsrService
    secondary: AsrService | None  # None when the secondary ASR service is off
    polishing: PolishingSettings
    system_prompt: str
    polish_enabled: bool = True
    single_asr: str = PRIMARY_ASR  # which of primary/secondary is used alone when Polish is off
    phoneme: AsrService | None = None  # None when the Phoneme service is off

    @property
    def single(self) -> AsrService:
        return self.primary if self.single_asr == PRIMARY_ASR else self.secondary


def settings_from(user_settings: Settings, api_key_file: Path | str | None = None) -> PipelineSettings:
    """Pipeline settings for one Recording from the user settings (load them fresh per Recording).

    The API key comes from `api_key_file` when given (`--api-key-file`), else from the stored key file,
    and is read only when Polish is on. A key file that cannot be used makes every Polish attempt
    fail with the reason (the primary text is typed). The ASR timeouts apply to every ASR service and
    the Phoneme service; a timeout with no row stays None (the module default).
    """
    key_file = api_key_file or user_settings.api_key_file
    api_key, api_key_error = (config.read_api_key_for_polish(key_file) if user_settings.polish_enabled
                              else ("", ""))

    def asr_service(key: str, url: str, model: str) -> AsrService:
        return AsrService(SERVICE_NAMES[key], url, model, user_settings.asr_timeout_s,
                          user_settings.asr_timeout_s_per_audio_s)

    secondary = None
    if user_settings.secondary_asr_on:
        secondary = asr_service(SECONDARY_ASR, user_settings.secondary_asr, SECONDARY_MODEL)
    phoneme = None
    if user_settings.phoneme_service_on:
        phoneme = asr_service(PHONEME_SERVICE, user_settings.phoneme_service, PHONEME_MODEL)
    return PipelineSettings(
        primary=asr_service(PRIMARY_ASR, user_settings.primary_asr, PRIMARY_MODEL),
        secondary=secondary,
        polishing=PolishingSettings(user_settings.polishing_endpoint, user_settings.polishing_model, api_key,
                                    api_key_error, timeout_s=user_settings.polish_timeout_s,
                                    long_base_s=user_settings.long_polish_base_s,
                                    long_s_per_char=user_settings.long_polish_s_per_char),
        system_prompt=default_system_prompt(),
        polish_enabled=user_settings.polish_enabled,
        single_asr=user_settings.single_asr,
        phoneme=phoneme,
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


Outcome = tuple[str | None, ServiceError | None]  # (text, error) of one request


def _outcome(future: Future) -> Outcome:
    try:
        return future.result(), None
    except ServiceError as exc:
        return None, exc


def _without_silent_pieces(outcomes: list[Outcome], deciding: list[Outcome]) -> list[Outcome]:
    """In a long Recording, a piece whose `deciding` (primary or single ASR) text is silence adds no
    text: in a pause SenseVoice says "。" and Whisper may invent a sentence. A Recording of one piece
    is kept as it is: its silence is handled for the whole Recording."""
    if len(deciding) == 1:
        return outcomes
    return [("", None) if text is not None and _is_silence(text) else outcome
            for outcome, (text, _error) in zip(outcomes, deciding)]


def _transcribe_retrying(service: AsrService, wav_bytes: bytes) -> str:
    """A piece of a long Recording: retried PIECE_RETRIES times; the last failure is raised."""
    for delay_s in PIECE_RETRY_DELAYS_S[:PIECE_RETRIES]:
        try:
            return transcribe(service, wav_bytes)
        except ServiceError:
            time.sleep(delay_s)
    return transcribe(service, wav_bytes)


def _transcribe_unfiltered(service: AsrService, pieces: list[Piece]) -> list[Outcome]:
    """A Recording of one piece is sent once, as always; pieces of a long Recording are retried."""
    send = transcribe if len(pieces) == 1 else _transcribe_retrying
    with ThreadPoolExecutor(max_workers=ASR_REQUESTS_PER_SERVICE) as pool:
        futures = [pool.submit(send, service, piece.wav_bytes) for piece in pieces]
        return [_outcome(future) for future in futures]


def transcribe_all(service: AsrService, pieces: list[Piece]) -> list[Outcome]:
    """Send every piece to one ASR service, ASR_REQUESTS_PER_SERVICE at a time; (text, error) per piece.

    In a long Recording a silent piece adds no text.
    """
    outcomes = _transcribe_unfiltered(service, pieces)
    return _without_silent_pieces(outcomes, outcomes)


def _timed_transcribe(service: AsrService, pieces: list[Piece]) -> tuple[list[Outcome], float]:
    """Every piece through one service (unfiltered) and the seconds until it had answered every piece."""
    started = time.monotonic()
    return _transcribe_unfiltered(service, pieces), time.monotonic() - started


def _timed_transcribe_all(service: AsrService, pieces: list[Piece]) -> tuple[list[Outcome], float]:
    """transcribe_all and the seconds until the service had answered every piece."""
    outcomes, seconds = _timed_transcribe(service, pieces)
    return _without_silent_pieces(outcomes, outcomes), seconds


def _timed_transcribe_services(primary: AsrService, others: tuple[AsrService | None, ...],
                               pieces: list[Piece]) -> list[tuple[list[Outcome], float]]:
    """The primary and the other services all at once; (outcomes, seconds) for each, the primary first.

    In a long Recording a piece whose primary text is silence adds no text to any of them. A service
    that is off (None) yields (None, None) per piece in no time.
    """
    with ThreadPoolExecutor(max_workers=1 + len(others)) as pool:
        primary_run = pool.submit(_timed_transcribe, primary, pieces)
        other_runs = [None if service is None else pool.submit(_timed_transcribe, service, pieces)
                      for service in others]
    primary_outcomes, primary_s = primary_run.result()
    results = [(_without_silent_pieces(primary_outcomes, primary_outcomes), primary_s)]
    for run in other_runs:
        if run is None:
            results.append(([(None, None)] * len(pieces), 0.0))
        else:
            outcomes, seconds = run.result()
            results.append((_without_silent_pieces(outcomes, primary_outcomes), seconds))
    return results


def transcribe_both(primary: AsrService, secondary: AsrService | None,
                    pieces: list[Piece]) -> tuple[list[Outcome], list[Outcome]]:
    """Send every piece to both ASR services at once; return (text, error) per piece for each service.

    In a long Recording a piece whose primary text is silence adds no text to either.
    """
    (primary_outcomes, _), (secondary_outcomes, _) = _timed_transcribe_services(primary, (secondary,), pieces)
    return primary_outcomes, secondary_outcomes


def _default_reporter(settings: PipelineSettings, config_root: ConfigRoot) -> Reporter:
    return Reporter(config_root.error_log, secrets=(settings.polishing.api_key,))


def _save_training_row(reporter: Reporter, csv_path: Path, *row: str,
                       **columns: str | training_data.StepTimes) -> None:
    """Append the Training data row. A config root that cannot be written (full disk, permissions)
    is reported and never costs the user the text (decision 2026-10-05, 7a)."""
    try:
        training_data.append_row(csv_path, *row, **columns)
    except OSError as exc:
        reporter.report(f"Training data row not saved to {csv_path}: {exc.strerror or exc}.")


def _one_line(text: str) -> str:
    """Join the ASR service's per-segment lines (segment breaks are not paragraphs)."""
    return " ".join(line.strip() for line in text.splitlines() if line.strip())


def _type(type_text: Callable[[str], None] | None, final_text: str) -> float | None:
    """Type the final text if there is one; the seconds it took, or None when nothing was typed."""
    if type_text is None or not final_text:
        return None
    started = time.monotonic()
    type_text(final_text)
    return time.monotonic() - started


def join_texts(texts: list[str]) -> str:
    """Join the pieces' texts in order; a space only between two ASCII characters (English words)."""
    joined = ""
    for text in (text.strip() for text in texts):
        if joined and text and joined[-1].isascii() and text[0].isascii():
            joined += " "
        joined += text
    return joined


def _clock(seconds: float) -> str:
    minutes, secs = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def _simplified_or_unchanged(text: str, reporter: Reporter) -> tuple[str, Failure | None]:
    try:
        return chinese.to_simplified(text), None
    except chinese.ConversionUnavailable as exc:
        message = f"Traditional-to-Simplified conversion failed: {exc}. {CONSEQUENCE[STEP_SIMPLIFY]}"
        return text, Failure(step=STEP_SIMPLIFY, message=reporter.report(message))


def _run_single_asr(recording: Path, pieces: list[Piece], settings: PipelineSettings, config_root: ConfigRoot,
                    reporter: Reporter, type_text: Callable[[str], None] | None) -> PipelineResult:
    """Polish off: the chosen ASR service alone, converted to Simplified Chinese, no Polish request."""
    service = settings.single
    outcomes, asr_s = _timed_transcribe_all(service, pieces)
    nothing = _nothing_to_type(outcomes)
    failures = []
    failure = _report_pieces(reporter, STEP_SINGLE_ASR if nothing else STEP_SINGLE_ASR_PIECES, pieces, outcomes)
    if failure is not None:
        failures.append(failure)
    text = "" if nothing else join_texts(_texts(outcomes))
    final_text = ""
    if text.strip():
        final_text, simplify_failure = _simplified_or_unchanged(_one_line(text), reporter)
        if simplify_failure is not None:
            failures.append(simplify_failure)
    result = PipelineResult(transcript=None, final_text=final_text, failures=tuple(failures))
    is_primary = settings.single_asr == PRIMARY_ASR
    times = training_data.StepTimes(primary_asr=asr_s if is_primary else None,
                                    secondary_asr=None if is_primary else asr_s,
                                    typing=_type(type_text, final_text))
    _save_training_row(
        reporter, config_root.training_csv, recording, text if is_primary else "", "" if is_primary else text,
        final_text, "", "+".join(result.failed_steps),
        polish=training_data.POLISH_OFF, asr_service=service.base_url, asr_model=service.model, times=times,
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
    _save_training_row(reporter, config_root.training_csv, recording, "", "", "", polishing_model, STEP_NO_SIGNAL,
                       polish=polish_state)
    return PipelineResult(transcript=None, final_text="", failures=(failure,))


def _report(reporter: Reporter, step: str, error: ServiceError, consequence: str | None = None) -> Failure:
    message = f"{error.service} failed: {error.reason}. {consequence or CONSEQUENCE[step]}"
    return Failure(step=step, message=reporter.report(message))


def _failed_spans(pieces: list[Piece], failed: list[Piece]) -> str:
    """The failed pieces' time ranges, adjacent pieces merged into one range."""
    if len(failed) == len(pieces):
        return "all pieces"
    ranges: list[list[float]] = []
    for piece in failed:
        if ranges and ranges[-1][1] == piece.start_s:
            ranges[-1][1] = piece.end_s
        else:
            ranges.append([piece.start_s, piece.end_s])
    return ", ".join(f"{_clock(start)}-{_clock(end)}" for start, end in ranges)


def _report_pieces(reporter: Reporter, step: str, pieces: list[Piece], outcomes: list[Outcome],
                   consequence: str | None = None) -> Failure | None:
    """Report once for the step the pieces it failed for, grouped by reason; None if it failed for none.

    A Recording of one piece is reported exactly like a failed request.
    """
    failed = [(piece, error) for piece, (_text, error) in zip(pieces, outcomes) if error is not None]
    if not failed:
        return None
    if len(pieces) == 1:
        return _report(reporter, step, failed[0][1], consequence)
    by_reason: dict[str, list[Piece]] = {}
    for piece, error in failed:
        by_reason.setdefault(error.reason, []).append(piece)
    reasons = "; ".join(f"{reason} ({_failed_spans(pieces, spans)})" for reason, spans in by_reason.items())
    if consequence is None and len(failed) < len(pieces):
        consequence = PIECES_CONSEQUENCE.get(step)
    message = (f"{failed[0][1].service} failed for {len(failed)} of {len(pieces)} pieces "
               f"(each tried {PIECE_RETRIES + 1} times): {reasons}. {consequence or CONSEQUENCE[step]}")
    return Failure(step=step, message=reporter.report(message))


def _texts(outcomes: list[Outcome]) -> list[str]:
    return [text for text, _error in outcomes if text is not None]


def _nothing_to_type(asr_outcomes: list[Outcome]) -> bool:
    """Whether the primary (or single) ASR service failed for every piece (R1: otherwise the other
    pieces' text is typed)."""
    return all(error is not None for _text, error in asr_outcomes)


def _is_silence(text: str) -> bool:
    """No letter or digit: empty, or only punctuation such as "." or "。" (an ASR service hearing nothing)."""
    return not any(char.isalnum() for char in text)


def _is_short_transcript(primary_text: str) -> bool:
    return not _is_silence(primary_text) and len(primary_text.strip()) < SHORT_TRANSCRIPT_CHARS


def _polish_or_primary(settings: PipelineSettings, transcript: Transcript,
                       timeout_s: float | None) -> tuple[str, ServiceError | None]:
    """(the Polish output with its line breaks (paragraphs), None), or (the primary text in one line,
    error) when Polish failed."""
    try:
        return polish(settings.polishing, settings.system_prompt, transcript, timeout_s), None
    except ServiceError as exc:
        return _one_line(transcript.primary), exc


def run(recording: Path, settings: PipelineSettings, config_root: ConfigRoot,
        reporter: Reporter | None = None, on_polishing: Callable[[], None] | None = None,
        type_text: Callable[[str], None] | None = None) -> PipelineResult:
    """Run the whole pipeline once, report each failure, type the final text, and append the Training data row.

    `on_polishing` is called right before the Polish request (the daemon shows it in the tray).
    `type_text` types a non-empty final text; it reports its own failures.
    """
    reporter = reporter or _default_reporter(settings, config_root)
    recording = recording.resolve()
    wav_bytes = trim_leading_clipping(recording)
    if is_digital_silence(wav_bytes):
        return _no_signal(recording, settings, config_root, reporter)
    pieces = cut(wav_bytes)
    if not settings.polish_enabled:
        return _run_single_asr(recording, pieces, settings, config_root, reporter, type_text)
    (primary, primary_s), (secondary, secondary_s), (phonemes, _) = _timed_transcribe_services(
        settings.primary, (settings.secondary, settings.phoneme), pieces)
    nothing = _nothing_to_type(primary)
    primary_text = None if nothing else join_texts(_texts(primary))
    secondary_failed = all(error is not None for _text, error in secondary)
    secondary_text = None if settings.secondary is None or secondary_failed else join_texts(_texts(secondary))
    phoneme_text = join_texts(_texts(phonemes)) or None  # None: off, failed for every piece, or heard nothing

    short = primary_text is not None and _is_short_transcript(primary_text)
    silence = primary_text is not None and _is_silence(primary_text)
    unpolished_consequence = None
    if short:
        unpolished_consequence = SHORT_SECONDARY_CONSEQUENCE
    elif silence:
        unpolished_consequence = SILENCE_SECONDARY_CONSEQUENCE
    reported = (
        _report_pieces(reporter, STEP_PRIMARY_ASR if nothing else STEP_PRIMARY_ASR_PIECES, pieces, primary),
        _report_pieces(reporter, STEP_SECONDARY_ASR, pieces, secondary, unpolished_consequence),
        _report_pieces(reporter, STEP_PHONEMES, pieces, phonemes, unpolished_consequence),
    )
    failures = [failure for failure in reported if failure is not None]

    transcript = None
    final_text = ""
    polish_s = None
    if primary_text is not None:
        transcript = Transcript(primary=primary_text, secondary=secondary_text, phonemes=phoneme_text)
    if short:
        final_text = _one_line(primary_text)
    elif primary_text is not None and not silence:
        if on_polishing is not None:
            on_polishing()
        timeout_s = None  # a Recording of one piece: the normal Polish timeout
        if len(pieces) > 1:
            timeout_s = long_polish_timeout_s(transcript, settings.polishing.long_base_s,
                                              settings.polishing.long_s_per_char)
        started = time.monotonic()
        final_text, polish_error = _polish_or_primary(settings, transcript, timeout_s)
        polish_s = time.monotonic() - started
        if polish_error is not None:
            failures.append(_report(reporter, STEP_POLISH, polish_error))

    result = PipelineResult(transcript=transcript, final_text=final_text, failures=tuple(failures))
    times = training_data.StepTimes(primary_asr=primary_s, secondary_asr=secondary_s, polish=polish_s,
                                    typing=_type(type_text, final_text))
    _save_training_row(
        reporter, config_root.training_csv, recording, primary_text or "", secondary_text or "",
        final_text, "" if short or silence else settings.polishing.model, "+".join(result.failed_steps),
        polish=training_data.POLISH_SHORT if short else training_data.POLISH_ON, times=times,
    )
    return result
