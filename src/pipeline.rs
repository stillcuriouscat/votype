//! The voice pipeline (votype/pipeline.py): Recording -> both ASR services in parallel -> Polish -> final text.
//!
//! When the Phoneme service is on, the Recording goes to it at the same time as to the ASR services, and its IPA
//! phonemes go into the Polish request (R7); it is never asked with Polish off.
//!
//! A long Recording is cut at pauses into pieces of at most audio::PIECE_MAX_S seconds (R1); each piece goes to the
//! ASR services, one at a time per service, and the texts are joined in order. Only the audio is cut: the joined
//! Transcript is polished in one request, whose timeout grows with the text. An ASR request for a piece of a long
//! Recording is retried PIECE_RETRIES times; nothing else is retried.
//!
//! A Short Transcript (primary text under SHORT_TRANSCRIPT_CHARS code points) skips Polish; a primary text with no
//! letter or digit is silence: no final text. With Polish off: the single chosen ASR service -> Traditional-to-
//! Simplified conversion -> final text. Each failure is reported once (notification + log), and the pipeline
//! degrades exactly as the Python module's docstring lists.

use std::time::{Duration, Instant};

use crate::asr::{self, AsrService};
use crate::audio::{self, Piece};
use crate::chinese::{self, ConvertError};
use crate::config::{self, ConfigRoot};
use crate::error::{Error, ServiceError};
use crate::polish::{self, PolishingSettings, Transcript};
use crate::py::{self, OsError};
use crate::py_unicode::ALNUM;
use crate::reporting::{self, Reporter};
use crate::settings::{self, Settings};
use crate::training_data::{self, Row, StepTimes};

const STEP_PRIMARY_ASR: &str = "primary_asr";
const STEP_SECONDARY_ASR: &str = "secondary_asr";
const STEP_PHONEMES: &str = "phonemes";
const STEP_POLISH: &str = "polish";
const STEP_SINGLE_ASR: &str = "single_asr";
const STEP_SIMPLIFY: &str = "simplify";
const STEP_NO_SIGNAL: &str = "no_signal";
/// The primary ASR failed for some pieces, not all.
const STEP_PRIMARY_ASR_PIECES: &str = "primary_asr_pieces";
/// Polish off: the single ASR failed for some pieces, not all.
const STEP_SINGLE_ASR_PIECES: &str = "single_asr_pieces";
const NO_OUTPUT_STEPS: [&str; 3] = [STEP_PRIMARY_ASR, STEP_SINGLE_ASR, STEP_NO_SIGNAL];
/// A primary text with fewer characters (len() of the stripped text: code points) is not polished.
const SHORT_TRANSCRIPT_CHARS: usize = 15;
/// An ASR request for a piece of a long Recording is retried this often (R1).
const PIECE_RETRIES: usize = 3;
/// Before each retry: a crashed service restarts after 3 s (RestartSec).
const PIECE_RETRY_DELAYS_S: [f64; 3] = [1.0, 2.0, 4.0];

fn consequence(step: &str) -> &'static str {
    match step {
        STEP_PRIMARY_ASR | STEP_SINGLE_ASR | STEP_NO_SIGNAL => "Nothing was typed.",
        STEP_SECONDARY_ASR => "Polishing the primary ASR text alone.",
        STEP_PHONEMES => "Polishing without phonemes.",
        STEP_POLISH => "Using the primary ASR text unpolished.",
        STEP_SIMPLIFY => "Typing the ASR text unconverted.",
        STEP_PRIMARY_ASR_PIECES | STEP_SINGLE_ASR_PIECES => "Their text is missing; typing the other pieces.",
        _ => unreachable!("not a step: {step}"),
    }
}

/// A step that failed for some pieces of a long Recording (the others are in `consequence`).
fn pieces_consequence(step: &str) -> Option<&'static str> {
    match step {
        STEP_SECONDARY_ASR => Some("Polishing without the secondary ASR text of those pieces."),
        STEP_PHONEMES => Some("Polishing without the phonemes of those pieces."),
        _ => None,
    }
}

