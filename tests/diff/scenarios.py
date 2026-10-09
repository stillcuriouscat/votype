"""The scenarios the differential harness runs on both builds, driven only through process boundaries: the
votype command line, settings.db (tests/settings_db.py), fake HTTP services (tests/fake_http.py), the daemon's
socket (tests/daemon_protocol.py) and a RealSession (microphone, windows, Kitty, notifications).

Each scenario is a function of a Run (tests/diff/harness.py) plus a witness: what it must do on the
reference build (exit codes, request counts, notifications, typed texts, CSV rows), so a scenario that
silently stopped exercising anything fails instead of reporting 0 differences.

The inputs are fixed: WAVs synthesised here (Training data WAVs never go into git), texts written below.
"""

import array
import math
import os
import signal
import time
from collections.abc import Callable
from dataclasses import dataclass

from tests import settings_db
from tests.fake_http import LONG_PRIMARY, RawReply, asr_reply, models_reply, openai_endpoint, polish_reply
from tests.real_session import stop_process_group
from tests.session_daemon import split_pastes, start_kitty

from tests.diff.harness import Run, Scenario, tone_samples, write_samples

SECONDARY = "secondary text"
POLISHED = "最终文本。"
MODEL = "test-model"
API_KEY = "test-key"
PHONEMES = "ni˨˩ xau˨˩˦"
FOURTEEN = "一二三四五六七八九十一二三四"  # 14 characters, 42 UTF-8 bytes: the Short Transcript limit is 15
TRADITIONAL = "這是一個測試，說話很長的句子。"
LONG_MIXED_TEXT = "\n".join(  # > 4 KiB: several Kitty pieces; emoji, ZWJ, skin tones, combining marks, CRLF
    f"第{n}段：我用 Python 写代码 🙂，emoji 家庭 👨‍👩‍👧 和肤色 👍🏽，é 是 é，Windows 换行\r\n结束。"
    for n in range(1, 60))
DOWN = "down"  # a closed port: connection refused
OFF = None  # not configured

SCENARIOS: dict[str, Scenario] = {}


def scenario(name: str, daemon: bool = False, full_only: bool = False, timeout_s: float = 60.0, **expect):
    def register(drive: Callable[[Run], None]) -> Callable[[Run], None]:
        assert name not in SCENARIOS, name
        SCENARIOS[name] = Scenario(name, drive, expect, daemon, full_only, timeout_s)
        return drive
    return register


@dataclass(frozen=True)
class Fake:
    respond: Callable
    held: bool = False  # answers only when the run ends: a timeout


def services(run: Run, primary=asr_reply(LONG_PRIMARY), secondary=asr_reply(SECONDARY),
             polish=openai_endpoint(POLISHED, [MODEL]), phoneme=OFF, rows: dict | None = None) -> dict:
    """Start the services (a reply function, a Fake, DOWN, or OFF) and store settings.db with each configured
    service on, the Polishing model MODEL and an API key file; `rows` on top. Returns the stored rows."""
    stored = {}
    for name, key, switch in (("primary", "primary-asr", None), ("secondary", "secondary-asr", "secondary-asr-state"),
                              ("polish", "polishing-endpoint", "polish"),
                              ("phoneme", "phoneme-service", "phoneme-service-state")):
        reply = primary if name == "primary" else secondary if name == "secondary" else \
            polish if name == "polish" else phoneme
        if reply is OFF:
            continue
        if reply == DOWN:
            stored[key] = run.closed(name)
        else:
            fake = reply if isinstance(reply, Fake) else Fake(reply)
            respond = fake.respond.fresh() if isinstance(fake.respond, AfterFirst) else fake.respond
            stored[key] = run.service(name, respond, held=fake.held)
        if switch:
            stored[switch] = "on"
    if "polishing-endpoint" in stored:
        stored |= {"polishing-model": MODEL, "api-key-file": str(run.write("client_api_key", f"{API_KEY}\n"))}
    stored = settings_db.full_rows({**stored, **(rows or {})})
    run.store(stored)
    return stored


