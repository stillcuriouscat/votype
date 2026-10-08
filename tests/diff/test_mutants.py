"""Proof that the harness catches what a port gets wrong: mutation testing of the harness itself.

Each mutant is a copy of votype/ in a temporary directory (votype/ itself is never changed) with one edit
that a Rust port could plausibly make: counting bytes instead of characters, Rust's whitespace or line
rules, the csv crate's line ending, one notification text, one CSV column, the Kitty piece size, and so on.
Every "port bug" mutant must be caught by at least one scenario (scenarios.py, all of them, and the
generated texts of test_property.py). Every "equivalent" mutant changes only what the 1:1 scope allows to
differ (multipart boundary, JSON encoding, log format, errors.log timestamp format, extra headers, a library
reason in other words of the same category) and must NOT be flagged: the normalisation is not stricter than
the scope.

Opt-in (minutes): VOTYPE_DIFF_MUTANTS=1 (all) or a comma-separated list of names; build A must be the Python
package (`... -m votype`). The terminal summary prints the kill table.
"""

import json
import os
import shutil
from dataclasses import dataclass, replace

import pytest

from tests import votype_cmd

from tests.diff.harness import Build, check_witness, differences, observe
from tests.diff.scenarios import SCENARIOS
from tests.diff.test_property import PROPERTIES, first_difference

RUST_WHITESPACE = ("\\t\\n\\x0b\\x0c\\r \\x85\\xa0\\u1680\\u2000\\u2001\\u2002\\u2003\\u2004\\u2005\\u2006\\u2007"
                   "\\u2008\\u2009\\u200a\\u2028\\u2029\\u202f\\u205f\\u3000")  # Rust's char::is_whitespace


@dataclass(frozen=True)
class Mutant:
    name: str
    file: str
    old: str
    new: str
    equivalent: bool = False  # True: must NOT be flagged
    more: tuple = ()  # further (file, old, new) edits of the same mistake made everywhere it matters


