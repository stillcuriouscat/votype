"""Polish: one chat-completion request turning a Transcript into the final text."""

import json
from dataclasses import dataclass, field
from importlib import resources

from votype.http_client import ServiceError, post

POLISH_TIMEOUT_S = 30.0
LENGTH_GUARD_RATIO = 2
SERVICE_NAME = "Polishing endpoint"


@dataclass(frozen=True)
class PolishingSettings:
    endpoint: str
    model: str
    api_key: str = field(repr=False)


@dataclass(frozen=True)
class Transcript:
    primary: str
    secondary: str


class PolishError(ServiceError):
    def __init__(self, reason: str) -> None:
        super().__init__(SERVICE_NAME, reason)


def default_system_prompt() -> str:
    """The merge prompt followed by the Term list."""
    package = resources.files("votype.resources")
    prompt = package.joinpath("polish-system.txt").read_text(encoding="utf-8").strip()
    terms = package.joinpath("terms.txt").read_text(encoding="utf-8").strip()
    return f"{prompt}\n\n术语表（出现时按此拼写）：\n{terms}\n"


def user_message(transcript: Transcript) -> str:
    return f"Chinese ASR: {transcript.primary}\nEnglish ASR: {transcript.secondary}"


def polish(settings: PolishingSettings, system_prompt: str, transcript: Transcript) -> str:
    """Return the final text; raise PolishError on any failure, including the length guard."""
    payload = {
        "model": settings.model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_message(transcript)},
        ],
    }
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {settings.api_key}"}
    url = f"{settings.endpoint.rstrip('/')}/chat/completions"
    try:
        reply = post(SERVICE_NAME, url, json.dumps(payload).encode(), headers, POLISH_TIMEOUT_S)
    except ServiceError as exc:
        raise PolishError(exc.reason) from exc
    try:
        output = reply["choices"][0]["message"]["content"].strip()
    except (KeyError, IndexError, TypeError, AttributeError) as exc:
        raise PolishError(f"unexpected response: {reply!r}") from exc
    if len(output) > LENGTH_GUARD_RATIO * len(transcript.primary):
        raise PolishError(
            f"length guard: output {len(output)} chars > {LENGTH_GUARD_RATIO}x "
            f"primary {len(transcript.primary)} chars"
        )
    return output
