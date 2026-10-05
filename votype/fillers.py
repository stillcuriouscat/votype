"""Filler words ("嗯", "呃", "um" ...) removed from text that is typed without Polish.

The old version removed them from every primary text (post_processor_configs.py remove_fillers before
2026-10-02). Polish removes fillers itself, so its input stays as the ASR service returned it (ADR 0001:
the regex added nothing there); only text typed without Polish is cleaned here. The old patterns are kept,
with the false positives they had on real Recordings fixed: "额" inside a word (额度, 余额, 金额), "就是说"
in "也就是说" / "岂不就是说", English words that start like a filler (Error, Umbrella, Likely), and a
filler said as a sentence of its own leaving a lone full stop.
"""

import re

_SENTENCE_END = "。！？.!?"
FILLER_SENTENCE = re.compile(rf"(?:^|(?<=[{_SENTENCE_END}]))\s*(?:呃+|嗯+|额+|哦+|啊+)[{_SENTENCE_END}]\s*")
CHINESE_FILLERS = re.compile(
    r"(?:"
    r"那个那个|(?<![也不])就是说|然后嘛|"  # multi-character fillers first
    r"呃+|嗯+|哦+|额+(?=[，,、。！？\s]|$)"  # 额 only on its own: 额度 and 余额 are words
    r")"
    r"[，,、\s]*"
)
CHINESE_STANDALONE_AH = re.compile(r"(?:^|(?<=[，,。！？\s]))啊+[，,、\s]*")  # not the 啊 of 天气好啊
ENGLISH_FILLERS = re.compile(r"(?:^|(?<=\s))(?:[Uu]mm?|[Uu]hh?|[Ee]rr?|[Aa]hh?|[Ll]ike|[Yy]ou know)\b[,\s]*")
REPEATED_COMMAS = re.compile(r"[，,、]{2,}")
LEADING_COMMAS = re.compile(r"^[，,、\s]+")


def remove(text: str) -> str:
    """The text without filler words; the punctuation they leave behind is tidied up."""
    result = FILLER_SENTENCE.sub("", text)
    result = CHINESE_FILLERS.sub("", result)
    result = CHINESE_STANDALONE_AH.sub("", result)
    result = ENGLISH_FILLERS.sub("", result)
    result = REPEATED_COMMAS.sub("，", result)
    result = LEADING_COMMAS.sub("", result)
    return result.strip()
