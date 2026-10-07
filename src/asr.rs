//! ASR service client (votype/asr.py): one OpenAI-compatible transcription request per Recording (or piece).

use serde_json::Value;

use crate::error::{Error, ServiceError};
use crate::{http_client, pyjson};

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

fn le_u16(bytes: &[u8], at: usize) -> Option<u32> {
    Some(u16::from_le_bytes(bytes.get(at..at + 2)?.try_into().ok()?) as u32)
}

fn le_u32(bytes: &[u8], at: usize) -> Option<u32> {
    Some(u32::from_le_bytes(bytes.get(at..at + 4)?.try_into().ok()?))
}

/// The duration of a WAV in seconds (frames / frame rate), as Python's wave module reads its header.
fn wav_duration_s(wav: &[u8]) -> Result<f64, Error> {
    let bad = |message: &str| Error::unexpected("wave.Error", message.to_string());
    if wav.get(0..4) != Some(b"RIFF") {
        return Err(bad("file does not start with RIFF id"));
    }
    if wav.get(8..12) != Some(b"WAVE") {
        return Err(bad("not a WAVE file"));
    }
    let (mut at, mut rate, mut block_align) = (12usize, None, None);
    while at + 8 <= wav.len() {
        let id = &wav[at..at + 4];
        let size = le_u32(wav, at + 4).expect("in range") as usize;
        let body = at + 8;
        if id == b"fmt " {
            let channels = le_u16(wav, body + 2).ok_or_else(|| bad("fmt chunk too short"))?;
            rate = le_u32(wav, body + 4);
            let width = le_u16(wav, body + 14).ok_or_else(|| bad("fmt chunk too short"))?.div_ceil(8);
            block_align = Some(channels * width);
        } else if id == b"data" {
            let (Some(rate), Some(block)) = (rate, block_align) else { return Err(bad("data chunk before fmt chunk")) };
            let frames = size / (block.max(1) as usize);
            return Ok(frames as f64 / rate as f64);
        }
        at = body + size + (size & 1);
    }
    Err(bad("fmt chunk and/or data chunk missing"))
}

/// The ASR request timeout for this audio: it grows with its length (by default beyond 100 s).
pub fn request_timeout_s(service: &AsrService, wav: &[u8]) -> Result<f64, Error> {
    let duration_s = wav_duration_s(wav)?;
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
