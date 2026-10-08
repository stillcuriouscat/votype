"""Generated texts (Hypothesis) from the fake services, on both builds: the observations must be equal.

The texts mix the characters where Python and a port disagree most often: Chinese (Simplified and
Traditional), ASCII with quotes and commas (CSV), every kind of whitespace and line break (str.strip and
str.splitlines know U+001C-U+001F, U+0085, U+2028; Rust's trim and lines do not all), emoji with ZWJ and skin
tones, combining marks, and characters that are alphanumeric in one language only (U+0345, U+093E). Lengths
cluster around the Short Transcript limit (15 characters, not bytes) and the length guard (2x).

Default: VOTYPE_DIFF_EXAMPLES (12) examples per property, the same ones every run (derandomized). With
VOTYPE_DIFF_FULL=1: 200 random examples, and long texts typed into a real Kitty. On a difference, Hypothesis
shrinks the input to a small one and prints it.
"""

import json
import os

import pytest
from hypothesis import HealthCheck, Phase, given, settings
from hypothesis import strategies as st

from tests.fake_http import asr_reply, polish_reply

from tests.diff.conftest import FULL
from tests.diff.harness import Run, Scenario, check_witness, count_leaves, differences, observe, report
from tests.diff.scenarios import services, transcribe, type_into_kitty, wav

CJK = list("这是一个测试语音输入的小工具我们用写代码好") + list("這個測試語音輸入說話開發")
OTHER = (list("abcXYZ019 ") + ['"', ",", "'", ";", "\\", "。", "，", "！", "？", "…", "—"]
         + ["\t", "\n", "\r\n", "\r", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x1f", "\x85", "\xa0", " ",
            " ", "　", "​", "﻿"]
         + ["🙂", "👍🏽", "👨‍👩‍👧", "🇨🇳", "❤️", "é", "ͅ", "ा", "١", "²", "½", "Ⅻ"])
ATOM = st.one_of(st.sampled_from(CJK), st.sampled_from(OTHER))
TEXT = st.one_of(st.lists(ATOM, max_size=6), st.lists(ATOM, min_size=12, max_size=18),
                 st.lists(ATOM, max_size=60)).map("".join)
EXAMPLES = int(os.environ.get("VOTYPE_DIFF_EXAMPLES") or (200 if FULL else 12))


def _polish_on(example) -> Scenario:
    primary, secondary, polished, finish = example

    def drive(run: Run) -> None:
        services(run, primary=asr_reply(primary), secondary=asr_reply(secondary),
                 polish=polish_reply(polished, finish_reason=finish))
        transcribe(run, wav(run))
    return Scenario("generated-polish-on", drive, {"requests": {"primary": 1, "secondary": 1}})


def _polish_off(example) -> Scenario:
    def drive(run: Run) -> None:
        services(run, primary=asr_reply(example), rows={"polish": "off"})
        transcribe(run, wav(run))
    return Scenario("generated-polish-off", drive, {"requests": {"primary": 1}})


def _kitty(example) -> Scenario:
    return Scenario("generated-kitty", lambda run: type_into_kitty(run, example), {"exits": [0, 0, 0]}, daemon=True)


LONG_TEXT = st.lists(ATOM, min_size=400, max_size=900).map("".join).filter(lambda t: t.strip() and len(t.encode()) > 1100)
PROPERTIES = {  # name: (strategy, scenario of one example, full only)
    "polish-on": (st.tuples(TEXT, TEXT, TEXT, st.sampled_from(["stop", "stop", "length"])), _polish_on, False),
    "polish-off": (TEXT, _polish_off, False),
    "kitty": (LONG_TEXT, _kitty, True),
}


def first_difference(name, build_a, build_b, session, base, examples=EXAMPLES, *, randomized=False, shrink=True,
                     reference_cache=None, compared=None):
    """Run the property on both builds; raises AssertionError with the report of the first difference (Hypothesis
    adds the shrunk example). `reference_cache` keeps build A's observation per example (the mutation run)."""
    strategy, make, _full = PROPERTIES[name]
    phases = [Phase.explicit, Phase.reuse, Phase.generate] + ([Phase.shrink] if shrink else [])

    @settings(max_examples=examples, deadline=None, derandomize=not randomized, database=None, phases=phases,
              suppress_health_check=list(HealthCheck), print_blob=False)
    @given(strategy)
    def check(example):
        scenario = make(example)
        key = repr(example)
        a = reference_cache.get(key) if reference_cache is not None else None
        if a is None:
            a = observe(build_a, scenario, session, base)
            check_witness(a, scenario.expect, scenario.name)
            if reference_cache is not None:
                reference_cache[key] = a
        b = observe(build_b, scenario, session, base)
        if compared is not None:
            compared.append(count_leaves(a))
        found = differences(a, b)
        if found:
            raise AssertionError(report(scenario.name, build_a, build_b, found))

    check()


@pytest.mark.timeout(1800)
@pytest.mark.parametrize("name", [name for name, (_s, _m, full_only) in PROPERTIES.items() if FULL or not full_only])
def test_generated_texts_behave_the_same(name, builds, diff_session, diff_base, record_property):
    compared, same = [], False
    try:
        first_difference(name, *builds, diff_session, diff_base, EXAMPLES if name != "kitty" else 10,
                         randomized=FULL, compared=compared)
        same = True
    finally:
        record_property("diff", json.dumps({"scenario": f"generated-{name} ({len(compared)} examples)",
                                            "fields": sum(compared), "differences": 0 if same else 1,
                                            "a": str(builds[0]), "b": str(builds[1])}))
