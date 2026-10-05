"""Filler words are removed from text typed without Polish, as the old version did.

The old version (before 2026-10-02) ran `remove_fillers` on every primary text
(post_processor_configs.py:29-56 and :1055-1076 in `git show 0325bf6^`), so a Short Transcript, the
text typed with Polish off and the primary text typed after a Polish failure had their fillers removed.
Before Polish the text stays as the ASR service returned it: the ablation of 2026-09-27 (ADR 0001)
found the regex adds nothing there, because Polish removes fillers itself.

The old patterns also cut real words on real Recordings; those cases are fixed and pinned here:
"额" inside a word (额度 -> 度, 余额 -> 余), "就是说" in "也就是说", English words that start like
a filler (Error -> or), and a filler said as a sentence of its own leaving a lone "。".
"""

import csv

import pytest

from tests.thin.conftest import asr_reply, polish_reply, store, store_services
from votype import cli, settings
from votype.config import ConfigRoot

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


@pytest.mark.parametrize("primary,typed", [
    ("嗯，好的。", "好的。"),
    ("呃呃，可以。", "可以。"),
    ("额，好吧。", "好吧。"),
    ("哦，明白了。", "明白了。"),
    ("那个那个，开始吧。", "开始吧。"),
    ("啊，真的吗？", "真的吗？"),
    ("天气不错啊。", "天气不错啊。"),  # 啊 at the end of a sentence is a word, not a filler
    ("我们嗯开始吧。", "我们开始吧。"),
    ("um, let's go", "let's go"),
    ("Uh I see", "I see"),
], ids=["en-comma", "e-repeated", "e-standalone", "o", "nage-nage", "a-initial", "a-final-kept", "en-inside",
        "um", "uh"])
def test_short_transcript_is_typed_without_its_fillers(fake_service, recording, config_root, api_key_file,
                                                      capsys, primary, typed):
    primary_service = fake_service(asr_reply(primary))
    secondary = fake_service(asr_reply("secondary text"))
    polishing = fake_service(polish_reply(POLISHED))

    assert run_cli(recording, config_root, api_key_file, primary_service, secondary, polishing) == 0

    assert capsys.readouterr().out == typed + "\n"
    assert polishing.requests == []
    [row] = records(config_root)
    assert row["primary_asr"] == primary  # the Training data keeps what the ASR service said
    assert row["polished"] == typed


@pytest.mark.parametrize("primary", [
    "额度用完了。",  # real Recordings 2026-03-29, 2026-10-01: the old regex typed 度用完了
    "余额还有一半。",  # real Recording: 余额 -> 余
    "这笔金额太大。",  # real Recording: 金额 -> 金
    "也就是说可以。",  # 23 real Recordings: 也就是说 -> 也
    "岂不就是说好了",
    "Error 出现了",  # Error started with the filler "Er" and lost it
    "Umbrella 呢",
    "Likely 吧",
], ids=["edu", "yue", "jine", "ye-jiushishuo", "qibu-jiushishuo", "error", "umbrella", "likely"])
def test_words_that_contain_a_filler_are_typed_whole(fake_service, recording, config_root, api_key_file, capsys,
                                                    primary):
    primary_service = fake_service(asr_reply(primary))
    secondary = fake_service(asr_reply("secondary text"))
    polishing = fake_service(polish_reply(POLISHED))

    assert run_cli(recording, config_root, api_key_file, primary_service, secondary, polishing) == 0

    assert capsys.readouterr().out == primary + "\n"


@pytest.mark.parametrize("primary", ["嗯。", "啊。", "嗯，呃。", "um"], ids=["en", "a", "en-e", "um"])
def test_a_transcript_of_fillers_only_types_nothing(fake_service, recording, config_root, api_key_file, capsys,
                                                   notifications, primary):
    """Real Recording 2026-04-10: the old version typed a lone "。" for "嗯。"."""
    primary_service = fake_service(asr_reply(primary))
    secondary = fake_service(asr_reply("secondary text"))
    polishing = fake_service(polish_reply(POLISHED))

    assert run_cli(recording, config_root, api_key_file, primary_service, secondary, polishing) == 0

    assert capsys.readouterr().out.strip() == ""
    assert polishing.requests == []
    assert notifications == []
    [row] = records(config_root)
    assert row["primary_asr"] == primary and row["polished"] == ""


def test_a_filler_said_as_a_sentence_leaves_no_lone_full_stop(fake_service, recording, config_root, api_key_file,
                                                             capsys):
    """Real Recording: "...的情况下。 嗯。 他仍然..." came out as "...的情况下。 。 他仍然..."."""
    primary_service = fake_service(asr_reply("好的。嗯。走吧"))
    secondary = fake_service(asr_reply("secondary text"))
    polishing = fake_service(polish_reply(POLISHED))

    assert run_cli(recording, config_root, api_key_file, primary_service, secondary, polishing) == 0

    assert capsys.readouterr().out == "好的。走吧\n"


def test_polish_failure_types_the_primary_text_without_fillers(fake_service, recording, config_root, api_key_file,
                                                              capsys):
    primary_service = fake_service(asr_reply("嗯，这是一句足够长需要润色的主识别文本，呃，对吧。"))
    secondary = fake_service(asr_reply("secondary text"))
    polishing = fake_service(lambda _request: (500, {"error": "boom"}))

    assert run_cli(recording, config_root, api_key_file, primary_service, secondary, polishing) == 0

    assert capsys.readouterr().out == "这是一句足够长需要润色的主识别文本，对吧。\n"
    assert len(polishing.requests) == 1


def test_polish_gets_the_primary_text_with_its_fillers(fake_service, recording, config_root, api_key_file, capsys):
    """ADR 0001 (ablation 2026-09-27): Polish removes fillers itself; its input is the ASR text as is."""
    primary_text = "嗯，这是一句足够长需要润色的主识别文本。"
    primary_service = fake_service(asr_reply(primary_text))
    secondary = fake_service(asr_reply("secondary text"))
    polishing = fake_service(polish_reply(POLISHED))

    assert run_cli(recording, config_root, api_key_file, primary_service, secondary, polishing) == 0

    assert capsys.readouterr().out == POLISHED + "\n"
    user_message = polishing.requests[0].json()["messages"][-1]["content"]
    assert primary_text in user_message


@pytest.mark.parametrize("single_asr,asr_text,typed", [
    (settings.PRIMARY_ASR, "嗯，我们今天开会，呃，讨论计划。", "我们今天开会，讨论计划。"),
    (settings.SECONDARY_ASR, "嗯，我們就是說今天開會。", "我们今天开会。"),  # Traditional: 說 -> 说, then removed
], ids=["primary", "secondary-traditional"])
def test_polish_off_types_the_single_asr_text_without_fillers(fake_service, recording, config_root, api_key_file,
                                                             capsys, single_asr, asr_text, typed):
    root = ConfigRoot(config_root)
    primary_service = fake_service(asr_reply(asr_text))
    secondary = fake_service(asr_reply(asr_text))
    polishing = fake_service(polish_reply(POLISHED))
    store(root, settings.Settings(primary_asr=primary_service.base_url, secondary_asr=secondary.base_url,
                                  secondary_asr_on=True, single_asr=single_asr))  # Polish off

    assert cli.main(["--root", str(config_root), "transcribe", str(recording)]) == 0

    assert capsys.readouterr().out == typed + "\n"
    assert polishing.requests == []
    [row] = records(config_root)
    assert asr_text in (row["primary_asr"], row["secondary_asr"])
    assert row["polished"] == typed

