"""Short Transcript: with Polish on, a primary text of fewer than 15 characters is typed without Polish.

Both ASR services still run and are awaited (the secondary text is kept as Training data), but
only the primary text decides. Characters are counted with len() of the stripped text: Chinese
characters, letters, digits, punctuation and spaces count 1 each. A primary text with no letter
or digit is silence: nothing is typed or reported, whatever the secondary says. Filler words are
kept and counted: only Polish removes them (tests/thin/test_no_filler_removal.py).

| primary text                    | Polish request | typed            | CSV polish |
|---------------------------------|----------------|------------------|------------|
| 15 characters or more           | yes            | the Polish reply | on         |
| 1-14 characters, a letter/digit | no             | the primary text | short      |
| no letter or digit ("", "。")   | no             | nothing          | on         |

votype runs as a process (`votype transcribe`) in a RealSession: its real notify-send reaches the session's
notification server, read back after a barrier (tests/real_session.py).
"""

import time

import pytest

from tests import settings_db
from tests.thin.conftest import asr_reply, polish_reply
from tests.transcribe_run import ERRORS_LOG, csv_records, run_transcribe, service_flags

POLISHED = "润色后的文本。"
HALLUCINATION = "謝謝觀看"  # what Whisper says on silence


@pytest.fixture
def services(fake_service):
    """Factory: services(primary, secondary=...) -> (primary, secondary, polishing) fake services."""

    def start(primary, secondary="a much longer secondary text that is never used", secondary_delay_s=0.0):
        return (fake_service(asr_reply(primary)),
                fake_service(asr_reply(secondary), delay_s=secondary_delay_s),
                fake_service(polish_reply(POLISHED)))

    return start


def run_cli(session, recording, config_root, api_key_file, primary, secondary, polishing, **rows):
    """settings.db: the three services on (and `rows` on top); the same services named by flags."""
    stored = settings_db.all_on_rows(primary.base_url, secondary.base_url, polishing.base_url, api_key_file,
                                     **rows)
    return run_transcribe(session, config_root, recording, rows=stored,
                          flags=service_flags(primary, secondary, polishing, api_key_file))


@pytest.mark.parametrize("primary,typed", [
    ("一二三四五六七八九十一二三四", "一二三四五六七八九十一二三四"),  # 14 Chinese characters
    ("用 Python 写代码", "用 Python 写代码"),  # 12: letters and spaces count 1 each
    ("OK, 我知道了。", "OK, 我知道了。"),  # 9: punctuation counts too
    ("好", "好"),
    ("7", "7"),
    ("  一二三四五六七八九十一二三四 \n", "一二三四五六七八九十一二三四"),  # counted after stripping
    ("好的\n可以", "好的 可以"),  # segment lines joined: a newline would press Enter
], ids=["14-chinese", "mixed-12", "punctuated-9", "one-char", "one-digit", "stripped-14", "two-lines"])
def test_short_primary_is_typed_as_is_without_polish(services, recording, config_root, api_key_file,
                                                     real_desktop, primary, typed):
    primary_service, secondary_service, polishing = services(primary)

    result = run_cli(real_desktop, recording, config_root, api_key_file, primary_service, secondary_service,
                     polishing)

    assert result.returncode == 0
    assert result.stdout == typed + "\n"
    assert polishing.requests == []
    assert len(primary_service.requests) == 1 and len(secondary_service.requests) == 1
    assert real_desktop.notifications_before_barrier() == []
    assert not (config_root / ERRORS_LOG).exists()


@pytest.mark.parametrize("primary", [
    "一二三四五六七八九十一二三四五",  # 15 Chinese characters
    "Use Python 写代码。",  # 15 mixed: 3 + 1 + 6 + 1 + 3 + 1
    "I use Python every day",
], ids=["15-chinese", "mixed-15", "english-22"])
def test_primary_of_15_characters_or_more_is_polished(services, recording, config_root, api_key_file,
                                                      real_desktop, primary):
    primary_service, secondary_service, polishing = services(primary)

    result = run_cli(real_desktop, recording, config_root, api_key_file, primary_service, secondary_service,
                     polishing)

    assert result.returncode == 0
    assert result.stdout.strip() == POLISHED
    assert len(polishing.requests) == 1
    assert csv_records(config_root)[0]["polish"] == "on"


def test_short_transcript_csv_row(services, recording, config_root, api_key_file, real_desktop):
    primary_service, secondary_service, polishing = services("好的。", secondary="Okay.")

    run_cli(real_desktop, recording, config_root, api_key_file, primary_service, secondary_service, polishing)

    record = csv_records(config_root)[0]
    assert (record["primary_asr"], record["secondary_asr"], record["polished"]) == ("好的。", "Okay.", "好的。")
    assert (record["post_processor"], record["failed_step"], record["polish"]) == ("", "", "short")
    assert (record["asr_service"], record["asr_model"]) == ("", "")