const SHORT_SECONDARY_CONSEQUENCE: &str = "Typing the short primary ASR text as is.";
const SILENCE_SECONDARY_CONSEQUENCE: &str = "Nothing was typed (no speech in the primary ASR text).";
const NO_SIGNAL_MESSAGE: &str = "Microphone delivered no signal: every sample of the Recording is zero. \
                                 Check that the microphone is switched on and connected.";

pub struct PipelineSettings {
    pub primary: AsrService,
    /// None when the secondary ASR service is off.
    pub secondary: Option<AsrService>,
    pub polishing: PolishingSettings,
    pub system_prompt: String,
    pub polish_enabled: bool,
    /// Which of primary/secondary is used alone when Polish is off.
    pub single_asr: String,
    /// None when the Phoneme service is off.
    pub phoneme: Option<AsrService>,
}

impl PipelineSettings {
    /// The service used alone when Polish is off: the secondary one (None when it is off) unless primary is chosen.
    fn single(&self) -> Option<&AsrService> {
        if self.single_asr == settings::PRIMARY_ASR { Some(&self.primary) } else { self.secondary.as_ref() }
    }
}

/// Pipeline settings for one Recording from the user settings (load them fresh per Recording).
///
/// The API key comes from the stored key file and is read only when Polish is on. A key file that cannot be used
/// makes every Polish attempt fail with the reason (the primary text is typed). The ASR timeouts apply to every
/// ASR service and the Phoneme service; a timeout with no row stays None (the module default).
pub fn settings_from(user: &Settings) -> Result<PipelineSettings, Error> {
    let (api_key, api_key_error) = if user.polish_enabled {
        config::read_api_key_for_polish(&user.api_key_file)?
    } else {
        (String::new(), String::new())
    };
    let [asr_timeout_s, asr_timeout_s_per_audio_s, polish_timeout_s, long_base_s, long_s_per_char] = user.timeouts;
    let asr_service = |key: &str, url: &str, model: &str| AsrService {
        name: settings::service_name(key).to_string(),
        base_url: url.to_string(),
        model: model.to_string(),
        timeout_s: asr_timeout_s,
        timeout_s_per_audio_s: asr_timeout_s_per_audio_s,
    };
    let secondary = user
        .secondary_asr_on
        .then(|| asr_service(settings::SECONDARY_ASR, &user.secondary_asr, asr::SECONDARY_MODEL));
    let phoneme = user
        .phoneme_service_on
        .then(|| asr_service(settings::PHONEME_SERVICE, &user.phoneme_service, asr::PHONEME_MODEL));
    Ok(PipelineSettings {
        primary: asr_service(settings::PRIMARY_ASR, &user.primary_asr, asr::PRIMARY_MODEL),
        secondary,
        polishing: PolishingSettings {
            endpoint: user.polishing_endpoint.clone(),
            model: user.polishing_model.clone(),
            api_key,
            api_key_error,
            timeout_s: polish_timeout_s,
            long_base_s,
            long_s_per_char,
        },
        system_prompt: polish::default_system_prompt()?,
        polish_enabled: user.polish_enabled,
        single_asr: user.single_asr.clone(),
        phoneme,
    })
}

pub struct Failure {
    pub step: &'static str,
    /// The text that was reported (secrets redacted).
    pub message: String,
}

pub struct PipelineResult {
    /// Empty when there is nothing to type.
    pub final_text: String,
    pub failures: Vec<Failure>,
}

impl PipelineResult {
    fn failed_steps(&self) -> String {
        self.failures.iter().map(|failure| failure.step).collect::<Vec<_>>().join("+")
    }

    pub fn has_output(&self) -> bool {
        !self.failures.iter().any(|failure| NO_OUTPUT_STEPS.contains(&failure.step))
    }
}

/// What one service gave for one piece: Python's (text, error) pair.
#[derive(Clone)]
enum Outcome {
    Text(String),
    Failed(ServiceError),
    /// (None, None): the service is off.
    Off,
}

