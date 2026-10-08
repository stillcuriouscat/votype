"""R7: when the Phoneme service is on, its IPA phonemes go into the Polish request.

The Recording goes to the Phoneme service at the same time as to the ASR services, as the same
transcription request (POST /audio/transcriptions, its model zipa-small-crctc-ns-700k). Its reply
is added to the Polish request exactly as option C of the A/B test the user decided on
(2026-10-04/05, 95 real Recordings, English-term recall 75% -> 79%): a last user-message line
"Phonemes (IPA): ..." and a note appended to the system prompt. A long Recording sends each piece,
and the pieces' phonemes are joined like the Transcript.

The Phoneme service is off unless the user turns it on in Settings. When it is off, nothing is sent
to it; when it fails, Polish runs without phonemes and the failure is reported once.

Black-box: votype runs as a process (tests/votype_cmd.py) inside a RealSession; notifications are read
back from the session bus, the daemon records the virtual microphone and types into a GTK window.
"""

import time
from pathlib import Path

import pytest

from tests import settings_db, votype_cmd
from tests.blackbox_daemon import daemons  # noqa: F401 - fixture
from tests.fake_http import LONG_PRIMARY, asr_reply, polish_reply
from tests.real_session import tone, wait_for, write_wav
from tests.thin.test_long_recordings import (FakeAsr, FakePolish, long_recording,  # noqa: F401 - fixture
                                             ONE_PIECE_RETRIES_RUN_S, TWO_PIECES_RETRIES_RUN_S, run_limit,
                                             secondary_asr, sentences, user_message, whole)
from tests.transcribe_run import csv_records

IPA = "ʈʂɤikɤnixaɪjɑʊtsaɪkeɪwɔtɕjɛ"
# The system prompt note of A/B option C (stage2.py PHONEME_NOTE), word for word.
PHONEME_NOTE = ("The user message may end with a line \"Phonemes (IPA):\" — what a separate phone recognizer heard, "
                "without tones and without word boundaries. Use it only as evidence of how the words were pronounced "
                "(especially English terms); never copy IPA into the output.")
PHONEME_MODEL = "zipa-small-crctc-ns-700k"
RESOURCES = votype_cmd.REPO_ROOT / "votype" / "resources"
PASTE_TARGET = Path(__file__).with_name("paste_target.py")  # a GTK text box mirrored into a file
SYSTEM_PYTHON = "/usr/bin/python3"  # has PyGObject
TARGET_TITLE = "votype-paste-target"
SETTLE_TIMEOUT_S = 15.0


def resource_system_prompt() -> str:
    """The system prompt without phonemes: the merge prompt and the Term list from votype's resource files."""
    prompt = (RESOURCES / "polish-system.txt").read_text(encoding="utf-8").strip()
    terms = (RESOURCES / "terms.txt").read_text(encoding="utf-8").strip()
    return f"{prompt}\n\n术语表（出现时按此拼写）：\n{terms}\n"


def system_prompt(request) -> str:
    return request.json()["messages"][0]["content"]


def polish_posts(polishing) -> list:
    return [request for request in polishing.requests if request.method == "POST"]


@pytest.fixture
def session(real_desktop):
    return real_desktop


def on_off(on: bool) -> str:
    return settings_db.ON if on else settings_db.OFF


@pytest.fixture
def services(fake_service):
    """Factory: services(phoneme_reply=asr_reply(IPA), phoneme_on=True, ...) -> (primary, secondary, polishing,
    phoneme) fakes, stored in Settings as they are; primary and secondary answer LONG_PRIMARY / "secondary text"."""

    def start(config_root, api_key_file, phoneme_reply=None, phoneme_on=True, phoneme_url=None,
              primary_reply=None, polish_enabled=True, phoneme_delay_s=0.0, asr_delay_s=0.0):
        primary = fake_service(primary_reply or asr_reply(LONG_PRIMARY), delay_s=asr_delay_s)
        secondary = fake_service(asr_reply("secondary text"), delay_s=asr_delay_s)
        polishing = fake_service(polish_reply("打好的字。"))
        phoneme = fake_service(phoneme_reply or asr_reply(IPA), delay_s=phoneme_delay_s)
        settings_db.write_rows(config_root, settings_db.all_on_rows(
            primary.base_url, secondary.base_url, polishing.base_url, api_key_file,
            phoneme_service=phoneme_url or phoneme.base_url, phoneme_service_state=on_off(phoneme_on),
            polish=on_off(polish_enabled)))
        return primary, secondary, polishing, phoneme

    return start


