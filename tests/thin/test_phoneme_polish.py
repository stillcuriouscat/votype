"""R7: when the Phoneme service is on, its IPA phonemes go into the Polish request.

The Recording goes to the Phoneme service at the same time as to the ASR services, as the same
transcription request (POST /audio/transcriptions, its model zipa-small-crctc-ns-700k). Its reply
is added to the Polish request exactly as option C of the A/B test the user decided on
(2026-10-04/05, 95 real Recordings, English-term recall 75% -> 79%): a last user-message line
"Phonemes (IPA): ..." and a note appended to the system prompt. A long Recording sends each piece,
and the pieces' phonemes are joined like the Transcript.

The Phoneme service is off unless the user turns it on in Settings. When it is off, nothing is sent
to it; when it fails, Polish runs without phonemes and the failure is reported once.
"""

import time
from dataclasses import replace

import pytest

from tests.thin.conftest import LONG_PRIMARY, all_on, asr_reply, polish_reply, store
from tests.thin.test_daemon import start_daemon, toggle_round  # noqa: F401 - start_daemon is a fixture
from tests.thin.test_long_recordings import (FakeAsr, FakePolish, long_recording, no_retry_delay,  # noqa: F401
                                             records, secondary_asr, sentences, user_message, whole)
from votype import cli, polish, settings
from votype.config import ConfigRoot

IPA = "ʈʂɤikɤnixaɪjɑʊtsaɪkeɪwɔtɕjɛ"
# The system prompt note of A/B option C (stage2.py PHONEME_NOTE), word for word.
PHONEME_NOTE = ("The user message may end with a line \"Phonemes (IPA):\" — what a separate phone recognizer heard, "
                "without tones and without word boundaries. Use it only as evidence of how the words were pronounced "
                "(especially English terms); never copy IPA into the output.")
PHONEME_MODEL = "zipa-small-crctc-ns-700k"


def system_prompt(request) -> str:
    return request.json()["messages"][0]["content"]


def polish_posts(polishing) -> list:
    return [request for request in polishing.requests if request.method == "POST"]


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
        store(config_root, all_on(primary.base_url, secondary.base_url, polishing.base_url, api_key_file,
                                  phoneme_service=phoneme_url or phoneme.base_url, phoneme_service_on=phoneme_on,
                                  polish_enabled=polish_enabled))
        return primary, secondary, polishing, phoneme

    return start


def transcribe(config_root, recording) -> int:
    return cli.main(["--root", str(config_root), "transcribe", str(recording)])


# --- option C in the Polish request -------------------------------------------------

def test_phonemes_go_into_the_polish_request_as_option_c(services, config_root, api_key_file, recording, capsys):
    _primary, _secondary, polishing, _phoneme = services(config_root, api_key_file)

    assert transcribe(config_root, recording) == 0

    assert capsys.readouterr().out == "打好的字。\n"
    (request,) = polish_posts(polishing)
    assert user_message(request) == (f"Chinese ASR: {LONG_PRIMARY}\nEnglish ASR: secondary text\n"
                                     f"Phonemes (IPA): {IPA}")
    assert system_prompt(request) == polish.default_system_prompt() + "\n\n" + PHONEME_NOTE


def test_phoneme_request_is_the_asr_request_for_the_same_audio(services, config_root, api_key_file, recording,
                                                              capsys):
    primary, _secondary, _polishing, phoneme = services(config_root, api_key_file)

    assert transcribe(config_root, recording) == 0

    (request,) = phoneme.requests
    assert (request.method, request.path) == ("POST", "/v1/audio/transcriptions")
    fields = request.multipart_fields()
    assert fields["model"] == PHONEME_MODEL.encode()
    assert fields["file"] == primary.requests[0].multipart_fields()["file"]  # the trimmed Recording, as sent to ASR


def test_phoneme_service_is_asked_at_the_same_time_as_the_asr_services(services, config_root, api_key_file,
                                                                      recording, capsys):
    services(config_root, api_key_file, asr_delay_s=1.0, phoneme_delay_s=1.0)

    started = time.monotonic()
    assert transcribe(config_root, recording) == 0

    assert time.monotonic() - started < 1.8  # one second of waiting, not two


def test_secondary_off_keeps_the_phonemes(services, config_root, api_key_file, recording, capsys):
    _primary, _secondary, polishing, _phoneme = services(config_root, api_key_file)
    store(config_root, replace(settings.load(ConfigRoot(config_root)), secondary_asr_on=False))

    assert transcribe(config_root, recording) == 0

    (request,) = polish_posts(polishing)
    assert user_message(request) == f"Chinese ASR: {LONG_PRIMARY}\nPhonemes (IPA): {IPA}"