impl Outcome {
    fn text(&self) -> Option<&str> {
        match self {
            Outcome::Text(text) => Some(text),
            _ => None,
        }
    }

    fn error(&self) -> Option<&ServiceError> {
        match self {
            Outcome::Failed(err) => Some(err),
            _ => None,
        }
    }
}

/// str.isalnum() for one character.
fn is_alnum(ch: char) -> bool {
    let cp = ch as u32;
    ALNUM.binary_search_by(|&(lo, hi)| {
        if hi < cp {
            std::cmp::Ordering::Less
        } else if lo > cp {
            std::cmp::Ordering::Greater
        } else {
            std::cmp::Ordering::Equal
        }
    }).is_ok()
}

/// No letter or digit: empty, or only punctuation such as "." or "。" (an ASR service hearing nothing).
fn is_silence(text: &str) -> bool {
    !text.chars().any(is_alnum)
}

fn is_short_transcript(primary_text: &str) -> bool {
    !is_silence(primary_text) && py::strip(primary_text).chars().count() < SHORT_TRANSCRIPT_CHARS
}

/// In a long Recording, a piece whose `deciding` (primary or single ASR) text is silence adds no text: in a pause
/// SenseVoice says "。" and Whisper may invent a sentence. A Recording of one piece is kept as it is.
fn without_silent_pieces(outcomes: Vec<Outcome>, deciding: &[Outcome]) -> Vec<Outcome> {
    if deciding.len() == 1 {
        return outcomes;
    }
    outcomes
        .into_iter()
        .zip(deciding)
        .map(|(outcome, decider)| match decider.text() {
            Some(text) if is_silence(text) => Outcome::Text(String::new()),
            _ => outcome,
        })
        .collect()
}

/// A piece of a long Recording: retried PIECE_RETRIES times; the last failure is returned.
fn transcribe_retrying(service: &AsrService, wav: &[u8]) -> Result<String, Error> {
    for delay_s in &PIECE_RETRY_DELAYS_S[..PIECE_RETRIES] {
        match asr::transcribe(service, wav) {
            Err(Error::Service(_)) => std::thread::sleep(Duration::from_secs_f64(*delay_s)),
            other => return other,
        }
    }
    asr::transcribe(service, wav)
}

/// Every piece through one service, one request at a time (ASR_REQUESTS_PER_SERVICE = 1), and the seconds until
/// it had answered every piece. A Recording of one piece is sent once; pieces of a long Recording are retried.
/// Every piece is sent even after one failed in a way Python does not catch; that failure is then returned.
fn timed_transcribe(service: &AsrService, pieces: &[Piece]) -> (Result<Vec<Outcome>, Error>, f64) {
    let started = Instant::now();
    let send = if pieces.len() == 1 { asr::transcribe } else { transcribe_retrying };
    let results: Vec<Result<String, Error>> = pieces.iter().map(|piece| send(service, &piece.wav_bytes)).collect();
    let seconds = started.elapsed().as_secs_f64();
    let mut outcomes = Vec::new();
    for result in results {
        outcomes.push(match result {
            Ok(text) => Outcome::Text(text),
            Err(Error::Service(err)) => Outcome::Failed(err),
            Err(other) => return (Err(other), seconds),
        });
    }
    (Ok(outcomes), seconds)
}

/// The single ASR service when it is off (None): Python calls transcribe(None, ...) and fails on `service.model`.
fn missing_service() -> Error {
    Error::unexpected("AttributeError", "'NoneType' object has no attribute 'model'")
}

