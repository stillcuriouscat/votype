//! Polish (votype/polish.py): one chat-completion request turning a Transcript into the final text.

use serde_json::{Value, json};

use crate::error::{Error, ServiceError};
use crate::{http_client, py, pyjson};

/// The defaults of the settings polish-timeout-s, long-polish-base-s and long-polish-s-per-char (R9).
/// The timeout of a Recording that needed no cutting.
pub const POLISH_TIMEOUT_S: f64 = 30.0;
/// A long Recording's Polish: this + LONG_POLISH_S_PER_CHAR per primary character.
pub const LONG_POLISH_BASE_S: f64 = 60.0;
pub const LONG_POLISH_S_PER_CHAR: f64 = 0.03;
const LENGTH_GUARD_RATIO: usize = 2;
pub const SERVICE_NAME: &str = "Polishing endpoint";

// The package's resource files (votype/resources), built in: one source for both builds.
const POLISH_SYSTEM: &str = include_str!("../votype/resources/polish-system.txt");
const TERMS: &str = include_str!("../votype/resources/terms.txt");
const POLISH_PHONEMES: &str = include_str!("../votype/resources/polish-phonemes.txt");

pub struct PolishingSettings {
    pub endpoint: String,
    pub model: String,
    pub api_key: String,
    /// Why the key file could not be used; Polish then fails without a request.
    pub api_key_error: String,
    /// None: POLISH_TIMEOUT_S.
    pub timeout_s: Option<f64>,
    /// None: LONG_POLISH_BASE_S.
    pub long_base_s: Option<f64>,
    /// None: LONG_POLISH_S_PER_CHAR.
    pub long_s_per_char: Option<f64>,
}

/// The primary text, the secondary text or None when the secondary ASR service failed, and the Phoneme service's
/// IPA or None when it is off, failed or heard nothing (R7).
pub struct Transcript {
    pub primary: String,
    pub secondary: Option<String>,
    pub phonemes: Option<String>,
}

/// PolishError: a ServiceError of the Polishing endpoint.
fn polish_error(reason: String) -> Error {
    Error::Service(ServiceError { service: SERVICE_NAME.to_string(), reason, status: None })
}

/// Traversable.read_text(): universal newlines.
fn resource_text(text: &str) -> String {
    text.replace("\r\n", "\n").replace('\r', "\n")
}

/// The merge prompt followed by the Term list.
pub fn default_system_prompt() -> String {
    let prompt = resource_text(POLISH_SYSTEM);
    let terms = resource_text(TERMS);
    format!("{}\n\n术语表（出现时按此拼写）：\n{}\n", py::strip(&prompt), py::strip(&terms))
}

/// The system prompt note for a Transcript with phonemes (A/B option C, decided 2026-10-05).
fn phoneme_note() -> String {
    py::strip(&resource_text(POLISH_PHONEMES)).to_string()
}

fn user_message(transcript: &Transcript) -> String {
    let mut message = format!("Chinese ASR: {}", transcript.primary);
    if let Some(secondary) = &transcript.secondary {
        message.push_str(&format!("\nEnglish ASR: {secondary}"));
    }
    if let Some(phonemes) = &transcript.phonemes {
        message.push_str(&format!("\nPhonemes (IPA): {phonemes}"));
    }
    message
}

/// len() of a str: code points.
fn chars(text: &str) -> usize {
    text.chars().count()
}

/// The Polish timeout for a long Recording's whole Transcript: it grows with the text.
///
/// Measured 2026-10-05, one request for the whole text (gpt-5.6-terra): about 24 s + 11 ms per character; the
/// timeout is about 2.6x that at every length, as the same request can take twice as long when the endpoint is busy.
pub fn long_polish_timeout_s(transcript: &Transcript, base_s: Option<f64>, s_per_char: Option<f64>) -> f64 {
    let base_s = base_s.unwrap_or(LONG_POLISH_BASE_S);
    let s_per_char = s_per_char.unwrap_or(LONG_POLISH_S_PER_CHAR);
    base_s + s_per_char * chars(&transcript.primary) as f64
}

/// The final text; a PolishError (a ServiceError of the Polishing endpoint) on any failure, including empty output
/// and the length guard. `timeout_s` defaults to the settings' timeout, else POLISH_TIMEOUT_S. Other errors are
/// those Python does not catch here.
pub fn polish(settings: &PolishingSettings, system_prompt: &str, transcript: &Transcript, timeout_s: Option<f64>)
              -> Result<String, Error> {
    if !settings.api_key_error.is_empty() {
        return Err(polish_error(settings.api_key_error.clone()));
    }
    let system_prompt = match transcript.phonemes {
        Some(_) => format!("{system_prompt}\n\n{}", phoneme_note()),
        None => system_prompt.to_string(),
    };
    let payload = json!({
        "model": settings.model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_message(transcript)},
        ],
    });
    let headers = [
        ("Content-Type", "application/json".to_string()),
        ("Authorization", format!("Bearer {}", settings.api_key)),
    ];
    let url = format!("{}/chat/completions", settings.endpoint.trim_end_matches('/'));
    let timeout_s = timeout_s.unwrap_or(settings.timeout_s.unwrap_or(POLISH_TIMEOUT_S));
    let reply = match http_client::post(SERVICE_NAME, &url, pyjson::dumps(&payload).as_bytes(), &headers, timeout_s) {
        Ok(reply) => reply,
        Err(Error::Service(err)) => return Err(polish_error(err.reason)),
        Err(other) => return Err(other),
    };
    let unexpected = || polish_error(format!("unexpected response: {}", pyjson::py_repr(&reply)));
    let (choice, output) = choice_and_output(&reply).ok_or_else(unexpected)?;
    let output = py::strip(output);
    if choice.get("finish_reason").and_then(Value::as_str) == Some("length") {
        return Err(polish_error(format!("output cut off at the model's output limit after {} chars", chars(output))));
    }
    if output.is_empty() {
        return Err(polish_error("empty output".to_string()));
    }
    if chars(output) > LENGTH_GUARD_RATIO * chars(&transcript.primary) {
        return Err(polish_error(format!(
            "length guard: output {} chars > {LENGTH_GUARD_RATIO}x primary {} chars",
            chars(output),
            chars(&transcript.primary)
        )));
    }
    Ok(output.to_string())
}

/// reply["choices"][0] and its ["message"]["content"] (a str, as .strip() needs), or None where Python raises
/// KeyError, IndexError, TypeError or AttributeError. A str "choices" indexes to its first character, which is
/// not subscriptable by "message": also None.
fn choice_and_output(reply: &Value) -> Option<(&serde_json::Map<String, Value>, &str)> {
    let choice = match reply.as_object()?.get("choices")? {
        Value::Array(items) => items.first()?,
        _ => return None,
    };
    let choice = choice.as_object()?;
    let content = choice.get("message")?.as_object()?.get("content")?;
    Some((choice, content.as_str()?))
}
