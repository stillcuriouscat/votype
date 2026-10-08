//! ASR service client (votype/asr.py): one OpenAI-compatible transcription request per Recording (or piece).

use serde_json::Value;

use crate::error::{Error, ServiceError};
use crate::{http_client, pyjson, wave};

/// The defaults of the settings asr-timeout-s and asr-timeout-s-per-audio-s (R9).
pub const ASR_TIMEOUT_S: f64 = 30.0;
pub const ASR_TIMEOUT_S_PER_AUDIO_S: f64 = 0.3;
/// Sent as the request's model field; the services serve one model each.
pub const PRIMARY_MODEL: &str = "sensevoice-small";
pub const SECONDARY_MODEL: &str = "small";
pub const PHONEME_MODEL: &str = "zipa-small-crctc-ns-700k";

pub struct AsrService {
    pub name: String,
    pub base_url: String,
    pub model: String,
    /// None: ASR_TIMEOUT_S.
    pub timeout_s: Option<f64>,
    /// None: ASR_TIMEOUT_S_PER_AUDIO_S.
    pub timeout_s_per_audio_s: Option<f64>,
}

/// The ASR request timeout for this audio: it grows with its length (by default beyond 100 s).
pub fn request_timeout_s(service: &AsrService, wav: &[u8]) -> Result<f64, Error> {
    let params = wave::params(wav)?;
    if params.framerate == 0 {
        return Err(Error::unexpected("ZeroDivisionError", "division by zero"));
    }
    let duration_s = params.nframes as f64 / params.framerate as f64;
    let base_s = service.timeout_s.unwrap_or(ASR_TIMEOUT_S);
    let per_audio_s = service.timeout_s_per_audio_s.unwrap_or(ASR_TIMEOUT_S_PER_AUDIO_S);
    Ok(base_s.max(per_audio_s * duration_s))
}

/// Send the Recording (or a piece of it) to the ASR service and return its text.
pub fn transcribe(service: &AsrService, wav: &[u8]) -> Result<String, Error> {
    let (body, content_type) = http_client::encode_multipart(
        &[("model", service.model.as_str()), ("response_format", "json")],
        &[("file", "recording.wav", wav, "audio/wav")],
    );
    let url = format!("{}/audio/transcriptions", service.base_url.trim_end_matches('/'));
    let timeout_s = request_timeout_s(service, wav)?;
    let reply = http_client::post(&service.name, &url, &body, &[("Content-Type", content_type)], timeout_s)?;
    match reply.as_object().and_then(|o| o.get("text")) {
        Some(Value::String(text)) => Ok(crate::py::strip(text).to_string()),
        _ => Err(Error::Service(ServiceError {
            service: service.name.clone(),
            reason: format!("response has no text: {}", pyjson::py_repr(&reply)),
            status: None,
        })),
    }
}
