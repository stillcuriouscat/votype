"""No rule-based filler removal: fillers (嗯, 啊, 那个...) are removed only by Polish (R2).

The user decided on 2026-10-05 that code removes no fillers, unlike the Legacy version's regular
expressions ("代码的方式去的话，这一步可以省略…我批准你和旧版不一样"). So every text typed without Polish
(a Short Transcript, Polish off, the primary text after a Polish failure) is the ASR text as returned,
and the Short Transcript's 15 characters are counted on that text.

votype runs as a process (`votype transcribe`) in a RealSession (tests/transcribe_run.py).
"""

import pytest

from tests import settings_db
from tests.thin.conftest import asr_reply, polish_reply
from tests.transcribe_run import csv_records, run_transcribe, service_flags

POLISHED = "润色后的文本。"


def run_cli(session, recording, config_root, api_key_file, primary, secondary, polishing, **rows):
    """settings.db: the three services on (and `rows` on top); the same services named by flags."""
    stored = settings_db.all_on_rows(primary.base_url, secondary.base_url, polishing.base_url, api_key_file,
                                     **rows)
    return run_transcribe(session, config_root, recording, rows=stored,
                          flags=service_flags(primary, secondary, polishing, api_key_file))


@pytest.mark.parametrize("primary", ["嗯，好的。", "呃，额度用完了。", "嗯。", "um, let's go", "也就是说可以。"],
                         ids=["en", "e-edu", "en-alone", "um", "jiushishuo"])
def test_short_transcript_keeps_its_fillers(fake_service, recording, config_root, api_key_file, real_desktop,
                                            primary):
    polishing = fake_service(polish_reply(POLISHED))

    result = run_cli(real_desktop, recording, config_root, api_key_file, fake_service(asr_reply(primary)),
                     fake_service(asr_reply("secondary text")), polishing)

    assert result.returncode == 0
    assert result.stdout == primary + "\n"
    assert polishing.requests == []
    assert csv_records(config_root)[0]["polished"] == primary


def test_fillers_count_toward_the_15_characters(fake_service, recording, config_root, api_key_file, real_desktop):
    """16 characters as returned (7 without fillers): not a Short Transcript, so it is polished."""
    primary = "嗯嗯嗯，那个那个，好的好的好的。"
    polishing = fake_service(polish_reply(POLISHED))

    result = run_cli(real_desktop, recording, config_root, api_key_file, fake_service(asr_reply(primary)),
                     fake_service(asr_reply("secondary text")), polishing)

    assert result.returncode == 0
    assert result.stdout == POLISHED + "\n"
    assert len(polishing.requests) == 1
    assert primary in polishing.requests[0].json()["messages"][-1]["content"]


def test_polish_failure_types_the_primary_text_with_its_fillers(fake_service, recording, config_root, api_key_file,
                                                                real_desktop):
    primary = "嗯，这是一句足够长需要润色的主识别文本，呃，对吧。"
    polishing = fake_service(lambda _request: (500, {"error": "boom"}))

    result = run_cli(real_desktop, recording, config_root, api_key_file, fake_service(asr_reply(primary)),
                     fake_service(asr_reply("secondary text")), polishing)

    assert result.stdout == primary + "\n"


def test_polish_off_types_the_single_asr_text_with_its_fillers(fake_service, recording, config_root, api_key_file,
                                                               real_desktop):
    """The real libopencc converts to Simplified Chinese; nothing is removed."""
    result = run_cli(real_desktop, recording, config_root, api_key_file,
                     fake_service(asr_reply("嗯，我們就是說今天開會。")), fake_service(asr_reply("unused")),
                     fake_service(polish_reply(POLISHED)), polish="off", single_asr="primary-asr")

    assert result.returncode == 0
    assert result.stdout == "嗯，我们就是说今天开会。\n"  # converted to Simplified, nothing removed
