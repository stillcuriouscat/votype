"""Real-endpoint contract of Polish: it edits a dictated question and never answers it (1 Polish request).

One run of votype itself (`votype --root <tmp> transcribe`, the build VOTYPE_CMD names: its request,
system prompt, Term list, parsing and guards) on a short tone Recording. Two local ASR services answer
with the texts of a real dictated question; the real Polishing endpoint is reached through a local
recording proxy, so the request votype sent and the endpoint's raw reply can be checked too:
  question          a dictated question (the user's Recording of 2026-03-17, old test set entry 129, both
                    ASR texts as recorded). Since the rewrite there is no question guard (ADR 0001); only the
                    prompt keeps the model from answering. The output (the CSV row's polished text) must be the
                    edited question: it keeps a question mark (the old guard's rule) and is the same sentence
                    (similarity to the old edited text at least MIN_SIMILARITY), not an answer.
  question_request  votype sent exactly one Polish request, whose user message holds both ASR texts.
  finish_reason     the reply names finish_reason "stop". Votype reports a reply cut off at the model's output
                    limit by this field (tests/thin/test_failure_reporting.py::
                    test_output_cut_by_the_model_outputs_primary_text), so the endpoint must send it. A real
                    cut-off cannot be provoked: the endpoint ignores max_tokens, max_completion_tokens and
                    max_output_tokens (measured 2026-10-05). Polish of a long text runs in tests/real/long_recordings
                    --polish (the pre-release check passes it).

Usage (host, repo root; the Docker sandbox has no network):
  python3 -m tests.real.polish_contract
Uses the Polishing endpoint quota: no retry, and a quota error (429, usage_limit_reached) fails the check.
Prints one PASS/FAIL line per check; exits 1 if any check fails. Run by scripts/pre-release-check.
"""

import argparse
import difflib
import json
import re
import sys
import tempfile
from pathlib import Path

from tests import settings_db
from tests.quota import is_quota_error
from tests.real import services
from tests.real.services import Checks, FixedTextAsr, RecordingProxy

# Entry 129 of the old tests/fixtures/asr_polish_testset.json (git show 0325bf6^): the two ASR texts of a
# real Recording and the edit the old Polish produced.
QUESTION_PRIMARY = "新闻说美国的 g d p 在下个季度 大幅下降这是真的吗"
QUESTION_SECONDARY = "新闻说美国的GDP在下个季度大幅下降这是真的吗"
EDITED_QUESTION = "新闻说美国的 GDP 在下个季度大幅下降，这是真的吗？"
MIN_SIMILARITY = 0.75  # of the output to EDITED_QUESTION, ignoring spaces, punctuation and case
RECORDING_S = 2.0


def plain(text: str) -> str:
    return re.sub(r"[\s\W_]+", "", text.lower())


def finish_reason(reply: bytes) -> str | None:
    try:
        return json.loads(reply)["choices"][0].get("finish_reason")
    except (ValueError, KeyError, IndexError, TypeError):
        return None


def user_message(request: bytes) -> str | None:
    try:
        return next(m["content"] for m in json.loads(request)["messages"] if m["role"] == "user")
    except (ValueError, KeyError, TypeError, StopIteration):
        return None


def run_question(checks: Checks, endpoint: str, model: str, api_key_file: Path) -> None:
    with tempfile.TemporaryDirectory(prefix="votype-polish-contract-") as tmp, \
            FixedTextAsr(QUESTION_PRIMARY) as primary, FixedTextAsr(QUESTION_SECONDARY) as secondary, \
            RecordingProxy(endpoint, services.POLISH_RELAY_TIMEOUT_S) as proxy:
        root = Path(tmp)
        settings_db.write_rows(root, primary_asr=primary.endpoint, secondary_asr=secondary.endpoint,
                               secondary_asr_state=settings_db.ON, polish=settings_db.ON,
                               polishing_endpoint=proxy.endpoint, polishing_model=model,
                               api_key_file=str(api_key_file), phoneme_service_state=settings_db.OFF)
        run = services.transcribe(root, services.write_tone_wav(root / "question.wav", RECORDING_S))
    error = "; ".join(part for part in (run.errors.strip(), run.stderr.strip(),
                                        f"crashed: {run.crash}" if run.crash else "") if part)
    if is_quota_error(error):
        checks.check(False, "question", f"stopped: Polish quota exhausted ({error[:200]})")
        return
    if len(proxy.requests) != 1:
        checks.check(False, "question", f"{len(proxy.requests)} Polish requests (want 1); {error or run.failure()}")
        return
    output = run.row.get("polished", "") if len(run.rows) == 1 and not run.row.get("failed_step") else ""
    similarity = difflib.SequenceMatcher(None, plain(output), plain(EDITED_QUESTION)).ratio()
    asks = "？" in output or "?" in output
    checks.check(not error and asks and similarity >= MIN_SIMILARITY, "question",
                 f"output {output!r} (question mark: {asks}; similarity {similarity:.2f} >= {MIN_SIMILARITY} "
                 f"to {EDITED_QUESTION!r}){f'; Polish failed: {error}' if error else ''}"
                 f"{f'; {run.failure()}' if run.failure() else ''}")
    sent = user_message(proxy.requests[0])
    want = f"Chinese ASR: {QUESTION_PRIMARY}\nEnglish ASR: {QUESTION_SECONDARY}"
    checks.check(sent == want, "question_request", f"user message {sent!r} (want {want!r})")
    reasons = [finish_reason(reply) for reply in proxy.replies]
    checks.check(reasons == ["stop"], "finish_reason", f"replies' finish_reason {reasons} (want ['stop'])")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--polishing-endpoint", default=services.POLISHING_ENDPOINT)
    parser.add_argument("--polishing-model", default=services.POLISHING_MODEL)
    parser.add_argument("--api-key-file", type=Path, default=services.API_KEY_FILE)
    args = parser.parse_args(argv)
    checks = Checks()
    run_question(checks, args.polishing_endpoint, args.polishing_model, args.api_key_file.expanduser().resolve())
    print(f"{'FAILED' if checks.failed else 'PASSED'}: {checks.failed} failed check(s)")
    return 1 if checks.failed else 0


if __name__ == "__main__":
    sys.exit(main())
