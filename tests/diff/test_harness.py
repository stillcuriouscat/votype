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