@pytest.fixture
def transcribe(session):
    """Factory: transcribe(config_root, recording, *args, timeout=30) -> CompletedProcess of
    `votype --root R transcribe WAV ARGS...` (the stored Settings, no service flags) in the RealSession."""

    def run(config_root, recording, *args, timeout=votype_cmd.DEFAULT_TIMEOUT_S):
        return votype_cmd.run("--root", config_root, "transcribe", recording, *args, env=session.env,
                              timeout=timeout)

    return run


def notifications_and_log(session, config_root) -> tuple[list, bool]:
    """(the notification bodies on the session bus so far, whether errors.log exists)."""
    return [n.body for n in session.notifications_before_barrier()], (config_root / "errors.log").exists()


# --- option C in the Polish request -------------------------------------------------

def test_phonemes_go_into_the_polish_request_as_option_c(services, transcribe, config_root, api_key_file,
                                                         recording):
    _primary, _secondary, polishing, _phoneme = services(config_root, api_key_file)

    result = transcribe(config_root, recording)

    assert result.returncode == 0
    assert result.stdout == "打好的字。\n"
    (request,) = polish_posts(polishing)
    assert user_message(request) == (f"Chinese ASR: {LONG_PRIMARY}\nEnglish ASR: secondary text\n"
                                     f"Phonemes (IPA): {IPA}")
    assert system_prompt(request) == resource_system_prompt() + "\n\n" + PHONEME_NOTE


def test_phoneme_request_is_the_asr_request_for_the_same_audio(services, transcribe, config_root, api_key_file,
                                                              recording):
    primary, _secondary, _polishing, phoneme = services(config_root, api_key_file)

    assert transcribe(config_root, recording).returncode == 0

    (request,) = phoneme.requests
    assert (request.method, request.path) == ("POST", "/v1/audio/transcriptions")
    fields = request.multipart_fields()
    assert fields["model"] == PHONEME_MODEL.encode()
    assert fields["file"] == primary.requests[0].multipart_fields()["file"]  # the trimmed Recording, as sent to ASR


def test_phoneme_service_is_asked_at_the_same_time_as_the_asr_services(services, transcribe, config_root,
                                                                      api_key_file, recording):
    primary, secondary, _polishing, phoneme = services(config_root, api_key_file, asr_delay_s=1.0,
                                                       phoneme_delay_s=1.0)

    started = time.monotonic()
    assert transcribe(config_root, recording).returncode == 0

    assert time.monotonic() - started < 1.8  # one second of waiting, not two
    arrivals = [service.requests[0].received_at for service in (primary, secondary, phoneme)]
    assert max(arrivals) < min(arrivals) + 1.0  # all three asked before the first delay was over


def test_secondary_off_keeps_the_phonemes(services, transcribe, config_root, api_key_file, recording):
    _primary, _secondary, polishing, _phoneme = services(config_root, api_key_file)
    settings_db.update_rows(config_root, {settings_db.SECONDARY_ASR_STATE: settings_db.OFF})

    assert transcribe(config_root, recording).returncode == 0

    (request,) = polish_posts(polishing)
    assert user_message(request) == f"Chinese ASR: {LONG_PRIMARY}\nPhonemes (IPA): {IPA}"


