"""ASR service client: one OpenAI-compatible transcription request per Recording (or piece of one)."""

import io
import wave
from dataclasses import dataclass

from votype.http_client import ServiceError, encode_multipart, post

# The defaults of the settings asr-timeout-s and asr-timeout-s-per-audio-s (R9), read when a request is sent.
ASR_TIMEOUT_S = 30.0  # the timeout for audio up to ASR_TIMEOUT_S / ASR_TIMEOUT_S_PER_AUDIO_S (100 s)
# Longer audio gets this much per second: SenseVoice took 15.7 s for a 286 s piece on an idle host and
# about 4x longer while other SenseVoice instances shared the CPU (measured 2026-10-05).
ASR_TIMEOUT_S_PER_AUDIO_S = 0.3
# Sent as the request's model field; the services serve one model each.
PRIMARY_MODEL = "sensevoice-small"
SECONDARY_MODEL = "small"
PHONEME_MODEL = "zipa-small-crctc-ns-700k"


@dataclass(frozen=True)
class AsrService:
    name: str
    base_url: str
    model: str
    timeout_s: float | None = None  # None: ASR_TIMEOUT_S
    timeout_s_per_audio_s: float | None = None  # None: ASR_TIMEOUT_S_PER_AUDIO_S


def request_timeout_s(service: AsrService, wav_bytes: bytes) -> float:
    """The ASR request timeout for this audio: it grows with its length (by default beyond 100 s)."""
    with wave.open(io.BytesIO(wav_bytes), "rb") as wav:
        duration_s = wav.getnframes() / wav.getframerate()
    base_s = ASR_TIMEOUT_S if service.timeout_s is None else service.timeout_s
    per_audio_s = service.timeout_s_per_audio_s
    if per_audio_s is None:
        per_audio_s = ASR_TIMEOUT_S_PER_AUDIO_S
    return max(base_s, per_audio_s * duration_s)


def transcribe(service: AsrService, wav_bytes: bytes) -> str:
    """Send the Recording (or a piece of it) to the ASR service and return its text."""
    body, content_type = encode_multipart(
        {"model": service.model, "response_format": "json"},
        {"file": ("recording.wav", wav_bytes, "audio/wav")},
    )
    url = f"{service.base_url.rstrip('/')}/audio/transcriptions"
    reply = post(service.name, url, body, {"Content-Type": content_type}, request_timeout_s(service, wav_bytes))
    text = reply.get("text") if isinstance(reply, dict) else None
    if not isinstance(text, str):
        raise ServiceError(service.name, f"response has no text: {reply!r}")
    return text.strip()