def wav(run: Run, kind: str = "tone"):
    """A Recording of one kind, synthesised into the run's inputs."""
    path = run.inputs / f"{kind}.wav"
    if kind == "tone":  # 0.5 s of a quiet tone: speech, as far as votype can tell
        return write_samples(path, tone_samples(0.5, 3000))
    if kind == "zeros":  # a dead microphone: every sample is zero
        return write_samples(path, [0] * 16000)
    if kind == "empty":
        return write_samples(path, [])
    if kind == "clipping":  # the recorder's startup burst at full scale, then speech
        return write_samples(path, [32767, -32767] * 800 + tone_samples(0.5, 3000))
    if kind == "stereo":
        return write_samples(path, [s for s in tone_samples(0.5, 3000) for _ in (0, 1)], channels=2)
    if kind == "u8":  # 8-bit audio is never trimmed or cut
        return write_samples(path, [128 + s // 256 for s in tone_samples(0.5, 3000)], width=1)
    if kind == "long":  # 302 s: two pieces (at most 290 s each), cut at a pause
        burst = array.array("h", [3000] * 4 + [-3000] * 4) * (5 * 16000 // 8)
        pause = array.array("h", [20, -20]) * (int(0.6 * 16000) // 2)
        return write_samples(path, pause + (burst + pause) * 54)
    if kind == "garbage":
        return run.write("garbage.wav", b"not a wav file at all")
    raise ValueError(kind)


def transcribe(run: Run, recording=None, *flags):
    return run.votype("transcribe", recording or wav(run), *flags, timeout=60)


@dataclass(frozen=True)
class AfterFirst:
    """Answers the first request with `first`, every later one with `then`. It keeps state, so services() asks
    for a fresh() copy per run: one shared by both builds' runs made them differ (found by the A = A run)."""

    first: object
    then: Callable

    def fresh(self) -> Callable:
        replies = iter([self.first])
        return lambda request: next(replies, None) or self.then(request)


after_first = AfterFirst


OK = dict(exits=[0], csv_rows=1)


# --- transcribe: the pipeline ----------------------------------------------------------------------

def _transcribe_with(primary=asr_reply(LONG_PRIMARY), secondary=asr_reply(SECONDARY),
                     polish=openai_endpoint(POLISHED, [MODEL]), phoneme=OFF, kind="tone", rows=None):
    def drive(run: Run) -> None:
        services(run, primary, secondary, polish, phoneme, rows)
        transcribe(run, wav(run, kind))
    return drive


def add(name, drive, **expect):
    scenario(name, timeout_s=expect.pop("timeout_s", 60.0), full_only=expect.pop("full_only", False),
             **expect)(drive)


ALL_ON = {"primary": 1, "secondary": 1, "polish": 1}
NO_POLISH = {"primary": 1, "secondary": 1, "polish": 0}
add("happy-path", _transcribe_with(), requests=ALL_ON, notifications=0, **OK)
add("short-14-chinese", _transcribe_with(asr_reply(FOURTEEN)), requests=NO_POLISH, notifications=0, **OK)
add("polished-15-chinese", _transcribe_with(asr_reply(FOURTEEN + "五")), requests=ALL_ON, **OK)
add("short-14-ascii", _transcribe_with(asr_reply("abcdefghijklmn")), requests=NO_POLISH, **OK)
add("silence-punctuation", _transcribe_with(asr_reply("。")), requests=NO_POLISH, notifications=0, **OK)
add("digits-only", _transcribe_with(asr_reply("12345")), requests=NO_POLISH, **OK)
add("padded-with-every-whitespace", _transcribe_with(asr_reply("\x1c　 \t" + LONG_PRIMARY + "\x1f \x85\n")),
    requests=ALL_ON, **OK)
add("segment-lines-joined", _transcribe_with(asr_reply("你好\x1c世界 再见\r\n朋友\x0b好")), requests=NO_POLISH, **OK)
add("polish-keeps-paragraphs", _transcribe_with(polish=polish_reply('第一段。\n\n第二段，"引号"和,逗号。\r\n完')),
    requests=ALL_ON, **OK)
add("polish-429", _transcribe_with(polish=lambda _r: (429, {"error": "rate limited"})), requests=ALL_ON,
    notifications=1, **OK)
add("polish-500-not-json", _transcribe_with(polish=lambda _r: (500, b"internal\nerror")), notifications=1, **OK)
add("polish-empty", _transcribe_with(polish=polish_reply("  \n ")), notifications=1, **OK)
add("polish-cut-off", _transcribe_with(polish=polish_reply("截断的输出", finish_reason="length")), notifications=1, **OK)
add("polish-length-guard", _transcribe_with(polish=polish_reply("长" * 35)), notifications=1, **OK)
add("polish-twice-the-primary", _transcribe_with(polish=polish_reply("长" * 34)), notifications=0, **OK)
add("polish-unexpected-reply", _transcribe_with(polish=lambda _r: (200, {"choices": []})), notifications=1, **OK)
add("polish-timeout", _transcribe_with(polish=Fake(polish_reply(POLISHED), held=True), rows={"polish-timeout-s": "1"}),
    notifications=1, **OK)
add("primary-500", _transcribe_with(primary=lambda _r: (500, {"error": "boom"})), exits=[1], notifications=1,
    requests={"secondary": 1, "polish": 0}, csv_rows=1)
add("primary-no-text", _transcribe_with(primary=lambda _r: (200, {"error": "x", "n": [1, None, True]})), exits=[1],
    notifications=1, csv_rows=1)
add("primary-not-json", _transcribe_with(primary=lambda _r: (200, b"<html>oops</html>")), exits=[1], notifications=1,
    csv_rows=1)
add("primary-down", _transcribe_with(primary=DOWN), exits=[1], notifications=1, requests={"secondary": 1, "polish": 0},
    csv_rows=1)
add("primary-timeout", _transcribe_with(primary=Fake(asr_reply(LONG_PRIMARY), held=True), rows={"asr-timeout-s": "1"}),
    exits=[1], notifications=1, csv_rows=1)
add("primary-bad-status-line", _transcribe_with(primary=lambda _r: RawReply(b"garbage status line\r\n")), exits=[1],
    notifications=0, requests={"secondary": 1, "polish": 0}, csv_rows=0)
add("secondary-down", _transcribe_with(secondary=DOWN), requests={"primary": 1, "polish": 1}, notifications=1, **OK)
add("secondary-down-short", _transcribe_with(asr_reply(FOURTEEN), secondary=DOWN), requests={"polish": 0},
    notifications=1, **OK)
add("secondary-down-silence", _transcribe_with(asr_reply("."), secondary=DOWN), requests={"polish": 0},
    notifications=1, **OK)
add("phonemes", _transcribe_with(phoneme=asr_reply(PHONEMES), rows={"phoneme-service-state": "on"}),
    requests={"primary": 1, "secondary": 1, "phoneme": 1, "polish": 1}, notifications=0, **OK)
add("phonemes-500", _transcribe_with(phoneme=lambda _r: (500, {"error": "zipa"})), requests={"phoneme": 1, "polish": 1},
    notifications=1, **OK)
add("polish-off-primary", _transcribe_with(asr_reply(TRADITIONAL), rows={"polish": "off"}),
    requests={"primary": 1, "secondary": 0, "polish": 0}, notifications=0, **OK)
add("polish-off-secondary", _transcribe_with(secondary=asr_reply("這個 secondary 測試"),
                                             rows={"polish": "off", "single-asr": "secondary-asr"}),
    requests={"primary": 0, "secondary": 1, "polish": 0}, **OK)
add("polish-off-single-asr-fails", _transcribe_with(primary=lambda _r: (503, {"error": "busy"}), rows={"polish": "off"}),
    exits=[1], notifications=1, csv_rows=1)
add("polish-off-silence", _transcribe_with(asr_reply("。"), rows={"polish": "off"}), notifications=0, **OK)
add("digital-silence", _transcribe_with(kind="zeros"), exits=[1], notifications=1,
    requests={"primary": 0, "secondary": 0, "polish": 0}, csv_rows=1)
add("digital-silence-polish-off", _transcribe_with(kind="zeros", rows={"polish": "off"}), exits=[1], notifications=1,
    csv_rows=1)
add("empty-wav", _transcribe_with(kind="empty"), exits=[1], notifications=1, csv_rows=1)
add("leading-clipping-trimmed", _transcribe_with(kind="clipping"), requests=ALL_ON, **OK)
add("stereo-wav", _transcribe_with(kind="stereo"), requests=ALL_ON, **OK)
add("8-bit-wav", _transcribe_with(kind="u8"), requests=ALL_ON, **OK)
add("not-a-wav", _transcribe_with(kind="garbage"), exits=[1], requests={"primary": 0}, csv_rows=0)
add("long-two-pieces", _transcribe_with(kind="long"), requests={"primary": 2, "secondary": 2, "polish": 1}, **OK)
add("long-piece-retried-and-failed",
    _transcribe_with(secondary=after_first((200, {"text": SECONDARY}), lambda _r: (500, {"error": "crashed"})),
                     kind="long"),
    requests={"primary": 2, "secondary": 5, "polish": 1}, notifications=1, **OK)
add("long-polish-timeout-grows-with-text",
    _transcribe_with(polish=Fake(polish_reply(POLISHED), held=True), kind="long",
                     rows={"long-polish-base-s": "0.5", "long-polish-s-per-char": "0.01"}),
    notifications=1, **OK)


@scenario("api-key-file-missing", requests={"polish": 0}, notifications=1, **OK)
def _(run):
    services(run, rows={"api-key-file": str(run.inputs / "no-such-key")})
    transcribe(run)


@scenario("api-key-file-empty", requests={"polish": 0}, notifications=1, **OK)
def _(run):
    services(run, rows={"api-key-file": str(run.write("empty-key", " \n"))})
    transcribe(run)


@scenario("recording-missing", exits=[1], requests={"primary": 0}, csv_rows=0)
def _(run):
    services(run)
    transcribe(run, run.inputs / "missing.wav")


@scenario("not-set-up", exits=[1], csv_rows=0)
def _(run):
    transcribe(run)


@scenario("settings-db-damaged", exits=[1, 1], csv_rows=0)
def _(run):
    run.root.mkdir()
    (run.root / "settings.db").write_bytes(b"this is not an SQLite database, it is twenty bytes or more")
    transcribe(run)
    run.votype("settings", "show")


@scenario("override-url-invalid", exits=[1, 1], requests={"primary": 0})
def _(run):
    services(run)
    transcribe(run, wav(run), "--primary-asr", "ftp://example.org/v1")
    transcribe(run, wav(run), "--polishing-endpoint", "http://exa mple/v1")


@scenario("overrides-name-the-services", requests={"primary": 1, "secondary": 1, "polish": 1}, **OK)
def _(run):
    """The stored services are down (Polish on, a stored model and key); the flags name working ones (this run
    only), and --secondary-asr turns the secondary ASR service on."""
    run.store(settings_db.full_rows({
        "primary-asr": run.closed("stored-primary"), "secondary-asr": run.closed("stored-secondary"),
        "polishing-endpoint": run.closed("stored-polish"), "polish": "on", "polishing-model": "stored-model",
        "api-key-file": str(run.write("stored-key", "stored-key\n"))}))
    key = run.write("flag-key", "flag-key\n")
    urls = {name: run.service(name, reply) for name, reply in (
        ("primary", asr_reply(LONG_PRIMARY)), ("secondary", asr_reply(SECONDARY)),
        ("polish", openai_endpoint(POLISHED, ["flag-model"])))}
    transcribe(run, wav(run), "--primary-asr", urls["primary"], "--secondary-asr", urls["secondary"],
               "--polishing-endpoint", urls["polish"], "--polishing-model", "flag-model", "--api-key-file", key)


@scenario("csv-older-header-upgraded", exits=[0], csv_rows=2)
def _(run):
    services(run)
    run.root.joinpath("transcriptions.csv").write_bytes(
        b"timestamp,audio_path,primary_asr,secondary_asr,polished,post_processor\r\n"
        b'2000-01-01 00:00:00,/old/recording.wav,"old, text",,"line\r\nbreak",gemini\r\n')
    transcribe(run)


@scenario("csv-not-writable", notifications=1, exits=[0], csv_rows=0)
def _(run):
    services(run)
    (run.root / "transcriptions.csv").mkdir()
    transcribe(run)


# --- settings and the commands without a daemon ----------------------------------------------------

def _models(*ids):
    return openai_endpoint(POLISHED, list(ids))


@scenario("settings-show", exits=[0], requests={"primary": 0, "polish": 0})
def _(run):
    services(run, phoneme=asr_reply(PHONEMES), rows={"asr-timeout-s": "2.5"})
    run.votype("settings", "show")


@scenario("settings-show-not-set-up", exits=[1])
def _(run):
    run.votype("settings", "show")


@scenario("settings-set-model", exits=[0, 0], requests={"primary": 1, "secondary": 1, "polish": 1})
def _(run):
    services(run, polish=_models(MODEL, "other-model"))
    run.votype("settings", "set", "polishing-model", "other-model")
    run.votype("settings", "show")


@scenario("settings-set-model-not-offered", exits=[1], requests={"polish": 1})
def _(run):
    services(run, polish=_models(MODEL, "gpt-x"))
    run.votype("settings", "set", "polishing-model", "no-such-model")


@scenario("settings-set-timeouts", exits=[1, 0, 0, 0, 1, 0], requests={"primary": 3})
def _(run):
    services(run)
    run.votype("settings", "set", "asr-timeout-s", "abc")
    run.votype("settings", "set", "polish-timeout-s", "2.50")
    run.votype("settings", "set", "asr-timeout-s-per-audio-s", "0")
    run.votype("settings", "set", "long-polish-base-s", "")
    run.votype("settings", "set", "asr-timeout-s", "0")
    run.votype("settings", "show")


@scenario("settings-set-checks-fail", exits=[1, 1], requests={"primary": 2})
def _(run):
    services(run, secondary=OFF, polish=lambda _r: (401, {"error": "bad key"}))
    run.store(settings_db.read_rows(run.root) | {"secondary-asr": run.closed("secondary")})
    run.votype("settings", "set", "secondary-asr-state", "on")
    run.votype("settings", "set", "polishing-model", MODEL)


@scenario("settings-set-bad-values", exits=[2, 1, 1, 1, 1], requests={"primary": 0})
def _(run):
    services(run)
    run.votype("settings", "set", "tertiary-asr", "http://127.0.0.1:1/v1", mentions=("tertiary-asr",))
    run.votype("settings", "set", "single-asr", "third-asr")
    run.votype("settings", "set", "polish", "maybe")
    run.votype("settings", "set", "primary-asr", "localhost:9")
    run.votype("settings", "set", "api-key-file", "  ")


@scenario("settings-first-primary", exits=[1, 0, 0], requests={"primary": 1})
def _(run):
    url = run.service("primary", asr_reply(""))
    run.votype("settings", "set", "polish", "on")
    run.votype("settings", "set", "primary-asr", url)
    run.votype("settings", "show")


@scenario("settings-api-key-file-in-home", exits=[0], requests={"polish": 1})
def _(run):
    services(run)
    (run.home / "my-key").write_text("home-key\n")
    run.votype("settings", "set", "api-key-file", "~/my-key")


@scenario("settings-polish-on-incomplete", exits=[1], requests={"primary": 0})
def _(run):
    services(run, rows={"api-key-file": "", "polishing-model": ""})
    run.votype("settings", "set", "secondary-asr-state", "off")


@scenario("settings-models-and-asr", exits=[0, 0, 0])
def _(run):
    asr_models = lambda r: models_reply(["sensevoice-small"])(r) if r.method == "GET" else asr_reply("x")(r)
    secondary = lambda r: (404, {"error": "no models"}) if r.method == "GET" else asr_reply("y")(r)
    services(run, primary=asr_models, secondary=secondary,
             polish=_models(MODEL, "a-model"), rows={"polish": "off"})
    run.votype("settings", "models")
    run.votype("settings", "asr")
    run.votype("settings", "set", "single-asr", "secondary-asr")


@scenario("commands-without-a-daemon", exits=[0, 1, 0, 1, 1, 1])
def _(run):
    services(run)
    run.votype("--version", root=False)
    run.votype("status")
    run.votype("kill")
    run.votype("stop")
    run.votype("start")
    run.votype("settings", "page")


# --- the daemon in a RealSession -------------------------------------------------------------------

def _typed_daemon(run: Run, **service_args) -> object:
    services(run, **service_args)
    log = run.paste_target()
    run.set_clipboard()
    return log


@scenario("daemon-dictation", daemon=True, exits=[1, 0, 1, 0, 0, 0, 0, 0, 0, 0],
          requests={"primary": 2, "secondary": 2, "polish": 2}, notifications=1, typed=2, csv_rows=2,
          recordings=2)
def _(run):
    log = _typed_daemon(run)
    run.votype("status")
    run.start_daemon()
    run.votype("status")
    run.votype("stop")  # refused: nothing is being recorded
    run.dictate("start", "stop")
    run.dictate("toggle", "toggle")
    run.votype("status")
    run.votype("kill")
    run.votype("kill")
    run.read_typed(log, 2)
    run.read_clipboard()


@scenario("daemon-failures", daemon=True, exits=[0, 0, 0], requests={"primary": 1, "polish": 1}, notifications=2,
          typed=1, csv_rows=1)
def _(run):
    log = _typed_daemon(run, secondary=DOWN, polish=lambda _r: (500, {"error": "boom"}))
    run.start_daemon()
    run.dictate()
    run.votype("kill")
    run.read_typed(log, 1)
    run.read_clipboard()


@scenario("daemon-target-frozen-during-paste", daemon=True, exits=[0, 0, 0],
          requests={"primary": 1, "secondary": 1, "polish": 1}, notifications=0, typed=1, csv_rows=1, recordings=1)
def _(run):
    """The focused window answers nothing (SIGSTOP) from before the Recording until the daemon is idle again: it
    handles the paste key press only after votype is done, so whatever both builds leave on the clipboard by then
    (bd voice_input-dhw.9) is what it pastes."""
    log = _typed_daemon(run)
    window_pid = int(run.session.run("xdotool", "getactivewindow", "getwindowpid"))
    run.start_daemon()
    os.kill(window_pid, signal.SIGSTOP)
    try:
        run.dictate()
    finally:
        os.kill(window_pid, signal.SIGCONT)
    run.read_typed(log, 1)
    run.read_clipboard()
    run.votype("kill")


@scenario("daemon-internal-error", daemon=True, full_only=True, exits=[0, 0, 0, 0, 0], notifications=1, typed=1,
          csv_rows=1)
def _(run):
    log = _typed_daemon(run, primary=after_first(RawReply(b"garbage status line\r\n"), asr_reply(LONG_PRIMARY)))
    run.start_daemon()
    run.dictate(row=False)
    run.dictate()
    run.votype("kill")
    run.read_typed(log, 1)


@scenario("daemon-not-set-up", daemon=True, full_only=True, exits=[1, 0, 0], notifications=1, csv_rows=0)
def _(run):
    run.start_daemon()
    run.votype("toggle")
    run.votype("status")
    run.votype("kill")


@scenario("daemon-started-by-the-hotkey", daemon=True, full_only=True, exits=[0, 0, 0], notifications=2,
          timeout_s=120)
def _(run):
    services(run)
    run.votype("toggle", timeout=60)
    run.votype("status")
    run.votype("kill")


def _settled(read_bytes, quiet_s: float = 1.0):
    """A predicate true once the bytes read are not empty and did not change for `quiet_s` seconds. Kitty drops some
    control characters from a paste, so the count that arrives can be smaller than the count sent."""
    seen = {"bytes": None, "since": time.monotonic()}

    def settled() -> bool:
        now, current = time.monotonic(), read_bytes()
        if current != seen["bytes"]:
            seen.update(bytes=current, since=now)
        return bool(current) and now - seen["since"] >= quiet_s
    return settled


def type_into_kitty(run: Run, text: str) -> None:
    """A real Kitty (bracketed paste) focused, the daemon types `text` (the Polish output) into it: extra["kitty"]
    is every paste its program got (one per piece) and any byte outside a paste."""
    services(run, primary=asr_reply("这" * math.ceil(len(text) / 2)), polish=polish_reply(text))
    kitty = start_kitty(run.session, run.dir, f"kitty-{run.dir.name[-12:]}")
    try:
        run.start_daemon()
        run.dictate()
        run.wait(_settled(kitty.first.received_bytes), 15, "Kitty's program got everything")
        run.votype("kill")
    finally:
        pastes, outside = split_pastes(kitty.first.received_bytes())
        run.extra["kitty"] = {"pastes": [p.decode("utf-8", "replace") for p in pastes if p],
                              "outside": outside.decode("utf-8", "replace")}
        stop_process_group(kitty.process)
        run.session.processes.remove(kitty.process)


def _several(count: int) -> bool:
    """more than four pieces (the text is over 4 KiB)"""
    return count > 4


@scenario("daemon-types-into-kitty", daemon=True, exits=[0, 0, 0], requests={"polish": 1}, csv_rows=1,
          kitty_pastes=_several, timeout_s=120)
def _(run):
    type_into_kitty(run, LONG_MIXED_TEXT)
