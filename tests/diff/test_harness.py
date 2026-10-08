"""The harness's own rules, without running votype: it finds every kind of difference, and normalising removes
only the run-specific values (a timestamp outside the run or in another format stays and shows)."""

import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from tests.diff import harness
from tests.diff.harness import TZ, Normaliser, differences, parse_csv_raw, report


def normaliser(run_dir="/tmp/run-1", urls=None) -> Normaliser:
    now = time.time()
    run = SimpleNamespace(dir=Path(run_dir), root=Path(run_dir) / "root", urls=urls or {}, started=now, ended=now,
                          session=SimpleNamespace(env={"XDG_RUNTIME_DIR": "/tmp/votype-run-x"}),
                          build=SimpleNamespace(version=lambda: "2.0.0"))
    return Normaliser(run)


def local_now(fmt: str) -> str:
    return datetime.now(ZoneInfo(TZ)).strftime(fmt)


def test_differences_finds_changed_missing_and_extra_values_at_any_depth():
    a = {"runs": [{"exit": 0, "stdout": "x"}], "requests": {"polish": [{"json": {"model": "m"}}]}}
    b = {"runs": [{"exit": 1, "stdout": "x"}, {"exit": 0}], "requests": {"polish": [{"json": {"model": "n"}}]},
         "extra": {}}
    assert [where for where, _a, _b in differences(a, b)] == [
        "extra", "requests.polish[0].json.model", "runs[0].exit", "runs[1]"]
    assert differences(a, a) == []
    assert differences({"n": 1}, {"n": True}) == [("n", 1, True)]  # a type change is a difference


def test_report_names_the_first_differing_character_and_hides_text_when_private():
    found = differences({"s": "你好，世界"}, {"s": "你好,世界"})
    build = SimpleNamespace()
    assert "first difference at char 2 of 5 / 5: A U+FF0C '，' (Po), B U+002C ',' (Po)" in report("x", build, build, found)
    private = report("x", build, build, found, private=True)
    assert "你" not in private and "，" not in private and "(Po, 3 UTF-8 bytes)" in private


def test_timestamps_of_the_run_are_normalised_others_stay():
    norm = normaliser()
    assert norm.text(local_now("%Y-%m-%d %H:%M:%S") + " x") == "<TS> x"
    assert norm.text(f"recording_{local_now('%Y%m%d_%H%M%S')}_1.wav") == "recording_<TS>_1.wav"
    assert norm.text("2000-01-01 00:00:00") == "2000-01-01 00:00:00"  # outside the run
    utc = datetime.now(ZoneInfo("UTC")).strftime("%Y-%m-%d %H:%M:%S")
    assert norm.text(utc) == utc  # UTC instead of local time: 8 hours outside the run
    iso_ms = datetime.now(ZoneInfo(TZ)).isoformat(timespec="milliseconds")
    assert norm.text(iso_ms) != "<TS>"  # another format


def test_paths_ports_and_versions_are_replaced_exactly():
    norm = normaliser(urls={"primary": "http://127.0.0.1:41234/v1"})
    assert norm.text("/tmp/run-1/root/x and /tmp/run-10/root") == "<RUN>/root/x and /tmp/run-10/root"
    assert norm.text("request to http://127.0.0.1:41234/v1/audio failed") == "request to http://<primary>/v1/audio failed"
    assert norm.text("41234 votype 2.0.0, 2.0.01") == "41234 votype <VERSION>, 2.0.01"


def test_crashes_and_usage_errors_keep_only_what_is_compared():
    norm = normaliser()
    crashed = norm.run({"args": [], "exit": 1, "stdout": "", "mentions": [],
                        "stderr": "warning\nTraceback (most recent call last):\n  File ...\nKeyError: 'x'\n"})
    panicked = norm.run({"args": [], "exit": 101, "stdout": "", "mentions": [],
                         "stderr": "warning\nthread 'main' panicked at src/main.rs:1:1:\nboom\n"})
    assert crashed["stderr"] == panicked["stderr"] == "warning\n<crash>"
    assert crashed["exit"] != panicked["exit"]  # the exit code still counts
    usage = norm.run({"args": [], "exit": 2, "stdout": "", "mentions": ["tertiary-asr", "absent"],
                      "stderr": "usage: votype ...\nerror: invalid choice: 'tertiary-asr'\n"})
    assert usage["stderr"] == {"usage error naming": ["tertiary-asr"]}


def test_csv_keeps_quoting_and_line_endings_and_normalises_only_the_step_times():
    raw = ('h0,h1,h2,h3,h4,h5,h6,h7,h8,h9,a_s,b_s,c_s,d_s\r\n'
           f'{local_now("%Y-%m-%d %H:%M:%S")},"a ""q"", b","line\r\nbreak",,,,,on,,,0.25,,12.50,1.5\n')
    assert "".join(",".join(f) + end for f, end in parse_csv_raw(raw)) == raw  # joins back exactly
    view = normaliser().csv(raw)
    assert view["raw"].endswith('"line\r\nbreak",,,,,on,,,<s>,,<s>,1.5\n')  # 1.5: not votype's format
    assert view["rows"][1][:3] == ["<TS>", 'a "q", b', "line\r\nbreak"]