@pytest.mark.parametrize("reply", ["", "  \n"])
def test_empty_phonemes_add_nothing(session, services, transcribe, config_root, api_key_file, recording, reply):
    _primary, _secondary, polishing, _phoneme = services(config_root, api_key_file, phoneme_reply=asr_reply(reply))

    assert transcribe(config_root, recording).returncode == 0

    (request,) = polish_posts(polishing)
    assert user_message(request) == f"Chinese ASR: {LONG_PRIMARY}\nEnglish ASR: secondary text"
    assert system_prompt(request) == resource_system_prompt()
    assert notifications_and_log(session, config_root) == ([], False)


# --- off -----------------------------------------------------------------------------

def test_phoneme_service_off_gets_no_request_and_polish_has_no_phonemes(session, services, transcribe, config_root,
                                                                       api_key_file, recording):
    _primary, _secondary, polishing, phoneme = services(config_root, api_key_file, phoneme_on=False)

    assert transcribe(config_root, recording).returncode == 0

    assert phoneme.requests == []
    (request,) = polish_posts(polishing)
    assert user_message(request) == f"Chinese ASR: {LONG_PRIMARY}\nEnglish ASR: secondary text"
    assert system_prompt(request) == resource_system_prompt()
    assert notifications_and_log(session, config_root) == ([], False)


def test_polish_off_does_not_ask_the_phoneme_service(services, transcribe, config_root, api_key_file, recording):
    primary, _secondary, polishing, phoneme = services(config_root, api_key_file, polish_enabled=False)

    result = transcribe(config_root, recording)

    assert result.returncode == 0
    assert phoneme.requests == []
    assert polishing.requests == []
    assert len(primary.requests) == 1 and result.stdout == LONG_PRIMARY + "\n"  # the Polish-off path ran


# --- failure: Polish without phonemes, reported once ----------------------------------

@pytest.mark.parametrize("failure", ["http_500", "no_text", "unreachable"])
def test_failing_phoneme_service_polishes_without_phonemes_reported_once(
        session, services, transcribe, config_root, api_key_file, recording, closed_port_url, failure):
    replies = {"http_500": lambda _request: (500, {"error": "zipa boom"}),
               "no_text": lambda _request: (200, {"phonemes": IPA})}
    _primary, _secondary, polishing, _phoneme = services(
        config_root, api_key_file, phoneme_reply=replies.get(failure),
        phoneme_url=closed_port_url if failure == "unreachable" else None)

    result = transcribe(config_root, recording)

    assert result.returncode == 0
    assert result.stdout == "打好的字。\n"
    (request,) = polish_posts(polishing)
    assert user_message(request) == f"Chinese ASR: {LONG_PRIMARY}\nEnglish ASR: secondary text"
    assert system_prompt(request) == resource_system_prompt()
    (body,) = [n.body for n in session.notifications_before_barrier()]
    assert body.startswith("Phoneme service failed: ")
    assert body.endswith("Polishing without phonemes.")


def test_failed_phonemes_are_named_in_the_training_data(services, transcribe, config_root, api_key_file,
                                                       recording):
    services(config_root, api_key_file, phoneme_reply=lambda _request: (500, {"error": "zipa boom"}))

    transcribe(config_root, recording)

    (row,) = csv_records(config_root)
    assert (row["polished"], row["post_processor"], row["failed_step"]) == ("打好的字。", "test-model", "phonemes")


def test_failing_phoneme_service_with_a_short_transcript_types_it_as_is(session, services, transcribe, config_root,
                                                                        api_key_file, recording):
    _primary, _secondary, polishing, _phoneme = services(
        config_root, api_key_file, primary_reply=asr_reply("好的"),
        phoneme_reply=lambda _request: (500, {"error": "zipa boom"}))

    result = transcribe(config_root, recording)

    assert result.returncode == 0
    assert result.stdout == "好的\n"
    assert polishing.requests == []
    (body,) = [n.body for n in session.notifications_before_barrier()]
    assert body.endswith("Typing the short primary ASR text as is.")


