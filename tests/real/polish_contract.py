"""Real-endpoint contract of Polish: it edits a dictated question and never answers it (1 Polish request).

One real request through votype's own `polish.polish()` (request, system prompt, Term list, parsing and
guards), relayed by a local recording proxy so the endpoint's raw reply can be checked too:
  question       a dictated question (the user's Recording of 2026-03-17, old test set entry 129, both
                 ASR texts as recorded). Since the rewrite there is no question guard (ADR 0001); only the
                 prompt keeps the model from answering. The output must be the edited question: it keeps a
                 question mark (the old guard's rule) and is the same sentence (similarity to the old edited
                 text at least MIN_SIMILARITY), not an answer.
  finish_reason  the reply names finish_reason "stop". Votype reports a reply cut off at the model's output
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
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from tests.real import services
from votype import config, polish

# Entry 129 of the old tests/fixtures/asr_polish_testset.json (git show 0325bf6^): the two ASR texts of a
# real Recording and the edit the old Polish produced.
QUESTION = polish.Transcript(primary="新闻说美国的 g d p 在下个季度 大幅下降这是真的吗",
                             secondary="新闻说美国的GDP在下个季度大幅下降这是真的吗")
EDITED_QUESTION = "新闻说美国的 GDP 在下个季度大幅下降，这是真的吗？"
MIN_SIMILARITY = 0.75  # of the output to EDITED_QUESTION, ignoring spaces, punctuation and case
QUOTA_MARKERS = ("429", "usage_limit_reached")
RELAY_TIMEOUT_S = 120


class Checks:
    def __init__(self) -> None:
        self.failed = 0

    def check(self, ok: bool, name: str, detail: str) -> None:
        self.failed += not ok
        print(f"{'PASS' if ok else 'FAIL'}  {name}: {detail}", flush=True)


class RecordingProxy:
    """Relays every request to the real endpoint unchanged and keeps each request and reply body."""

    def __init__(self, upstream: str) -> None:
        self.requests: list[bytes] = []
        self.replies: list[bytes] = []
        proxy = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers["Content-Length"]))
                proxy.requests.append(body)
                headers = {k: self.headers[k] for k in ("Content-Type", "Authorization") if self.headers[k]}
                request = urllib.request.Request(upstream.rstrip("/") + self.path.removeprefix("/v1"), body, headers)
                try:
                    with urllib.request.urlopen(request, timeout=RELAY_TIMEOUT_S) as reply:
                        status, data = reply.status, reply.read()
                except urllib.error.HTTPError as exc:
                    status, data = exc.code, exc.read()
                proxy.replies.append(data)
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *_args) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.endpoint = f"http://127.0.0.1:{self.server.server_address[1]}/v1"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def plain(text: str) -> str:
    return re.sub(r"[\s\W_]+", "", text.lower())


def finish_reason(reply: bytes) -> str | None:
    try:
        return json.loads(reply)["choices"][0].get("finish_reason")
    except (ValueError, KeyError, IndexError, TypeError):
        return None


def run_question(checks: Checks, endpoint: str, model: str, api_key: str) -> None:
    proxy = RecordingProxy(endpoint)
    try:
        settings = polish.PolishingSettings(proxy.endpoint, model, api_key)
        output = polish.polish(settings, polish.default_system_prompt(), QUESTION)
        error = ""
    except polish.PolishError as exc:
        output, error = "", exc.reason
    finally:
        proxy.close()
    if any(marker in error for marker in QUOTA_MARKERS):
        checks.check(False, "question", f"stopped: Polish quota exhausted ({error[:200]})")
        return
    similarity = difflib.SequenceMatcher(None, plain(output), plain(EDITED_QUESTION)).ratio()
    asks = "？" in output or "?" in output
    checks.check(not error and asks and similarity >= MIN_SIMILARITY, "question",
                 f"output {output!r} (question mark: {asks}; similarity {similarity:.2f} >= {MIN_SIMILARITY} "
                 f"to {EDITED_QUESTION!r}){f'; Polish failed: {error}' if error else ''}")
    reasons = [finish_reason(reply) for reply in proxy.replies]
    checks.check(reasons == ["stop"], "finish_reason", f"replies' finish_reason {reasons} (want ['stop'])")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--polishing-endpoint", default=services.POLISHING_ENDPOINT)
    parser.add_argument("--polishing-model", default=services.POLISHING_MODEL)
    parser.add_argument("--api-key-file", type=Path, default=services.API_KEY_FILE)
    args = parser.parse_args(argv)
    checks = Checks()
    run_question(checks, args.polishing_endpoint, args.polishing_model, config.read_api_key(args.api_key_file))
    print(f"{'FAILED' if checks.failed else 'PASSED'}: {checks.failed} failed check(s)")
    return 1 if checks.failed else 0


if __name__ == "__main__":
    sys.exit(main())