def test_errors_log_lines_may_carry_any_common_timestamp():
    """Q19: only the text after the timestamp is compared (the mutation run found "<TS>.123" left over)."""
    now = datetime.now(ZoneInfo(TZ))
    for stamp in (now.strftime("%Y-%m-%d %H:%M:%S"), now.isoformat(timespec="milliseconds"),
                  now.isoformat(timespec="seconds"), now.strftime("%Y-%m-%dT%H:%M:%S,123Z")):
        norm = normaliser()
        text = norm.text(f"{stamp} Polishing endpoint failed\n  second line\n")
        assert harness.LOG_TIMESTAMP.sub("<TS> ", text) == "<TS> Polishing endpoint failed\n  second line\n", stamp


# --- library reasons by category (user decision 2026-10-08, bd voice_input-l4h) --------------------

FAILED = "primary ASR service failed: request to http://<primary>/v1/audio/transcriptions failed: {}. Nothing was typed."
LIBRARY_TEXTS = [  # (a text a build reports, the same text normalised): every form harness.LIBRARY_FORMS knows
    (FAILED.format("<urlopen error [Errno 111] Connection refused>"), FAILED.format("<library: connection refused>")),
    (FAILED.format("[Errno 111] Connection refused"), FAILED.format("<library: connection refused>")),
    (FAILED.format("<urlopen error [Errno 104] Connection reset by peer>"), FAILED.format("<library: connection reset>")),
    (FAILED.format("<urlopen error [Errno 113] No route to host>"), FAILED.format("<library: host unreachable>")),
    (FAILED.format("<urlopen error [Errno 101] Network is unreachable>"),
     FAILED.format("<library: network unreachable>")),
    (FAILED.format("<urlopen error [Errno -2] Name or service not known>"),
     FAILED.format("<library: host name not resolved>")),
    (FAILED.format("<urlopen error [Errno -3] Temporary failure in name resolution>"),
     FAILED.format("<library: host name not resolved>")),
    (FAILED.format("<urlopen error [Errno -5] No address associated with hostname>"),
     FAILED.format("<library: host name not resolved>")),
    (FAILED.format("<urlopen error getaddrinfo returns an empty list>"),
     FAILED.format("<library: host name not resolved>")),
    (FAILED.format("<urlopen error timed out>"), FAILED.format("<library: timeout>")),
    (FAILED.format("<urlopen error [Errno 110] Connection timed out>"), FAILED.format("<library: timeout>")),
    (FAILED.format("<urlopen error unknown url type: ftp>"), FAILED.format("<library: unsupported URL scheme: ftp>")),
    (FAILED.format("<urlopen error no host given>"), FAILED.format("<library: no host in URL>")),
    (FAILED.format("Remote end closed connection without response"), FAILED.format("<library: connection closed>")),
    (FAILED.format("[Errno 32] Broken pipe"), FAILED.format("<library: connection closed>")),
    ("Internal error: IncompleteRead(0 bytes read, 10 more expected)", "Internal error: <library: response cut off>"),
    ("x failed its check: HTTP Error 404: Not Found", "x failed its check: <library: HTTP 404>"),
    ('{"ok": false, "message": "bad request: timed out"}', '{"ok": false, "message": "bad request: <library: timeout>"}'),
    ('{"ok": false, "errors": ["file is not a database"]}', '{"ok": false, "errors": ["<library: not a database>"]}'),
    ("bad request: Expecting value: line 1 column 1 (char 0)", "bad request: <library: invalid JSON>"),
    ("bad request: Extra data: line 1 column 5 (char 4)", "bad request: <library: invalid JSON>"),
    ("votype: [Errno 2] No such file or directory: '/tmp/run-1/in/missing.wav'\n",
     "votype: <library: file not found: <RUN>/in/missing.wav>\n"),
    ("cannot read the API key file /k: No such file or directory. Using",
     "cannot read the API key file /k: <library: file not found>. Using"),
    ("Training data row not saved to /c: Is a directory.", "Training data row not saved to /c: <library: is a directory>."),
    ("Training data row not saved to /c: [Errno 21] Is a directory.",
     "Training data row not saved to /c: <library: is a directory>."),
    ("no log: /l: Permission denied", "no log: /l: <library: permission denied>"),
    ("[Errno 13] Permission denied: \"it's\"", "<library: permission denied: it's>"),
    ("[Errno 28] No space left on device", "<library: disk full>"),
    ("[Errno 30] Read-only file system: '/r'", "<library: read-only file system: /r>"),
    ("[Errno 20] Not a directory: '/f/x'", "<library: not a directory: /f/x>"),
    ("[Errno 17] File exists: '/f'", "<library: file exists: /f>"),
    ("desktop notification failed: FileNotFoundError(2, 'No such file or directory')",
     "desktop notification failed: <library: file not found>"),
    ("Command '['gsettings', 'get', 'x']' timed out after 10 seconds", "<library: timeout: gsettings get x after 10 s>"),
    ("votype: file does not start with RIFF id\n", "votype: <library: not a WAV file>\n"),
    ("Could not process r.wav: not a WAVE file. Nothing", "Could not process r.wav: <library: not a WAV file>. Nothing"),
    ("x: fmt chunk and/or data chunk missing", "x: <library: damaged WAV file>"),
    ("x: data chunk before fmt chunk", "x: <library: damaged WAV file>"),
    ("x: unknown format: 3", "x: <library: unsupported WAV format: 3>"),
    ("the settings database /s is damaged (file is not a database); run",
     "the settings database /s is damaged (<library: not a database>); run"),
    ("Polishing model: unknown (database disk image is malformed)",
     "Polishing model: unknown (<library: damaged database>)"),
    ("settings database: database is locked", "settings database: <library: database locked>"),
    ("settings database: unable to open database file", "settings database: <library: cannot open database>"),
    ("settings database: attempt to write a readonly database", "settings database: <library: read-only database>"),
    ("primary ASR service failed: response has no text: {'error': 'x', 'n': [1, None, True]}. Nothing was typed.",
     'primary ASR service failed: response has no text: <library: reply data: {"error": "x", "n": [1, null, true]}>. '
     "Nothing was typed."),
    ("Polishing endpoint failed: unexpected response: {'choices': []}. Using",
     'Polishing endpoint failed: unexpected response: <library: reply data: {"choices": []}>. Using'),
    ("response has no text: 'a}.b'. x", 'response has no text: <library: reply data: "a}.b">. x'),
    ("response has no text: None. x", "response has no text: <library: reply data: null>. x"),
]
NOT_LIBRARY = [  # votype's own words, or a form not listed: compared as they are
    "votype: Polishing endpoint failed: no response within 1 s from http://<polish>/v1/chat/completions.",
    "Could not type the text (xclip timed out): x",
    "Internal error: garbage status line\r\n",
    "[Errno 999] Something new",
    "[Errno 2] Some other words: '/x'",
    'HTTP 500 from http://<primary>/v1/audio/transcriptions: {"error": "boom"}',
    "invalid URL 'ftp://example.org/v1': expected http(s)://host[:port][/path]",
    "the endpoint does not offer the Polishing model 'm'; it offers: a, b",
    "response has no text: {1, 2}. x",
]


