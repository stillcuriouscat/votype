"""ASR service client: one OpenAI-compatible transcription request per Recording."""

from dataclasses import dataclass

from votype.http_client import ServiceError, encode_multipart, post

ASR_TIMEOUT_S = 30.0
# Sent as the request's model field; the services serve one model each.
PRIMARY_MODEL = "sensevoice-small"
SECONDARY_MODEL = "small"
PHONEME_MODEL = "zipa-small-crctc-ns-700k"


@dataclass(frozen=True)
class AsrService:
    name: str
    base_url: str
    model: str


def transcribe(service: AsrService, wav_bytes: bytes) -> str:
    """Send the Recording to the ASR service and return its text."""
    body, content_type = encode_multipart(
        {"model": service.model, "response_format": "json"},
        {"file": ("recording.wav", wav_bytes, "audio/wav")},
    )
    url = f"{service.base_url.rstrip('/')}/audio/transcriptions"
    reply = post(service.name, url, body, {"Content-Type": content_type}, ASR_TIMEOUT_S)
    text = reply.get("text") if isinstance(reply, dict) else None
    if not isinstance(text, str):
        raise ServiceError(service.name, f"response has no text: {reply!r}")
    return text.strip()
