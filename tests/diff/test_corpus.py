"""Real Recordings (the user's Training data) on both builds: opt-in, read-only, private.

    VOTYPE_DIFF_CORPUS_DIR=~/.config/voice-input VOTYPE_DIFF_CORPUS_LIMIT=50 \\
        VOTYPE_TEST_PATH=tests/diff/test_corpus.py docker-sandbox/run-tests.sh

run-tests.sh mounts the directory read-only at /corpus (VOTYPE_DIFF_CORPUS); nothing is copied, and the sandbox
has no network. Each Recording listed in transcriptions.csv that is still there is transcribed with fake services
answering the texts its row holds (primary, secondary, polished), so real audio (startup clipping, silence, length)
and real text (punctuation, line breaks, quotes) go through both builds. LIMIT Recordings are taken evenly from
the sorted list. A difference is reported without any text: field, lengths, sha256 prefixes, the position and
Unicode category of the first differing character. Test ids are the Recording file names.
"""

import csv
import json
import os
from pathlib import Path

import pytest

from tests.fake_http import asr_reply, polish_reply

from tests.diff.harness import Run, Scenario, check_witness, count_leaves, differences, observe, report
from tests.diff.scenarios import services, transcribe

CORPUS = os.environ.get("VOTYPE_DIFF_CORPUS")
LIMIT = int(os.environ.get("VOTYPE_DIFF_CORPUS_LIMIT") or 50)


def recordings() -> list[tuple[Path, str, str, str]]:
    """(Recording, primary, secondary, polished) of LIMIT rows whose Recording exists, spread over the corpus."""
    if not CORPUS:
        return []
    found = {}
    with open(Path(CORPUS) / "transcriptions.csv", newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            path = Path(CORPUS) / Path(row.get("audio_path") or "").name
            if path.suffix == ".wav" and path.is_file():
                found[path.name] = (path, row.get("primary_asr") or "", row.get("secondary_asr") or "",
                                    row.get("polished") or "")
    ordered = [found[name] for name in sorted(found)]
    step = max(1, len(ordered) / LIMIT)
    return [ordered[int(i * step)] for i in range(min(LIMIT, len(ordered)))]


def _exits_once(exits: list) -> bool:
    """one run, exit 0 or 1"""
    return exits in ([0], [1])


@pytest.mark.timeout(240)
@pytest.mark.parametrize("recording", recordings(), ids=lambda r: r[0].name)
def test_a_real_recording_behaves_the_same(recording, builds, diff_session, diff_base, record_property):
    path, primary, secondary, polished = recording

    def drive(run: Run) -> None:
        services(run, primary=asr_reply(primary), secondary=asr_reply(secondary), polish=polish_reply(polished))
        transcribe(run, path)

    scenario = Scenario(f"corpus {path.name}", drive, {"exits": _exits_once})
    a = observe(builds[0], scenario, diff_session, diff_base)
    check_witness(a, scenario.expect, scenario.name)
    found = differences(a, observe(builds[1], scenario, diff_session, diff_base))
    record_property("diff", json.dumps({"scenario": scenario.name, "fields": count_leaves(a),
                                        "differences": len(found), "a": str(builds[0]), "b": str(builds[1])}))
    if found:
        pytest.fail(report(scenario.name, *builds, found, private=True), pytrace=False)