def test_every_library_form_is_replaced_by_its_category_and_nothing_else():
    norm = normaliser()
    for text, normalised in LIBRARY_TEXTS:
        assert norm.message(text) == normalised, text
    for text in NOT_LIBRARY:
        assert norm.message(text) == text


NO_TEXT = "response has no text"


def _failure(norm, reason: str, words: str = "request to http://<primary>/v1/audio/transcriptions failed") -> dict:
    """The observed parts of a failed Recording: the reason in stderr, a notification and errors.log."""
    text = f"primary ASR service failed: {words}: {reason}. Nothing was typed."
    return {"stderr": norm.message(f"votype: {text}\n"), "body": norm.message(text),
            "errors.log": norm.message(f"<TS> {text}\n")}


def test_library_reasons_of_one_category_give_no_difference():
    norm = normaliser()
    for a, b in [("<urlopen error [Errno 111] Connection refused>", "[Errno 111] Connection refused"),
                 ("<urlopen error [Errno 111] Connection refused>", "ConnectionRefusedError(111, 'Connection refused')"),
                 ("[Errno -2] Name or service not known", "<urlopen error getaddrinfo returns an empty list>"),
                 ("timed out", "[Errno 110] Connection timed out"),
                 ("No such file or directory", "[Errno 2] No such file or directory")]:
        assert differences(_failure(norm, a), _failure(norm, b)) == [], (a, b)
    reply = "{'error': 'x', 'n': [1, None, True]}"
    same_as_json = '{"n": [1, null, true], "error": "x"}'
    assert differences(_failure(norm, reply, NO_TEXT), _failure(norm, same_as_json, NO_TEXT)) == []


def test_another_category_or_other_own_words_give_a_difference():
    norm = normaliser()
    refused = "<urlopen error [Errno 111] Connection refused>"
    for a, b in [(refused, "<urlopen error timed out>"), (refused, "[Errno 104] Connection reset by peer"),
                 ("No such file or directory", "Permission denied"),
                 ("[Errno 2] No such file or directory: '/a'", "[Errno 2] No such file or directory: '/b'"),
                 ("[Errno 2] No such file or directory: '/a'", "[Errno 2] No such file or directory"),
                 ("HTTP Error 404: Not Found", "HTTP Error 410: Gone")]:
        assert len(differences(_failure(norm, a), _failure(norm, b))) == 3, (a, b)
    for a, b in [("{'error': 'x', 'n': [1, None, True]}", "{'error': 'x', 'n': [1, None]}"), ("{'n': 1}", "{'n': 1.0}")]:
        assert len(differences(_failure(norm, a, NO_TEXT), _failure(norm, b, NO_TEXT))) == 3, (a, b)
    for words in ("request to http://<primary>/v1 failed", "request failed with"):
        assert len(differences(_failure(norm, refused), _failure(norm, refused, words))) == 3, words
