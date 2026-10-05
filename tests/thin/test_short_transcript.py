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
"""

import csv
import time

import pytest

from tests.thin.conftest import asr_reply, polish_reply, store, store_services
from votype import cli, settings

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


def run_cli(recording, config_root, api_key_file, primary, secondary, polishing):
    store_services(config_root, primary.base_url, secondary.base_url, polishing.base_url, api_key_file)
    return cli.main([
        "--root", str(config_root), "transcribe", str(recording),
        "--primary-asr", primary.base_url, "--secondary-asr", secondary.base_url,
        "--polishing-endpoint", polishing.base_url, "--polishing-model", "test-model",
        "--api-key-file", str(api_key_file),
    ])


def records(config_root) -> list[dict]:
    with open(config_root / "transcriptions.csv", newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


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
                                                     notifications, capsys, primary, typed):
    primary_service, secondary_service, polishing = services(primary)

    assert run_cli(recording, config_root, api_key_file, primary_service, secondary_service, polishing) == 0

    assert capsys.readouterr().out == typed + "\n"
    assert polishing.requests == []
    assert len(primary_service.requests) == 1 and len(secondary_service.requests) == 1
    assert notifications == []


@pytest.mark.parametrize("primary", [
    "一二三四五六七八九十一二三四五",  # 15 Chinese characters
    "Use Python 写代码。",  # 15 mixed: 3 + 1 + 6 + 1 + 3 + 1
    "I use Python every day",
], ids=["15-chinese", "mixed-15", "english-22"])
def test_primary_of_15_characters_or_more_is_polished(services, recording, config_root, api_key_file, capsys,
                                                      primary):
    primary_service, secondary_service, polishing = services(primary)

    assert run_cli(recording, config_root, api_key_file, primary_service, secondary_service, polishing) == 0

    assert capsys.readouterr().out.strip() == POLISHED
    assert len(polishing.requests) == 1
    assert records(config_root)[0]["polish"] == "on"


def test_short_transcript_csv_row(services, recording, config_root, api_key_file):
    primary_service, secondary_service, polishing = services("好的。", secondary="Okay.")

    run_cli(recording, config_root, api_key_file, primary_service, secondary_service, polishing)

    record = records(config_root)[0]
    assert (record["primary_asr"], record["secondary_asr"], record["polished"]) == ("好的。", "Okay.", "好的。")
    assert (record["post_processor"], record["failed_step"], record["polish"]) == ("", "", "short")
    assert (record["asr_service"], record["asr_model"]) == ("", "")


def test_short_transcript_waits_for_the_secondary_and_logs_it(services, recording, config_root, api_key_file,
                                                              capsys):
    primary_service, secondary_service, polishing = services("好的", secondary="Okay, slow.", secondary_delay_s=1.0)

    started = time.monotonic()
    run_cli(recording, config_root, api_key_file, primary_service, secondary_service, polishing)

    assert time.monotonic() - started >= 1.0
    assert capsys.readouterr().out.strip() == "好的"
    assert records(config_root)[0]["secondary_asr"] == "Okay, slow."


@pytest.mark.parametrize("primary", [".", "。", "？！", " 。 \n", "", "  \n"],
                         ids=["dot", "chinese-full-stop", "marks", "spaced-full-stop", "empty", "blank"])
def test_primary_without_letter_or_digit_is_silence(services, recording, config_root, api_key_file,
                                                    notifications, capsys, primary):
    primary_service, secondary_service, polishing = services(primary, secondary=HALLUCINATION)

    assert run_cli(recording, config_root, api_key_file, primary_service, secondary_service, polishing) == 0

    assert capsys.readouterr().out.strip() == ""
    assert notifications == []
    assert polishing.requests == []
    record = records(config_root)[0]
    assert (record["secondary_asr"], record["polished"], record["failed_step"]) == (HALLUCINATION, "", "")
    assert (record["post_processor"], record["polish"]) == ("", "on")  # no Polish request was made


def test_secondary_failure_on_silence_is_reported_with_what_happened(fake_service, recording, config_root,
                                                                    api_key_file, notifications, capsys):
    """A service being down must be visible even when nothing was said."""
    primary_service = fake_service(asr_reply("。"))
    secondary_service = fake_service(lambda _r: (500, {"error": "whisper down"}))
    polishing = fake_service(polish_reply(POLISHED))

    assert run_cli(recording, config_root, api_key_file, primary_service, secondary_service, polishing) == 0

    assert capsys.readouterr().out.strip() == ""
    assert polishing.requests == []
    assert len(notifications) == 1
    body = notifications[0][1]
    assert "secondary ASR service failed" in body and "whisper down" in body
    assert "Nothing was typed (no speech in the primary ASR text)." in body and "Polishing" not in body
    record = records(config_root)[0]
    assert (record["polished"], record["post_processor"], record["failed_step"]) == ("", "", "secondary_asr")


def test_secondary_failure_on_a_short_primary_types_the_primary(fake_service, recording, config_root,
                                                                api_key_file, notifications, capsys):
    primary_service = fake_service(asr_reply("好的"))
    secondary_service = fake_service(lambda _r: (500, {"error": "whisper down"}))
    polishing = fake_service(polish_reply(POLISHED))

    assert run_cli(recording, config_root, api_key_file, primary_service, secondary_service, polishing) == 0

    captured = capsys.readouterr()
    assert captured.out.strip() == "好的"
    assert polishing.requests == []
    assert len(notifications) == 1
    body = notifications[0][1]
    assert "secondary ASR service failed" in body and "whisper down" in body
    assert "as is" in body and "Polishing" not in body  # says what really happens
    record = records(config_root)[0]
    assert (record["polished"], record["failed_step"], record["polish"]) == ("好的", "secondary_asr", "short")


@pytest.mark.parametrize("single_asr,typed", [(settings.PRIMARY_ASR, "好的"), (settings.SECONDARY_ASR, "Okay.")])
def test_polish_off_is_unaffected(services, recording, config_root, api_key_file, capsys, single_asr, typed):
    primary_service, secondary_service, polishing = services("好的", secondary="Okay.")
    store(config_root, settings.Settings(primary_asr="http://127.0.0.1:1/v1", single_asr=single_asr))

    assert run_cli(recording, config_root, api_key_file, primary_service, secondary_service, polishing) == 0

    assert capsys.readouterr().out.strip() == typed
    assert polishing.requests == []
    assert len(primary_service.requests) + len(secondary_service.requests) == 1  # the Single ASR only
    record = records(config_root)[0]
    assert (record["polish"], record["polished"], record["post_processor"]) == ("off", typed, "")