MUTANTS = [
    Mutant("short-limit-counts-bytes", "pipeline.py", "len(primary_text.strip()) < SHORT_TRANSCRIPT_CHARS",
           "len(primary_text.strip().encode()) < SHORT_TRANSCRIPT_CHARS"),
    Mutant("short-limit-14", "pipeline.py", "SHORT_TRANSCRIPT_CHARS = 15", "SHORT_TRANSCRIPT_CHARS = 14"),
    Mutant("notification-text", "pipeline.py", '"Using the primary ASR text unpolished."',
           '"Using the primary ASR text, unpolished."'),
    Mutant("notification-urgency", "reporting.py", '"--urgency=normal"', '"--urgency=critical"'),
    Mutant("notification-expiry", "desktop.py", '"-t", str(NOTIFY_EXPIRE_MS)', '"-t", "5000"'),
    Mutant("csv-column-name", "training_data.py", '"polished", "post_processor"]', '"polished", "polishing_model"]'),
    Mutant("csv-line-ending-lf", "training_data.py", "writer = csv.writer(f)",
           'writer = csv.writer(f, lineterminator="\\n")'),
    Mutant("kitty-piece-1023-bytes", "desktop.py", "KITTY_CHUNK_BYTES = 1024", "KITTY_CHUNK_BYTES = 1023"),
    # Rust's trim() at every strip that decides the primary text (votype strips the ASR text twice, in asr.py and
    # in join_texts: changing only the first changes nothing anyone can observe, as the mutation run showed)
    Mutant("strip-rust-whitespace", "asr.py", "return text.strip()", f'return text.strip("{RUST_WHITESPACE}")',
           more=(("pipeline.py", "for text in (text.strip() for text in texts)",
                  f'for text in (text.strip("{RUST_WHITESPACE}") for text in texts)'),
                 ("pipeline.py", "len(primary_text.strip()) < SHORT_TRANSCRIPT_CHARS",
                  f'len(primary_text.strip("{RUST_WHITESPACE}")) < SHORT_TRANSCRIPT_CHARS'))),
    Mutant("lines-rust-line-breaks", "pipeline.py", "for line in text.splitlines() if line.strip())",
           'for line in text.replace("\\r\\n", "\\n").split("\\n") if line.strip())'),
    Mutant("silence-ignores-digits", "pipeline.py", "char.isalnum() for char in text", "char.isalpha() for char in text"),
    Mutant("exit-code-2-when-nothing-typed", "cli.py", "    if not result.has_output:\n        return 1",
           "    if not result.has_output:\n        return 2"),
    Mutant("piece-retries-2", "pipeline.py", "PIECE_RETRIES = 3", "PIECE_RETRIES = 2"),
    Mutant("join-space-between-letters", "pipeline.py", "joined[-1].isascii() and text[0].isascii()",
           "joined[-1].isalnum() and text[0].isalnum()"),
    Mutant("multipart-filename", "asr.py", '("recording.wav", wav_bytes', '("audio.wav", wav_bytes'),
    Mutant("timeout-text-float", "http_client.py", "no response within {timeout_s:g} s",
           "no response within {timeout_s} s"),
    Mutant("long-polish-timeout-counts-bytes", "polish.py", "s_per_char * len(transcript.primary)",
           "s_per_char * len(transcript.primary.encode())"),
    Mutant("settings-show-unset-text", "cli.py", "value or '(not set)'", "value or '(unset)'"),
    Mutant("updated-at-milliseconds", "settings.py", 'isoformat(timespec="seconds")',
           'isoformat(timespec="milliseconds")'),
    Mutant("polish-message-label", "polish.py", '"\\nEnglish ASR: ', '"\\nSecondary ASR: '),
    Mutant("recording-file-name", "recordings.py", "recording_{datetime.now().strftime('%Y%m%d_%H%M%S')}",
           "recording-{datetime.now().strftime('%Y%m%d-%H%M%S')}"),
    Mutant("gui-paste-key", "desktop.py", '"ctrl+shift+v" if terminal else "ctrl+v"', '"ctrl+shift+v"'),
    # a library reason of another category, or votype's own words next to one (bd voice_input-l4h)
    Mutant("refused-reported-as-timeout", "http_client.py", 'failed: {exc}")', 'failed: <urlopen error timed out>")'),
    Mutant("timeout-reported-as-refused", "http_client.py",
           'f"no response within {timeout_s:g} s from {url}") from exc',
           'f"request to {url} failed: <urlopen error [Errno 111] Connection refused>") from exc'),
    Mutant("file-not-found-as-permission-denied", "config.py", '{exc.strerror or exc}"', 'Permission denied"'),
    Mutant("words-next-to-library-reason", "http_client.py", 'f"request to {url} failed: {exc}"',
           'f"request to {url} failed with: {exc}"'),
    # equivalent: allowed to differ, must not be flagged
    Mutant("multipart-boundary", "http_client.py", 'f"votype-{uuid', 'f"rust-{uuid', equivalent=True),
    Mutant("json-raw-utf8-indented", "polish.py", "json.dumps(payload).encode()",
           "json.dumps(payload, ensure_ascii=False, indent=1).encode()", equivalent=True),
    Mutant("log-format", "cli.py", 'format="%(asctime)s %(levelname)s %(name)s: %(message)s"',
           'format="[%(levelname)s] %(message)s"', equivalent=True),
    Mutant("errors-log-timestamp-format", "reporting.py", 'timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")',
           'timestamp = datetime.now().isoformat(timespec="milliseconds")', equivalent=True),
    Mutant("user-agent-header", "http_client.py", "data=body, headers=headers, method=\"POST\"",
           'data=body, headers={**headers, "User-Agent": "votype-rust/2"}, method="POST"', equivalent=True),
    Mutant("socket-reply-ascii-json", "daemon.py", "json.dumps(reply, ensure_ascii=False)", "json.dumps(reply)",
           equivalent=True),
    # a library reason in other words of the same category: compared by category only (bd voice_input-l4h)
    Mutant("library-reason-unwrapped", "http_client.py", 'failed: {exc}")', "failed: {getattr(exc, 'reason', exc)}\")",
           equivalent=True),
    Mutant("reply-data-as-json", "asr.py", "response has no text: {reply!r}", "response has no text: {json.dumps(reply)}",
           equivalent=True, more=(("asr.py", "import io\n", "import io\nimport json\n"),
                                  ("polish.py", "unexpected response: {reply!r}", "unexpected response: {json.dumps(reply)}"))),
    Mutant("strerror-with-errno", "pipeline.py", '{exc.strerror or exc}.")', '[Errno {exc.errno}] {exc.strerror}.")',
           equivalent=True),
]
WANTED = os.environ.get("VOTYPE_DIFF_MUTANTS", "")
SELECTED = [m for m in MUTANTS if WANTED == "1" or m.name in WANTED.split(",")]
GENERATED = [name for name, (_s, _m, full_only) in PROPERTIES.items() if not full_only]
REFERENCE: dict = {}  # build A's observation per scenario, and per generated example (this worker)