@pytest.mark.parametrize("reply", ["", "  \n"])
def test_empty_phonemes_add_nothing(services, config_root, api_key_file, recording, reply, notifications, capsys):
    _primary, _secondary, polishing, _phoneme = services(config_root, api_key_file, phoneme_reply=asr_reply(reply))

    assert transcribe(config_root, recording) == 0

    (request,) = polish_posts(polishing)
    assert user_message(request) == f"Chinese ASR: {LONG_PRIMARY}\nEnglish ASR: secondary text"
    assert system_prompt(request) == polish.default_system_prompt()
    assert notifications == []


# --- off -----------------------------------------------------------------------------

def test_phoneme_service_off_gets_no_request_and_polish_has_no_phonemes(services, config_root, api_key_file,
                                                                       recording, notifications, capsys):
    _primary, _secondary, polishing, phoneme = services(config_root, api_key_file, phoneme_on=False)

    assert transcribe(config_root, recording) == 0

    assert phoneme.requests == []
    (request,) = polish_posts(polishing)
    assert user_message(request) == f"Chinese ASR: {LONG_PRIMARY}\nEnglish ASR: secondary text"
    assert system_prompt(request) == polish.default_system_prompt()
    assert notifications == []


def test_polish_off_does_not_ask_the_phoneme_service(services, config_root, api_key_file, recording, capsys):
    _primary, _secondary, polishing, phoneme = services(config_root, api_key_file, polish_enabled=False)

    assert transcribe(config_root, recording) == 0

    assert phoneme.requests == []
    assert polishing.requests == []


# --- failure: Polish without phonemes, reported once ----------------------------------

@pytest.mark.parametrize("failure", ["http_500", "no_text", "unreachable"])
def test_failing_phoneme_service_polishes_without_phonemes_reported_once(
        services, config_root, api_key_file, recording, closed_port_url, failure, notifications, capsys):
    replies = {"http_500": lambda _request: (500, {"error": "zipa boom"}),
               "no_text": lambda _request: (200, {"phonemes": IPA})}
    _primary, _secondary, polishing, _phoneme = services(
        config_root, api_key_file, phoneme_reply=replies.get(failure),
        phoneme_url=closed_port_url if failure == "unreachable" else None)

    assert transcribe(config_root, recording) == 0

    assert capsys.readouterr().out == "打好的字。\n"
    (request,) = polish_posts(polishing)
    assert user_message(request) == f"Chinese ASR: {LONG_PRIMARY}\nEnglish ASR: secondary text"
    assert system_prompt(request) == polish.default_system_prompt()
    assert len(notifications) == 1
    assert notifications[0][1].startswith("Phoneme service failed: ")
    assert notifications[0][1].endswith("Polishing without phonemes.")


def test_failed_phonemes_are_named_in_the_training_data(services, config_root, api_key_file, recording,
                                                       capsys):
    services(config_root, api_key_file, phoneme_reply=lambda _request: (500, {"error": "zipa boom"}))

    transcribe(config_root, recording)

    (row,) = records(config_root)
    assert (row["polished"], row["post_processor"], row["failed_step"]) == ("打好的字。", "test-model", "phonemes")


def test_failing_phoneme_service_with_a_short_transcript_types_it_as_is(services, config_root, api_key_file,
                                                                        recording, notifications, capsys):
    _primary, _secondary, polishing, _phoneme = services(
        config_root, api_key_file, primary_reply=asr_reply("好的"),
        phoneme_reply=lambda _request: (500, {"error": "zipa boom"}))

    assert transcribe(config_root, recording) == 0

    assert capsys.readouterr().out == "好的\n"
    assert polishing.requests == []
    assert len(notifications) == 1
    assert notifications[0][1].endswith("Typing the short primary ASR text as is.")


def test_slow_phoneme_service_does_not_delay_a_recording_beyond_its_timeout(services, config_root, api_key_file,
                                                                           recording, monkeypatch, notifications,
                                                                           capsys):
    monkeypatch.setattr("votype.asr.ASR_TIMEOUT_S", 0.5)
    services(config_root, api_key_file, phoneme_delay_s=3.0)

    started = time.monotonic()
    assert transcribe(config_root, recording) == 0

    assert time.monotonic() - started < 2.5
    assert capsys.readouterr().out == "打好的字。\n"
    assert len(notifications) == 1 and "Phoneme service failed" in notifications[0][1]


# --- long Recordings: per piece, joined like the Transcript ------------------------------

def ipa_of(k: int) -> str:
    return f"ʈʂɤ{k}ŋ"  # ends in a non-ASCII letter: joined without a space, like Chinese text


@pytest.fixture
def long_services(fake_service, config_root, api_key_file):
    """Factory: long_services(phoneme=FakeAsr(text=ipa_of)) -> (primary, polishing, phoneme) (fake, service)."""

    def start(phoneme=None, primary=None):
        fakes = [primary or FakeAsr(), secondary_asr(), FakePolish(), phoneme or FakeAsr(text=ipa_of, silence="a")]
        primary_s, secondary_s, polishing_s, phoneme_s = (fake_service(fake) for fake in fakes)
        store(config_root, all_on(primary_s.base_url, secondary_s.base_url, polishing_s.base_url, api_key_file,
                                  phoneme_service=phoneme_s.base_url, phoneme_service_on=True))
        return (fakes[0], primary_s), (fakes[2], polishing_s), (fakes[3], phoneme_s)

    return start


