"""`votype setup`: the interactive first-run dialogue that fills the Settings.

Every answer is pre-filled (Enter accepts it): the stored value when Settings exist,
otherwise a suggestion. The suggestions are prompts only, never fallbacks: nothing here is
used unless the user accepts it. Each service is checked right after it is entered:
  - the primary ASR service must pass; on failure the user retries or aborts (Setup fails);
  - any other service: an empty answer leaves it off; on failure the user turns it off
    or enters the URL again.
Nothing is saved until the end, and then everything is saved at once.

The timeouts are not asked (R9): a first Setup stores none, so their defaults apply, and a
later Setup keeps the stored ones.
"""

import json
import readline
import sys
from collections.abc import Callable
from dataclasses import dataclass
from importlib import resources

from votype import checks, settings
from votype.config import ConfigRoot
from votype.settings import Settings

# The suggestions live in a resource file (setting key -> value) that the real-service scripts
# (tests/real/services.py) read too, so their defaults are always what Setup suggests.
SUGGESTIONS_FILE = "setup-suggestions.json"
_SUGGESTED = json.loads(resources.files("votype.resources").joinpath(SUGGESTIONS_FILE).read_text(encoding="utf-8"))
SUGGESTED_URLS = {service: _SUGGESTED[service] for service in settings.URL_KEYS}
SUGGESTED_API_KEY_FILE = _SUGGESTED[settings.API_KEY_FILE]
LABELS = {
    settings.PRIMARY_ASR: "Primary ASR service",
    settings.SECONDARY_ASR: "Secondary ASR service",
    settings.POLISHING_ENDPOINT: "Polishing endpoint",
    settings.PHONEME_SERVICE: "Phoneme service",
}
INTRO = ("Votype setup (config root {root}).\n"
         "Press Enter to accept the pre-filled value, or edit it. Clear the line to leave an optional\n"
         "service off. Every service is checked right away; nothing is saved until the end.\n")
FAILED = "Setup failed: nothing was saved."
ABORTED = "Setup aborted: nothing was saved."


class SetupFailed(Exception):
    """The user aborted after the primary ASR service failed its check."""


@dataclass(frozen=True)
class ServiceAnswer:
    """An optional service's answer: its URL (kept even when off) and whether it is on."""

    url: str
    on: bool


def ask(prompt: str, prefill: str = "") -> str:
    """One line of input with `prefill` already typed in (readline), so Enter accepts it."""
    readline.set_pre_input_hook(lambda: (readline.insert_text(prefill), readline.redisplay()))
    try:
        return input(prompt).strip()
    finally:
        readline.set_pre_input_hook()


def ask_choice(prompt: str, choices: dict[str, str]) -> str:
    """Ask until the answer is one of `choices` (answer -> meaning)."""
    while True:
        answer = ask(prompt).lower()
        if answer in choices:
            return choices[answer]
        print(f"Please answer {' or '.join(choices)}.")


def ask_url(service: str, prefill: str, optional: bool) -> str:
    """A syntactically valid URL, or "" for an optional service left off."""
    suffix = " (empty = off)" if optional else ""
    while True:
        url = ask(f"{LABELS[service]} URL{suffix}: ", prefill)
        if not url and optional:
            return ""
        try:
            return settings.validate_url(url)
        except settings.InvalidSettingError as exc:
            print(f"  {exc}" if url else f"  The {settings.SERVICE_NAMES[service]} is required.")
            prefill = url


def report_check(service: str, check: Callable[[], object]) -> str | None:
    """Run one check and print its result; returns the failure reason or None."""
    print(f"  Checking the {settings.SERVICE_NAMES[service]}...", flush=True)
    try:
        check()
    except checks.CHECK_ERRORS as exc:
        reason = checks.failure_reason(exc)
    else:
        print("  OK")
        return None
    print(f"  {settings.SERVICE_NAMES[service]} failed its check: {reason}")
    return reason


def ask_primary(prefill: str) -> str:
    while True:
        url = ask_url(settings.PRIMARY_ASR, prefill, optional=False)
        if report_check(settings.PRIMARY_ASR, lambda: checks.check_transcription(settings.PRIMARY_ASR, url)) is None:
            return url
        if ask_choice("Retry or abort? [r/a]: ", {"r": "retry", "a": "abort"}) == "abort":
            raise SetupFailed
        prefill = url


def turn_off(service: str) -> bool:
    return ask_choice(f"Turn the {settings.SERVICE_NAMES[service]} off? [y/n]: ", {"y": True, "n": False})


def ask_transcription_service(service: str, prefill: str, stored_url: str) -> ServiceAnswer:
    """The secondary ASR service or the Phoneme service."""
    while True:
        url = ask_url(service, prefill, optional=True)
        if not url:
            return ServiceAnswer(stored_url, False)
        if report_check(service, lambda: checks.check_transcription(service, url)) is None:
            return ServiceAnswer(url, True)
        if turn_off(service):
            return ServiceAnswer(url, False)
        prefill = url


@dataclass(frozen=True)
class Polishing:
    endpoint: str
    on: bool
    api_key_file: str
    model: str


def ask_model(offered: list[str], prefill: str) -> str:
    for number, name in enumerate(offered, start=1):
        print(f"  {number:>2}. {name}")
    while True:
        answer = ask("Polishing model (number or name): ", prefill if prefill in offered else "")
        if answer.isdigit() and 1 <= int(answer) <= len(offered):
            return offered[int(answer) - 1]
        if answer in offered:
            return answer
        print(f"  {answer!r} is not one of the models above.")