def test_slow_phoneme_service_does_not_delay_a_recording_beyond_its_timeout(session, services, transcribe,
                                                                           config_root, api_key_file, recording):
    services(config_root, api_key_file, phoneme_delay_s=3.0)
    settings_db.update_rows(config_root, {"asr-timeout-s": "0.5"})

    started = time.monotonic()
    result = transcribe(config_root, recording)

    assert time.monotonic() - started < 2.5
    assert result.returncode == 0
    assert result.stdout == "打好的字。\n"
    (body,) = [n.body for n in session.notifications_before_barrier()]
    assert "Phoneme service failed" in body


# --- long Recordings: per piece, joined like the Transcript ------------------------------

def ipa_of(k: int) -> str:
    return f"ʈʂɤ{k}ŋ"  # ends in a non-ASCII letter: joined without a space, like Chinese text


@pytest.fixture
def long_services(fake_service, config_root, api_key_file):
    """Factory: long_services(phoneme=FakeAsr(text=ipa_of)) -> (primary, polishing, phoneme) (fake, service)."""

    def start(phoneme=None, primary=None):
        fakes = [primary or FakeAsr(), secondary_asr(), FakePolish(), phoneme or FakeAsr(text=ipa_of, silence="a")]
        primary_s, secondary_s, polishing_s, phoneme_s = (fake_service(fake) for fake in fakes)
        settings_db.write_rows(config_root, settings_db.all_on_rows(
            primary_s.base_url, secondary_s.base_url, polishing_s.base_url, api_key_file,
            phoneme_service=phoneme_s.base_url, phoneme_service_state=settings_db.ON))
        return (fakes[0], primary_s), (fakes[2], polishing_s), (fakes[3], phoneme_s)

    return start


def phoneme_line(polishing) -> str:
    (request,) = polishing[1].requests
    lines = user_message(request).split("\n")
    assert lines[-1].startswith("Phonemes (IPA): ")
    return lines[-1].removeprefix("Phonemes (IPA): ")


def test_long_recording_sends_each_piece_and_joins_the_phonemes_in_order(session, long_services, long_recording,
                                                                        transcribe, config_root):
    recording = long_recording(sentences(110))  # 617 s: 3 pieces
    primary, polishing, phoneme = long_services()

    result = transcribe(config_root, recording)

    assert result.returncode == 0
    assert result.stdout == f"【{whole(range(110))}】\n"
    assert len(phoneme[0].durations) == 3 and max(phoneme[0].durations) <= 290.0
    assert phoneme[0].durations == primary[0].durations  # the same pieces
    assert phoneme_line(polishing) == "".join(ipa_of(k) for k in range(110))
    assert notifications_and_log(session, config_root) == ([], False)


def test_silent_piece_adds_no_phonemes(long_services, long_recording, transcribe, config_root):
    """In a pause ZIPA may answer "a" (asr-services README, known behaviour): a piece whose primary text
    is silence adds nothing, as for the secondary text."""
    recording = long_recording(sentences(10) + [("pause", 600.0)] + sentences(10, first=10))
    _primary, polishing, phoneme = long_services()

    assert transcribe(config_root, recording).returncode == 0

    assert len(phoneme[0].durations) == 3
    assert phoneme_line(polishing) == "".join(ipa_of(k) for k in range(20))


@run_limit(ONE_PIECE_RETRIES_RUN_S)
def test_phonemes_failing_for_one_piece_polishes_with_the_others(session, long_services, long_recording,
                                                                 transcribe, config_root):
    recording = long_recording(sentences(60))  # 2 pieces
    _primary, polishing, phoneme = long_services(phoneme=FakeAsr(text=ipa_of, fail_for={55}))

    result = transcribe(config_root, recording, timeout=ONE_PIECE_RETRIES_RUN_S)  # real retry delays: +7 s

    assert result.returncode == 0
    assert result.stdout == f"【{whole(range(60))}】\n"
    line = phoneme_line(polishing)
    assert line.startswith(ipa_of(0)) and ipa_of(55) not in line
    assert phoneme[0].tries_of(55) == 4  # retried like an ASR request for a piece
    (body,) = [n.body for n in session.notifications_before_barrier()]
    assert "Phoneme service failed for 1 of 2 pieces" in body
    assert body.endswith("Polishing without the phonemes of those pieces.")