def phoneme_line(polishing) -> str:
    (request,) = polishing[1].requests
    lines = user_message(request).split("\n")
    assert lines[-1].startswith("Phonemes (IPA): ")
    return lines[-1].removeprefix("Phonemes (IPA): ")


def test_long_recording_sends_each_piece_and_joins_the_phonemes_in_order(long_services, long_recording,
                                                                        config_root, notifications, capsys):
    recording = long_recording(sentences(110))  # 617 s: 3 pieces
    primary, polishing, phoneme = long_services()

    assert transcribe(config_root, recording) == 0

    assert capsys.readouterr().out == f"【{whole(range(110))}】\n"
    assert len(phoneme[0].durations) == 3 and max(phoneme[0].durations) <= 290.0
    assert phoneme[0].durations == primary[0].durations  # the same pieces
    assert phoneme_line(polishing) == "".join(ipa_of(k) for k in range(110))
    assert notifications == []


def test_silent_piece_adds_no_phonemes(long_services, long_recording, config_root, capsys):
    """In a pause ZIPA may answer "a" (asr-services README, known behaviour): a piece whose primary text
    is silence adds nothing, as for the secondary text."""
    recording = long_recording(sentences(10) + [("pause", 600.0)] + sentences(10, first=10))
    _primary, polishing, phoneme = long_services()

    assert transcribe(config_root, recording) == 0

    assert len(phoneme[0].durations) == 3
    assert phoneme_line(polishing) == "".join(ipa_of(k) for k in range(20))


def test_phonemes_failing_for_one_piece_polishes_with_the_others(long_services, long_recording, config_root,
                                                                 notifications, capsys):
    recording = long_recording(sentences(60))  # 2 pieces
    _primary, polishing, phoneme = long_services(phoneme=FakeAsr(text=ipa_of, fail_for={55}))

    assert transcribe(config_root, recording) == 0

    assert capsys.readouterr().out == f"【{whole(range(60))}】\n"
    line = phoneme_line(polishing)
    assert line.startswith(ipa_of(0)) and ipa_of(55) not in line
    assert phoneme[0].tries_of(55) == 4  # retried like an ASR request for a piece
    assert len(notifications) == 1
    assert "Phoneme service failed for 1 of 2 pieces" in notifications[0][1]
    assert notifications[0][1].endswith("Polishing without the phonemes of those pieces.")


def test_phonemes_failing_for_every_piece_polishes_without_phonemes(long_services, long_recording, config_root,
                                                                    notifications, capsys):
    recording = long_recording(sentences(60))
    _primary, polishing, _phoneme = long_services(phoneme=FakeAsr(text=ipa_of, fail_for=set(range(60))))

    assert transcribe(config_root, recording) == 0

    (request,) = polishing[1].requests
    assert "Phonemes (IPA)" not in user_message(request)
    assert system_prompt(request) == polish.default_system_prompt()
    assert len(notifications) == 1
    assert notifications[0][1].endswith("Polishing without phonemes.")


# --- the daemon: a change in Settings applies to the next Recording ------------------------

def test_turning_the_phoneme_service_on_applies_to_the_next_recording(start_daemon, fake_service):  # noqa: F811
    under_test = start_daemon()
    phoneme = fake_service(asr_reply(IPA))
    toggle_round(under_test)
    root = ConfigRoot(under_test.root)
    store(root, replace(settings.load(root), phoneme_service=phoneme.base_url, phoneme_service_on=True))

    toggle_round(under_test)

    first, second = polish_posts(under_test.polishing)
    assert "Phonemes (IPA)" not in user_message(first)
    assert user_message(second).endswith(f"\nPhonemes (IPA): {IPA}")
    assert len(phoneme.requests) == 1
    assert under_test.typed == ["打好的字。", "打好的字。"]


# --- the transcribe command -----------------------------------------------------------------

def test_transcribe_phoneme_service_flag_turns_it_on_for_one_run(services, config_root, api_key_file, recording,
                                                                fake_service, capsys):
    _primary, _secondary, polishing, stored_phoneme = services(config_root, api_key_file, phoneme_on=False)
    flagged = fake_service(asr_reply(IPA))

    assert cli.main(["--root", str(config_root), "transcribe", str(recording),
                     "--phoneme-service", flagged.base_url]) == 0

    assert len(flagged.requests) == 1 and stored_phoneme.requests == []
    assert user_message(polish_posts(polishing)[0]).endswith(f"\nPhonemes (IPA): {IPA}")
    assert settings.load(ConfigRoot(config_root)).phoneme_service_on is False  # stored Settings unchanged
