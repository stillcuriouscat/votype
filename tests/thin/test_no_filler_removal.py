"""No rule-based filler removal: fillers (嗯, 啊, 那个...) are removed only by Polish (R2).

The user decided on 2026-10-05 that code removes no fillers, unlike the Legacy version's regular
expressions ("代码的方式去的话，这一步可以省略…我批准你和旧版不一样"). So every text typed without Polish
(a Short Transcript, Polish off, the primary text after a Polish failure) is the ASR text as returned,
and the Short Transcript's 15 characters are counted on that text.
"""

import csv

import pytest

from tests.thin.conftest import asr_reply, polish_reply, store, store_services
from votype import cli, settings

POLISHED = "润色后的文本。"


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


@pytest.mark.parametrize("primary", ["嗯，好的。", "呃，额度用完了。", "嗯。", "um, let's go", "也就是说可以。"],
                         ids=["en", "e-edu", "en-alone", "um", "jiushishuo"])
def test_short_transcript_keeps_its_fillers(fake_service, recording, config_root, api_key_file, capsys, primary):
    polishing = fake_service(polish_reply(POLISHED))

    exit_code = run_cli(recording, config_root, api_key_file, fake_service(asr_reply(primary)),
                        fake_service(asr_reply("secondary text")), polishing)

    assert exit_code == 0
    assert capsys.readouterr().out == primary + "\n"
    assert polishing.requests == []
    assert records(config_root)[0]["polished"] == primary


def test_fillers_count_toward_the_15_characters(fake_service, recording, config_root, api_key_file, capsys):
    """16 characters as returned (7 without fillers): not a Short Transcript, so it is polished."""
    primary = "嗯嗯嗯，那个那个，好的好的好的。"
    polishing = fake_service(polish_reply(POLISHED))

    exit_code = run_cli(recording, config_root, api_key_file, fake_service(asr_reply(primary)),
                        fake_service(asr_reply("secondary text")), polishing)

    assert exit_code == 0
    assert capsys.readouterr().out == POLISHED + "\n"
    assert len(polishing.requests) == 1
    assert primary in polishing.requests[0].json()["messages"][-1]["content"]


def test_polish_failure_types_the_primary_text_with_its_fillers(fake_service, recording, config_root, api_key_file,
                                                                capsys):
    primary = "嗯，这是一句足够长需要润色的主识别文本，呃，对吧。"
    polishing = fake_service(lambda _request: (500, {"error": "boom"}))

    run_cli(recording, config_root, api_key_file, fake_service(asr_reply(primary)),
            fake_service(asr_reply("secondary text")), polishing)

    assert capsys.readouterr().out == primary + "\n"


def test_polish_off_types_the_single_asr_text_with_its_fillers(fake_service, recording, config_root, api_key_file,
                                                               capsys):
    store(config_root, settings.Settings(primary_asr="http://127.0.0.1:1/v1"))  # Polish off

    exit_code = run_cli(recording, config_root, api_key_file, fake_service(asr_reply("嗯，我們就是說今天開會。")),
                        fake_service(asr_reply("unused")), fake_service(polish_reply(POLISHED)))

    assert exit_code == 0
    assert capsys.readouterr().out == "嗯，我们就是说今天开会。\n"  # converted to Simplified, nothing removed