/// The primary and the other services all at once; (outcomes, seconds) for each, the primary first.
///
/// In a long Recording a piece whose primary text is silence adds no text to any of them. A service that is off
/// (None) yields Off per piece in no time.
fn timed_transcribe_services(primary: &AsrService, others: [Option<&AsrService>; 2], pieces: &[Piece])
                             -> Result<Vec<(Vec<Outcome>, f64)>, Error> {
    let (primary_run, other_runs) = std::thread::scope(|scope| {
        let primary_run = scope.spawn(|| timed_transcribe(primary, pieces));
        let other_runs: Vec<_> = others
            .iter()
            .map(|service| service.map(|service| scope.spawn(move || timed_transcribe(service, pieces))))
            .collect();
        let join = |handle: std::thread::ScopedJoinHandle<'_, _>| handle.join().expect("an ASR thread panicked");
        (join(primary_run), other_runs.into_iter().map(|run| run.map(join)).collect::<Vec<_>>())
    });
    let (primary_outcomes, primary_s) = (primary_run.0?, primary_run.1);
    let mut results = vec![(without_silent_pieces(primary_outcomes.clone(), &primary_outcomes), primary_s)];
    for run in other_runs {
        match run {
            None => results.push((vec![Outcome::Off; pieces.len()], 0.0)),
            Some((outcomes, seconds)) => results.push((without_silent_pieces(outcomes?, &primary_outcomes), seconds)),
        }
    }
    Ok(results)
}

fn texts(outcomes: &[Outcome]) -> Vec<&str> {
    outcomes.iter().filter_map(Outcome::text).collect()
}

/// Whether the primary (or single) ASR service failed for every piece (R1: otherwise the other pieces' text is
/// typed).
fn nothing_to_type(outcomes: &[Outcome]) -> bool {
    outcomes.iter().all(|outcome| outcome.error().is_some())
}

/// Join the pieces' texts in order; a space only between two ASCII characters (English words).
fn join_texts(texts: &[&str]) -> String {
    let mut joined = String::new();
    for text in texts.iter().map(|text| py::strip(text)) {
        let ascii_seam = joined.chars().next_back().is_some_and(|c| c.is_ascii())
            && text.chars().next().is_some_and(|c| c.is_ascii());
        if ascii_seam {
            joined.push(' ');
        }
        joined.push_str(text);
    }
    joined
}

/// str.splitlines(): the line boundaries Python knows ("\r\n" is one).
fn splitlines(text: &str) -> Vec<&str> {
    let is_break = |c: char| matches!(c, '\n' | '\r' | '\u{b}' | '\u{c}' | '\u{1c}' | '\u{1d}' | '\u{1e}' | '\u{85}'
        | '\u{2028}' | '\u{2029}');
    let mut lines = Vec::new();
    let mut rest = text;
    while let Some(at) = rest.find(is_break) {
        lines.push(&rest[..at]);
        let after = &rest[at..];
        let skip = if after.starts_with("\r\n") { 2 } else { after.chars().next().map_or(1, char::len_utf8) };
        rest = &after[skip..];
    }
    if !rest.is_empty() {
        lines.push(rest);
    }
    lines
}

/// Join the ASR service's per-segment lines (segment breaks are not paragraphs).
fn one_line(text: &str) -> String {
    splitlines(text).into_iter().map(py::strip).filter(|line| !line.is_empty()).collect::<Vec<_>>().join(" ")
}

fn clock(seconds: f64) -> String {
    let total = seconds as u64;
    let (minutes, secs) = (total / 60, total % 60);
    let (hours, minutes) = (minutes / 60, minutes % 60);
    if hours > 0 { format!("{hours}:{minutes:02}:{secs:02}") } else { format!("{minutes}:{secs:02}") }
}

/// The failed pieces' time ranges, adjacent pieces merged into one range.
fn failed_spans(pieces: &[Piece], failed: &[&Piece]) -> String {
    if failed.len() == pieces.len() {
        return "all pieces".to_string();
    }
    let mut ranges: Vec<(f64, f64)> = Vec::new();
    for piece in failed {
        match ranges.last_mut() {
            Some(last) if last.1 == piece.start_s => last.1 = piece.end_s,
            _ => ranges.push((piece.start_s, piece.end_s)),
        }
    }
    ranges.iter().map(|(start, end)| format!("{}-{}", clock(*start), clock(*end))).collect::<Vec<_>>().join(", ")
}

