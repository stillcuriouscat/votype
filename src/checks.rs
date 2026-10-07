//! Service checks run before any change to Settings is saved (votype/checks.py).
//!
//! Each check is one real request, never retried: an ASR service or the Phoneme service gets the bundled 1 s
//! silent 16 kHz WAV; the Polishing endpoint must list the chosen model on GET /models (no quota spent).
//! `save_checked` is the only way the change paths store Settings: every service that is on must pass.

use crate::asr::{self, AsrService};
use crate::config::{self, ConfigRoot};
use crate::error::{Error, ServiceError};
use crate::py;
use crate::settings::{self, Settings};

/// votype/resources/silence-1s.wav, the Python package's own file (built in, not copied).
const SILENT_WAV: &[u8] = include_bytes!("../votype/resources/silence-1s.wav");
const REDACTED: &str = "[redacted]";

fn model(service: &str) -> &'static str {
    match service {
        settings::PRIMARY_ASR => asr::PRIMARY_MODEL,
        settings::SECONDARY_ASR => asr::SECONDARY_MODEL,
        _ => asr::PHONEME_MODEL,
    }
}

/// An ASR service or the Phoneme service: transcribe 1 s of silence.
pub fn check_transcription(service: &str, url: &str) -> Result<(), Error> {
    let service = AsrService {
        name: settings::service_name(service).to_string(),
        base_url: url.to_string(),
        model: model(service).to_string(),
        timeout_s: None,
        timeout_s_per_audio_s: None,
    };
    asr::transcribe(&service, SILENT_WAV).map(|_| ())
}

/// The models the Polishing endpoint offers, read with the key from `api_key_file`; the key never appears in
/// the error text.
pub fn polishing_models(endpoint: &str, api_key_file: &str) -> Result<Vec<String>, Error> {
    let api_key = config::read_api_key(api_key_file)?;
    settings::list_polishing_models(endpoint, &api_key).map_err(|err| match err {
        Error::Service(err) => Error::Service(ServiceError {
            service: err.service,
            reason: err.reason.replace(&api_key, REDACTED),
            status: err.status,
        }),
        other => other,
    })
}

/// The Polishing endpoint offers `model`.
fn check_polishing(endpoint: &str, api_key_file: &str, model: &str) -> Result<(), Error> {
    let offered = polishing_models(endpoint, api_key_file)?;
    if !offered.iter().any(|m| m == model) {
        let listing = if offered.is_empty() { "(none)".to_string() } else { offered.join(", ") };
        return Err(Error::value(format!(
            "the endpoint does not offer the Polishing model {}; it offers: {listing}", py::repr(model))));
    }
    Ok(())
}

/// Why a check failed (one of the check errors), without the service name: the reason of a ServiceError, the
/// text of anything else.
pub fn failure_reason(err: &Error) -> String {
    match err {
        Error::Service(err) => err.reason.clone(),
        other => other.to_string(),
    }
}

/// A failed check: the service's name and why.
fn failure_message(service: &str, err: &Error) -> String {
    format!("{} failed its check: {}", settings::service_name(service), failure_reason(err))
}

/// Check every service that is on, all at once; the failure messages, in service order. `api_key_file`
/// replaces the stored key file for this check only (`--api-key-file`).
fn run_checks(current: &Settings, api_key_file: Option<&str>) -> Result<Vec<String>, Error> {
    let services: Vec<&str> = settings::URL_KEYS.iter().copied().filter(|key| current.is_on(key)).collect();
    let key_file = api_key_file.filter(|f| !f.is_empty()).map_or(current.api_key_file.clone(), String::from);
    let results: Vec<Result<(), Error>> = std::thread::scope(|scope| {
        let handles: Vec<_> = services
            .iter()
            .map(|service| {
                let key_file = &key_file;
                scope.spawn(move || {
                    let url = current.get(service);
                    if *service == settings::POLISHING_ENDPOINT {
                        check_polishing(&url, key_file, &current.polishing_model)
                    } else {
                        check_transcription(service, &url)
                    }
                })
            })
            .collect();
        handles.into_iter().map(|h| h.join().expect("a check thread does not panic")).collect()
    });
    let mut failures = Vec::new();
    for (service, result) in services.iter().zip(results) {
        match result {
            Ok(()) => {}
            Err(err) if err.is_check_error() => failures.push(failure_message(service, &err)),
            Err(other) => return Err(other),
        }
    }
    Ok(failures)
}

fn not_saved(problems: &[String]) -> Error {
    let listed: Vec<String> = problems.iter().map(|p| format!("  {p}")).collect();
    Error::value(format!("nothing was saved:\n{}", listed.join("\n")))
}

/// Save `new` only if it is complete and every service that is on passes its check; nothing is saved otherwise.
pub fn save_checked(root: &ConfigRoot, new: &Settings, api_key_file: Option<&str>) -> Result<(), Error> {
    let found = settings::problems(new);
    if !found.is_empty() {
        return Err(not_saved(&found));
    }
    let failures = run_checks(new, api_key_file)?;
    if !failures.is_empty() {
        return Err(not_saved(&failures));
    }
    settings::save(root, new)
}