def mutant_build(reference: Build, mutant: Mutant, directory) -> Build:
    """A copy of votype/ with the mutant's one edit, run as `python -m votype` from the copy's directory."""
    assert reference.argv[-2:] == ("-m", "votype"), f"build A must be the Python package, not {reference}"
    shutil.copytree(votype_cmd.REPO_ROOT / "votype", directory / "votype",
                    ignore=shutil.ignore_patterns("__pycache__"))
    for file, old, new in ((mutant.file, mutant.old, mutant.new), *mutant.more):
        source = directory / "votype" / file
        text = source.read_text(encoding="utf-8")
        assert text.count(old) == 1, f"{mutant.name}: {old!r} occurs {text.count(old)} times in {file}"
        source.write_text(text.replace(old, new), encoding="utf-8")
    return replace(reference, label=mutant.name, cwd=directory)


def test_every_mutant_is_listed_once():
    assert len({m.name for m in MUTANTS}) == len(MUTANTS)


@pytest.mark.timeout(2400)
@pytest.mark.parametrize("mutant", SELECTED, ids=[m.name for m in SELECTED])
def test_the_harness_catches_the_mutant(mutant, builds, diff_session, diff_base, tmp_path, record_property):
    reference = builds[0]
    build = mutant_build(reference, mutant, tmp_path)
    killed_by, first = [], {}
    for scenario in SCENARIOS.values():
        if scenario.name not in REFERENCE:
            REFERENCE[scenario.name] = observe(reference, scenario, diff_session, diff_base)
            check_witness(REFERENCE[scenario.name], scenario.expect, scenario.name)
        found = differences(REFERENCE[scenario.name], observe(build, scenario, diff_session, diff_base))
        if found:
            killed_by.append(scenario.name)
            first[scenario.name] = found[0][0]
    for name in GENERATED:
        try:
            first_difference(name, reference, build, diff_session, diff_base, shrink=False,
                             reference_cache=REFERENCE.setdefault(f"generated-{name}", {}))
        except AssertionError as exc:
            killed_by.append(f"generated-{name}")
            first[f"generated-{name}"] = str(exc).splitlines()[3].strip() if len(str(exc).splitlines()) > 3 else "?"
    kind = "equivalent" if mutant.equivalent else "port bug"
    record_property("kills", json.dumps({"mutant": mutant.name, "kind": kind, "killed_by": killed_by,
                                         "scenarios": len(SCENARIOS) + len(GENERATED), "first": first},
                                        ensure_ascii=False))
    if mutant.equivalent:
        assert not killed_by, f"{mutant.name} changes nothing the 1:1 scope compares, but was flagged: {first}"
    else:
        assert killed_by, f"no scenario catches {mutant.name}: {mutant.old!r} -> {mutant.new!r}"
