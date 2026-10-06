"""Polish: one chat-completion request turning a Transcript into the final text."""

import json
from dataclasses import dataclass, field
from importlib import resources

from votype.http_client import ServiceError, post

# The defaults of the settings polish-timeout-s, long-polish-base-s and long-polish-s-per-char (R9),
# read when a request is sent.
POLISH_TIMEOUT_S = 30.0  # a Recording that needed no cutting
LONG_POLISH_BASE_S = 60.0  # a long Recording's Polish: this + LONG_POLISH_S_PER_CHAR per primary character
LONG_POLISH_S_PER_CHAR = 0.03
LENGTH_GUARD_RATIO = 2
SERVICE_NAME = "Polishing endpoint"


@dataclass(frozen=True)
class PolishingSettings:
    endpoint: str
    model: str
    api_key: str = field(repr=False)
    api_key_error: str = ""  # why the key file could not be used; Polish then fails without a request
    timeout_s: float | None = None  # None: POLISH_TIMEOUT_S
    long_base_s: float | None = None  # None: LONG_POLISH_BASE_S
    long_s_per_char: float | None = None  # None: LONG_POLISH_S_PER_CHAR


@dataclass(frozen=True)
class Transcript:
    """The primary text, the secondary text or None when the secondary ASR service failed, and the
    Phoneme service's IPA or None when it is off, failed or heard nothing (R7)."""

    primary: str
    secondary: str | None
    phonemes: str | None = None


class PolishError(ServiceError):
    def __init__(self, reason: str) -> None:
        super().__init__(SERVICE_NAME, reason)


def default_system_prompt() -> str:
    """The merge prompt followed by the Term list."""
    package = resources.files("votype.resources")
    prompt = package.joinpath("polish-system.txt").read_text(encoding="utf-8").strip()
    terms = package.joinpath("terms.txt").read_text(encoding="utf-8").strip()
    return f"{prompt}\n\n术语表（出现时按此拼写）：\n{terms}\n"


def phoneme_note() -> str:
    """The system prompt note for a Transcript with phonemes (A/B option C, decided 2026-10-05)."""
    return resources.files("votype.resources").joinpath("polish-phonemes.txt").read_text(encoding="utf-8").strip()


def user_message(transcript: Transcript) -> str:
    message = f"Chinese ASR: {transcript.primary}"
    if transcript.secondary is not None:
        message += f"\nEnglish ASR: {transcript.secondary}"
    if transcript.phonemes is not None:
        message += f"\nPhonemes (IPA): {transcript.phonemes}"
    return message


def long_polish_timeout_s(transcript: Transcript, base_s: float | None = None,
                          s_per_char: float | None = None) -> float:
    """The Polish timeout for a long Recording's whole Transcript: it grows with the text.

    Measured 2026-10-05, one request for the whole text (gpt-5.6-terra, finish_reason "stop", no
    max_tokens needed): 1382 primary characters in 38.7 s, 8792 in 126.9 s, 17399 (60 minutes)
    in 214.2 s, i.e. about 24 s + 11 ms per character. The timeout is about 2.6x that at every
    length (101 s, 324 s, 582 s), as the same request can take twice as long when the endpoint is busy.
    """
    base_s = LONG_POLISH_BASE_S if base_s is None else base_s
    s_per_char = LONG_POLISH_S_PER_CHAR if s_per_char is None else s_per_char
    return base_s + s_per_char * len(transcript.primary)


def polish(settings: PolishingSettings, system_prompt: str, transcript: Transcript,
           timeout_s: float | None = None) -> str:
    """Return the final text; raise PolishError on any failure, including empty output and the length guard.

    `timeout_s` defaults to the settings' timeout, else POLISH_TIMEOUT_S.
    """
    if settings.api_key_error:
        raise PolishError(settings.api_key_error)
    if transcript.phonemes is not None:
        system_prompt = f"{system_prompt}\n\n{phoneme_note()}"
    payload = {
        "model": settings.model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_message(transcript)},
        ],
    }
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {settings.api_key}"}
    url = f"{settings.endpoint.rstrip('/')}/chat/completions"
    if timeout_s is None:
        timeout_s = POLISH_TIMEOUT_S if settings.timeout_s is None else settings.timeout_s
    try:
        reply = post(SERVICE_NAME, url, json.dumps(payload).encode(), headers, timeout_s)
    except ServiceError as exc:
        raise PolishError(exc.reason) from exc
    try:
        choice = reply["choices"][0]
        output = choice["message"]["content"].strip()
    except (KeyError, IndexError, TypeError, AttributeError) as exc:
        raise PolishError(f"unexpected response: {reply!r}") from exc
    if choice.get("finish_reason") == "length":
        raise PolishError(f"output cut off at the model's output limit after {len(output)} chars")
    if not output:
        raise PolishError("empty output")
    if len(output) > LENGTH_GUARD_RATIO * len(transcript.primary):
        raise PolishError(
            f"length guard: output {len(output)} chars > {LENGTH_GUARD_RATIO}x "
            f"primary {len(transcript.primary)} chars"
        )
    return output