@run_limit(TWO_PIECES_RETRIES_RUN_S)
def test_phonemes_failing_for_every_piece_polishes_without_phonemes(session, long_services, long_recording,
                                                                    transcribe, config_root):
    recording = long_recording(sentences(60))
    _primary, polishing, _phoneme = long_services(phoneme=FakeAsr(text=ipa_of, fail_for=set(range(60))))

    result = transcribe(config_root, recording, timeout=TWO_PIECES_RETRIES_RUN_S)  # real retry delays: +14 s

    assert result.returncode == 0
    (request,) = polishing[1].requests
    assert "Phonemes (IPA)" not in user_message(request)
    assert system_prompt(request) == resource_system_prompt()
    (body,) = [n.body for n in session.notifications_before_barrier()]
    assert body.endswith("Polishing without phonemes.")


# --- the daemon: a change in Settings applies to the next Recording ------------------------

def test_turning_the_phoneme_service_on_applies_to_the_next_recording(session, daemons, fake_service, config_root,
                                                                     api_key_file, tmp_path):
    """The real daemon records the virtual microphone with the real pw-record and types into a GTK window
    with the real xdotool/xclip; it reads the changed Settings row for the next Recording."""
    typed_file = tmp_path / "typed.txt"
    session.open_focused([SYSTEM_PYTHON, str(PASTE_TARGET), TARGET_TITLE, str(typed_file)], TARGET_TITLE)
    primary, secondary = fake_service(asr_reply(LONG_PRIMARY)), fake_service(asr_reply("secondary text"))
    polishing, phoneme = fake_service(polish_reply("打好的字。")), fake_service(asr_reply(IPA))
    settings_db.write_rows(config_root, settings_db.all_on_rows(primary.base_url, secondary.base_url,
                                                                polishing.base_url, api_key_file))
    daemon = daemons(config_root, env=session.env)
    speech = write_wav(tmp_path / "speech.wav", tone(1.0, 8000))  # 1 s of 440 Hz

    def toggle_round(typed_after: str) -> None:
        assert daemon.votype("toggle").returncode == 0
        daemon.wait_status("recording")
        session.play(speech, into=daemon.recording())
        assert daemon.votype("toggle").returncode == 0
        daemon.wait_status("idle", timeout_s=SETTLE_TIMEOUT_S)
        wait_for(lambda: typed_file.exists() and typed_file.read_text(encoding="utf-8") == typed_after,
                 timeout_s=5.0)

    toggle_round("打好的字。")
    settings_db.update_rows(config_root, {settings_db.PHONEME_SERVICE: phoneme.base_url,
                                          settings_db.PHONEME_SERVICE_STATE: settings_db.ON})
    toggle_round("打好的字。打好的字。")

    first, second = polish_posts(polishing)
    assert "Phonemes (IPA)" not in user_message(first)
    assert user_message(second).endswith(f"\nPhonemes (IPA): {IPA}")
    assert len(phoneme.requests) == 1
    assert notifications_and_log(session, config_root) == ([], False)


# --- the transcribe command -----------------------------------------------------------------

def test_transcribe_phoneme_service_flag_turns_it_on_for_one_run(services, transcribe, config_root, api_key_file,
                                                                recording, fake_service):
    _primary, _secondary, polishing, stored_phoneme = services(config_root, api_key_file, phoneme_on=False)
    flagged = fake_service(asr_reply(IPA))
    stored = settings_db.read_rows(config_root)

    assert transcribe(config_root, recording, "--phoneme-service", flagged.base_url).returncode == 0

    assert len(flagged.requests) == 1 and stored_phoneme.requests == []
    assert user_message(polish_posts(polishing)[0]).endswith(f"\nPhonemes (IPA): {IPA}")
    assert settings_db.read_rows(config_root)[settings_db.PHONEME_SERVICE_STATE] == settings_db.OFF
    assert settings_db.read_rows(config_root) == stored  # the stored Settings unchanged