fn report(reporter: &Reporter, step: &'static str, error: &ServiceError, consequence_text: Option<&str>) -> Failure {
    let message = format!("{} failed: {}. {}", error.service, error.reason,
                          consequence_text.unwrap_or_else(|| consequence(step)));
    Failure { step, message: reporter.report(&message) }
}

/// Report once for the step the pieces it failed for, grouped by reason; None if it failed for none. A Recording
/// of one piece is reported exactly like a failed request.
fn report_pieces(reporter: &Reporter, step: &'static str, pieces: &[Piece], outcomes: &[Outcome],
                 consequence_text: Option<&str>) -> Option<Failure> {
    let failed: Vec<(&Piece, &ServiceError)> =
        pieces.iter().zip(outcomes).filter_map(|(piece, outcome)| Some((piece, outcome.error()?))).collect();
    if failed.is_empty() {
        return None;
    }
    if pieces.len() == 1 {
        return Some(report(reporter, step, failed[0].1, consequence_text));
    }
    let mut by_reason: Vec<(&str, Vec<&Piece>)> = Vec::new();
    for (piece, error) in &failed {
        match by_reason.iter_mut().find(|(reason, _)| *reason == error.reason) {
            Some((_, spans)) => spans.push(piece),
            None => by_reason.push((&error.reason, vec![piece])),
        }
    }
    let reasons = by_reason
        .iter()
        .map(|(reason, spans)| format!("{reason} ({})", failed_spans(pieces, spans)))
        .collect::<Vec<_>>()
        .join("; ");
    let mut consequence_text = consequence_text;
    if consequence_text.is_none() && failed.len() < pieces.len() {
        consequence_text = pieces_consequence(step);
    }
    let message = format!(
        "{} failed for {} of {} pieces (each tried {} times): {reasons}. {}",
        failed[0].1.service,
        failed.len(),
        pieces.len(),
        PIECE_RETRIES + 1,
        consequence_text.unwrap_or_else(|| consequence(step))
    );
    Some(Failure { step, message: reporter.report(&message) })
}

/// Append the Training data row. A config root that cannot be written (full disk, permissions) is reported and
/// never costs the user the text (decision 2026-10-05, 7a).
fn save_training_row(reporter: &Reporter, csv_path: &str, row: &Row) {
    if let Err(err) = training_data::append_row(csv_path, row) {
        reporter.report(&format!("Training data row not saved to {csv_path}: {}.", reporting::strerror_or_text(&err)));
    }
}

fn simplified_or_unchanged(text: String, reporter: &Reporter) -> Result<(String, Option<Failure>), Error> {
    match chinese::to_simplified(&text) {
        Ok(simplified) => Ok((simplified, None)),
        Err(ConvertError::Unavailable(reason)) => {
            let message = format!("Traditional-to-Simplified conversion failed: {reason}. {}", consequence(STEP_SIMPLIFY));
            Ok((text, Some(Failure { step: STEP_SIMPLIFY, message: reporter.report(&message) })))
        }
        Err(ConvertError::Other(err)) => Err(err),
    }
}

/// The daemon's typing step: types a non-empty final text and reports its own failures (an Err is a failure
/// Python does not catch there).
pub type TypeText<'a> = &'a mut dyn FnMut(&str) -> Result<(), Error>;

/// Type the final text if there is one; the seconds it took, or None when nothing was typed.
fn type_final(type_text: &mut Option<TypeText>, final_text: &str) -> Result<Option<f64>, Error> {
    let Some(type_text) = type_text else { return Ok(None) };
    if final_text.is_empty() {
        return Ok(None);
    }
    let started = Instant::now();
    type_text(final_text)?;
    Ok(Some(started.elapsed().as_secs_f64()))
}