def ask_polishing(prefill_url: str, stored: Settings | None) -> Polishing:
    key_file = stored.api_key_file if stored and stored.api_key_file else SUGGESTED_API_KEY_FILE
    model = stored.polishing_model if stored else ""
    stored_url = stored.polishing_endpoint if stored else ""
    while True:
        url = ask_url(settings.POLISHING_ENDPOINT, prefill_url, optional=True)
        if not url:
            return Polishing(stored_url, False, stored.api_key_file if stored else "", model)
        key_file = ask("API key file: ", key_file)
        offered: list[str] = []

        def check() -> None:
            offered.extend(checks.polishing_models(url, settings.key_file_path(key_file)))
            if not offered:
                raise ValueError("the endpoint offers no models")

        if report_check(settings.POLISHING_ENDPOINT, check) is None:
            chosen = ask_model(offered, model)
            return Polishing(url, True, settings.key_file_path(key_file), chosen)
        if turn_off(settings.POLISHING_ENDPOINT):
            return Polishing(url, False, settings.key_file_path(key_file) if key_file else "", model)
        prefill_url = url


def ask_single_asr(stored: Settings | None) -> str:
    prefill = "2" if stored and stored.single_asr == settings.SECONDARY_ASR else "1"
    print("Polish is off: each Recording goes to one ASR service only.")
    print("   1. primary-asr\n   2. secondary-asr")
    while True:
        answer = ask("Single ASR (1 or 2): ", prefill)
        if answer in ("1", settings.PRIMARY_ASR):
            return settings.PRIMARY_ASR
        if answer in ("2", settings.SECONDARY_ASR):
            return settings.SECONDARY_ASR
        print("  Please answer 1 or 2.")


def prefill_url(stored: Settings | None, service: str) -> str:
    """The stored URL of a service that is on, else (no Settings yet) the suggestion."""
    if stored is None:
        return SUGGESTED_URLS[service]
    return stored.get(service) if stored.is_on(service) else ""


def ask_all(stored: Settings | None) -> Settings:
    primary = ask_primary(prefill_url(stored, settings.PRIMARY_ASR))
    secondary = ask_transcription_service(settings.SECONDARY_ASR, prefill_url(stored, settings.SECONDARY_ASR),
                                          stored.secondary_asr if stored else "")
    polishing = ask_polishing(prefill_url(stored, settings.POLISHING_ENDPOINT), stored)
    phoneme = ask_transcription_service(settings.PHONEME_SERVICE, prefill_url(stored, settings.PHONEME_SERVICE),
                                        stored.phoneme_service if stored else "")
    if not polishing.on and secondary.on:
        single = ask_single_asr(stored)
    else:
        single = settings.PRIMARY_ASR
    kept = stored or Settings(primary_asr="")  # the timeouts are not asked: keep them
    return Settings(
        primary_asr=primary,
        secondary_asr=secondary.url, secondary_asr_on=secondary.on,
        polishing_endpoint=polishing.endpoint, polish_enabled=polishing.on,
        polishing_model=polishing.model, api_key_file=polishing.api_key_file,
        phoneme_service=phoneme.url, phoneme_service_on=phoneme.on,
        single_asr=single,
        asr_timeout_s=kept.asr_timeout_s, asr_timeout_s_per_audio_s=kept.asr_timeout_s_per_audio_s,
        polish_timeout_s=kept.polish_timeout_s, long_polish_base_s=kept.long_polish_base_s,
        long_polish_s_per_char=kept.long_polish_s_per_char,
    )


def summary(new: Settings) -> str:
    lines = ["Settings:"]
    for service in settings.URL_KEYS:
        state = "on" if new.is_on(service) else "off"
        lines.append(f"  {LABELS[service]:<22} {state:<3}  {new.get(service) or '-'}")
    if new.polish_enabled:
        lines.append(f"  {'Polishing model':<22} {new.polishing_model}")
        lines.append(f"  {'API key file':<22} {new.api_key_file}")
    else:
        lines.append(f"  {'Single ASR':<22} {new.single_asr}")
    return "\n".join(lines)


def run(root: ConfigRoot) -> int:
    """The whole dialogue; returns the exit code. Saves only after every answer is in."""
    if not sys.stdin.isatty():
        print("votype: `votype setup` asks questions: run it in a terminal.", file=sys.stderr)
        return 1
    damaged = False
    try:
        stored = settings.load(root)
    except settings.SettingsDamaged as exc:
        print(f"{exc}.\nSetup starts from the suggestions; the damaged file is kept next to the new one.")
        stored, damaged = None, True
    print(INTRO.format(root=root.path))
    try:
        new = ask_all(stored)
    except SetupFailed:
        print(FAILED)
        return 1
    except (EOFError, KeyboardInterrupt):
        print(f"\n{ABORTED}")
        return 1
    found = settings.problems(new)
    if found:
        print("\n".join([FAILED, *found]))
        return 1
    if damaged:
        print(f"The damaged settings database is kept as {settings.set_aside_damaged(root)}.")
    settings.save(root, new)
    print(f"\n{summary(new)}\nSaved to {root.settings_db}.")
    return 0