def test_short_transcript_waits_for_the_secondary_and_logs_it(services, recording, config_root, api_key_file,
                                                              real_desktop):
    primary_service, secondary_service, polishing = services("好的", secondary="Okay, slow.", secondary_delay_s=1.0)

    result = run_cli(real_desktop, recording, config_root, api_key_file, primary_service, secondary_service,
                     polishing)
    exited = time.monotonic()

    # From the secondary's request to votype's exit: the secondary answers 1.0 s after it got the request.
    assert exited - secondary_service.requests[0].received_at >= 1.0
    assert result.stdout.strip() == "好的"
    assert csv_records(config_root)[0]["secondary_asr"] == "Okay, slow."


@pytest.mark.parametrize("primary", [".", "。", "？！", " 。 \n", "", "  \n"],
                         ids=["dot", "chinese-full-stop", "marks", "spaced-full-stop", "empty", "blank"])
def test_primary_without_letter_or_digit_is_silence(services, recording, config_root, api_key_file,
                                                    real_desktop, primary):
    primary_service, secondary_service, polishing = services(primary, secondary=HALLUCINATION)

    result = run_cli(real_desktop, recording, config_root, api_key_file, primary_service, secondary_service,
                     polishing)

    assert result.returncode == 0
    assert result.stdout.strip() == ""
    assert real_desktop.notifications_before_barrier() == []
    assert not (config_root / ERRORS_LOG).exists()
    assert polishing.requests == []
    record = csv_records(config_root)[0]
    assert (record["secondary_asr"], record["polished"], record["failed_step"]) == (HALLUCINATION, "", "")
    assert (record["post_processor"], record["polish"]) == ("", "on")  # no Polish request was made


def test_secondary_failure_on_silence_is_reported_with_what_happened(fake_service, recording, config_root,
                                                                    api_key_file, real_desktop):
    """A service being down must be visible even when nothing was said."""
    primary_service = fake_service(asr_reply("。"))
    secondary_service = fake_service(lambda _r: (500, {"error": "whisper down"}))
    polishing = fake_service(polish_reply(POLISHED))

    result = run_cli(real_desktop, recording, config_root, api_key_file, primary_service, secondary_service,
                     polishing)

    assert result.returncode == 0
    assert result.stdout.strip() == ""
    assert polishing.requests == []
    notifications = real_desktop.notifications_before_barrier()
    assert len(notifications) == 1, notifications
    body = notifications[0].body
    assert "secondary ASR service failed" in body and "whisper down" in body
    assert "Nothing was typed (no speech in the primary ASR text)." in body and "Polishing" not in body
    record = csv_records(config_root)[0]
    assert (record["polished"], record["post_processor"], record["failed_step"]) == ("", "", "secondary_asr")


def test_secondary_failure_on_a_short_primary_types_the_primary(fake_service, recording, config_root,
                                                                api_key_file, real_desktop):
    primary_service = fake_service(asr_reply("好的"))
    secondary_service = fake_service(lambda _r: (500, {"error": "whisper down"}))
    polishing = fake_service(polish_reply(POLISHED))

    result = run_cli(real_desktop, recording, config_root, api_key_file, primary_service, secondary_service,
                     polishing)

    assert result.returncode == 0
    assert result.stdout.strip() == "好的"
    assert polishing.requests == []
    notifications = real_desktop.notifications_before_barrier()
    assert len(notifications) == 1, notifications
    body = notifications[0].body
    assert "secondary ASR service failed" in body and "whisper down" in body
    assert "as is" in body and "Polishing" not in body  # says what really happens
    record = csv_records(config_root)[0]
    assert (record["polished"], record["failed_step"], record["polish"]) == ("好的", "secondary_asr", "short")


@pytest.mark.parametrize("single_asr,typed", [("primary-asr", "好的"), ("secondary-asr", "Okay.")])
def test_polish_off_is_unaffected(services, recording, config_root, api_key_file, real_desktop, single_asr, typed):
    primary_service, secondary_service, polishing = services("好的", secondary="Okay.")

    result = run_cli(real_desktop, recording, config_root, api_key_file, primary_service, secondary_service,
                     polishing, polish="off", single_asr=single_asr)

    assert result.returncode == 0
    assert result.stdout.strip() == typed
    assert polishing.requests == []
    assert len(primary_service.requests) + len(secondary_service.requests) == 1  # the Single ASR only
    record = csv_records(config_root)[0]
    assert (record["polish"], record["polished"], record["post_processor"]) == ("off", typed, "")