/// Polish off: the chosen ASR service alone, converted to Simplified Chinese, no Polish request.
fn run_single_asr(recording: &str, pieces: &[Piece], settings: &PipelineSettings, root: &ConfigRoot,
                  reporter: &Reporter, mut type_text: Option<TypeText>) -> Result<PipelineResult, Error> {
    let service = settings.single().ok_or_else(missing_service)?;
    let (outcomes, asr_s) = timed_transcribe(service, pieces);
    let outcomes = outcomes?;
    let outcomes = without_silent_pieces(outcomes.clone(), &outcomes);
    let nothing = nothing_to_type(&outcomes);
    let mut failures = Vec::new();
    let step = if nothing { STEP_SINGLE_ASR } else { STEP_SINGLE_ASR_PIECES };
    failures.extend(report_pieces(reporter, step, pieces, &outcomes, None));
    let text = if nothing { String::new() } else { join_texts(&texts(&outcomes)) };
    let mut final_text = String::new();
    if !py::strip(&text).is_empty() {
        let (converted, failure) = simplified_or_unchanged(one_line(&text), reporter)?;
        final_text = converted;
        failures.extend(failure);
    }
    let result = PipelineResult { final_text, failures };
    let is_primary = settings.single_asr == settings::PRIMARY_ASR;
    let times = StepTimes {
        primary_asr: is_primary.then_some(asr_s),
        secondary_asr: (!is_primary).then_some(asr_s),
        typing: type_final(&mut type_text, &result.final_text)?,
        ..StepTimes::default()
    };
    let failed_steps = result.failed_steps();
    save_training_row(reporter, &root.training_csv(), &Row {
        recording,
        primary: if is_primary { &text } else { "" },
        secondary: if is_primary { "" } else { &text },
        polished: &result.final_text,
        polishing_model: "",
        failed_step: &failed_steps,
        polish: training_data::POLISH_OFF,
        asr_service: &service.base_url,
        asr_model: &service.model,
        times,
    });
    Ok(result)
}

/// Dead microphone: report it once and call no service (there is nothing to transcribe).
fn no_signal(recording: &str, settings: &PipelineSettings, root: &ConfigRoot, reporter: &Reporter) -> PipelineResult {
    let message = reporter.report(&format!("{NO_SIGNAL_MESSAGE} {}", consequence(STEP_NO_SIGNAL)));
    let (polishing_model, polish_state) = if settings.polish_enabled {
        (settings.polishing.model.as_str(), training_data::POLISH_ON)
    } else {
        ("", training_data::POLISH_OFF)
    };
    save_training_row(reporter, &root.training_csv(), &Row {
        recording,
        primary: "",
        secondary: "",
        polished: "",
        polishing_model,
        failed_step: STEP_NO_SIGNAL,
        polish: polish_state,
        asr_service: "",
        asr_model: "",
        times: StepTimes::default(),
    });
    PipelineResult { final_text: String::new(), failures: vec![Failure { step: STEP_NO_SIGNAL, message }] }
}

/// Path(recording).resolve(): absolute, symlinks resolved.
fn resolve(recording: &str) -> Result<String, Error> {
    py::realpath(&py::path_str(recording)).map_err(|err: OsError| Error::Os(err))
}

/// Run the whole pipeline once, report each failure and append the Training data row (votype transcribe has no
/// typing step).
pub fn run(recording: &str, settings: &PipelineSettings, root: &ConfigRoot) -> Result<PipelineResult, Error> {
    let reporter =
        Reporter { log_path: root.error_log(), secrets: vec![settings.polishing.api_key.clone()], notifier: None };
    run_with(recording, settings, root, &reporter, None, None)
}

/// Run the whole pipeline once, report each failure, type the final text, and append the Training data row.
///
/// `on_polishing` is called right before the Polish request (the daemon shows it in the tray). `type_text` types a
/// non-empty final text; it reports its own failures.
pub fn run_with(recording: &str, settings: &PipelineSettings, root: &ConfigRoot, reporter: &Reporter,
                on_polishing: Option<&dyn Fn()>, mut type_text: Option<TypeText>) -> Result<PipelineResult, Error> {
    let recording = resolve(recording)?;
    let wav_bytes = audio::trim_leading_clipping(&recording)?;
    if audio::is_digital_silence(&wav_bytes)? {
        return Ok(no_signal(&recording, settings, root, reporter));
    }
    let pieces = audio::cut(&wav_bytes)?;
    if !settings.polish_enabled {
        return run_single_asr(&recording, &pieces, settings, root, reporter, type_text);
    }
    let mut runs = timed_transcribe_services(
        &settings.primary, [settings.secondary.as_ref(), settings.phoneme.as_ref()], &pieces)?.into_iter();
    let (primary, primary_s) = runs.next().expect("primary");
    let (secondary, secondary_s) = runs.next().expect("secondary");
    let (phonemes, _) = runs.next().expect("phonemes");
    let nothing = nothing_to_type(&primary);
    let primary_text = (!nothing).then(|| join_texts(&texts(&primary)));
    let secondary_failed = secondary.iter().all(|outcome| outcome.error().is_some());
    let secondary_text = (settings.secondary.is_some() && !secondary_failed).then(|| join_texts(&texts(&secondary)));
    let phoneme_text = Some(join_texts(&texts(&phonemes))).filter(|text| !text.is_empty());

    let short = primary_text.as_deref().is_some_and(is_short_transcript);
    let silence = primary_text.as_deref().is_some_and(is_silence);
    let unpolished_consequence = if short {
        Some(SHORT_SECONDARY_CONSEQUENCE)
    } else if silence {
        Some(SILENCE_SECONDARY_CONSEQUENCE)
    } else {
        None
    };
    let primary_step = if nothing { STEP_PRIMARY_ASR } else { STEP_PRIMARY_ASR_PIECES };
    let mut failures: Vec<Failure> = [
        report_pieces(reporter, primary_step, &pieces, &primary, None),
        report_pieces(reporter, STEP_SECONDARY_ASR, &pieces, &secondary, unpolished_consequence),
        report_pieces(reporter, STEP_PHONEMES, &pieces, &phonemes, unpolished_consequence),
    ]
    .into_iter()
    .flatten()
    .collect();

    let mut final_text = String::new();
    let mut polish_s = None;
    if let Some(primary_text) = &primary_text {
        if short {
            final_text = one_line(primary_text);
        } else if !silence {
            let transcript = Transcript {
                primary: primary_text.clone(),
                secondary: secondary_text.clone(),
                phonemes: phoneme_text,
            };
            if let Some(on_polishing) = on_polishing {
                on_polishing();
            }
            let timeout_s = (pieces.len() > 1).then(|| {
                polish::long_polish_timeout_s(&transcript, settings.polishing.long_base_s,
                                              settings.polishing.long_s_per_char)
            });
            let started = Instant::now();
            let polished = polish::polish(&settings.polishing, &settings.system_prompt, &transcript, timeout_s);
            polish_s = Some(started.elapsed().as_secs_f64());
            match polished {
                Ok(output) => final_text = output,
                Err(Error::Service(err)) => {
                    final_text = one_line(primary_text);
                    failures.push(report(reporter, STEP_POLISH, &err, None));
                }
                Err(other) => return Err(other),
            }
        }
    }

    let result = PipelineResult { final_text, failures };
    let times = StepTimes {
        primary_asr: Some(primary_s),
        secondary_asr: Some(secondary_s),
        polish: polish_s,
        typing: type_final(&mut type_text, &result.final_text)?,
    };
    let failed_steps = result.failed_steps();
    save_training_row(reporter, &root.training_csv(), &Row {
        recording: &recording,
        primary: primary_text.as_deref().unwrap_or(""),
        secondary: secondary_text.as_deref().unwrap_or(""),
        polished: &result.final_text,
        polishing_model: if short || silence { "" } else { &settings.polishing.model },
        failed_step: &failed_steps,
        polish: if short { training_data::POLISH_SHORT } else { training_data::POLISH_ON },
        asr_service: "",
        asr_model: "",
        times,
    });
    Ok(result)
}
