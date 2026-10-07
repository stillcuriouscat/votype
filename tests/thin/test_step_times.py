"""How long each step of a Recording took, stored in the Training data CSV.

The old version logged it for every Recording (voice_input.py:1276-1287 "TIMING primary ASR /
secondary ASR", :1209-1210 "PP output (N s)" in `git show 0325bf6^`). It is kept as four columns
appended to the CSV: primary_asr_s, secondary_asr_s, polish_s and typing_s, in seconds with two
decimals, empty for a step that did not run. Each ASR column is the wall time until that service
had answered every piece; Polish is timed until its reply or its failure; typing until the text was
handed to the window. Older CSV files get the new columns appended to their header; their rows stay
byte for byte as they were.

Black-box: `votype transcribe` and the daemon run as processes; the daemon types into a real GTK window
(tests/session_daemon.py). The CLI's failure notifications go to a session bus nobody listens on
(tests/thin/conftest.py), so they fail quietly and never reach the user's desktop.
"""

import csv
from pathlib import Path

import pytest

from tests import settings_db, votype_cmd
from tests.blackbox_daemon import daemons  # noqa: F401 - fixture
from tests.fake_http import asr_reply, polish_reply
from tests.real_session import tone, write_wav
from tests.session_daemon import (  # noqa: F401 - dictation and fixture_wav are fixtures
    LONG_PRIMARY,
    MODEL,
    POLISHED,
    SECONDARY_TEXT,
    dictation,
    execve_delay,
    fixture_wav,
)
from tests.transcribe_run import csv_records

PREVIOUS_HEADER = ["timestamp", "audio_path", "primary_asr", "secondary_asr", "polished", "post_processor",
                   "failed_step", "polish", "asr_service", "asr_model"]  # 2026-10-02..05
TIME_COLUMNS = ["primary_asr_s", "secondary_asr_s", "polish_s", "typing_s"]
HEADER = PREVIOUS_HEADER + TIME_COLUMNS
SLACK_S = 1.5  # scheduling and HTTP overhead in the sandbox


def seconds(value: str) -> float:
    assert value == f"{float(value):.2f}", value
    return float(value)


def assert_took(value: str, at_least_s: float) -> None:
    assert at_least_s <= seconds(value) < at_least_s + SLACK_S, value


@pytest.fixture
def recording(tmp_path) -> Path:
    return write_wav(tmp_path / "recording.wav", tone(0.5, 3000))


@pytest.fixture
def api_key_file(tmp_path) -> Path:
    path = tmp_path / "client_api_key"
    path.write_text("test-secret-key\n")
    return path


@pytest.fixture
def config_root(tmp_path) -> Path:
    return tmp_path / "config-root"


def run_cli(recording, config_root, api_key_file, primary, secondary, polishing):
    """`votype transcribe` with the three services stored as on (as the old harness stored them) and passed
    as flags."""
    settings_db.write_rows(config_root, settings_db.all_on_rows(primary.base_url, secondary.base_url,
                                                                polishing.base_url, api_key_file, MODEL))
    return votype_cmd.run(
        "--root", config_root, "transcribe", recording,
        "--primary-asr", primary.base_url, "--secondary-asr", secondary.base_url,
        "--polishing-endpoint", polishing.base_url, "--polishing-model", MODEL,
        "--api-key-file", api_key_file)


def test_time_columns_are_appended_to_the_header(fake_service, recording, config_root, api_key_file):
    result = run_cli(recording, config_root, api_key_file, fake_service(asr_reply(LONG_PRIMARY)),
                     fake_service(asr_reply(SECONDARY_TEXT)), fake_service(polish_reply(POLISHED)))

    assert result.returncode == 0, result
    with open(config_root / "transcriptions.csv", newline="", encoding="utf-8") as f:
        header = next(csv.reader(f))
    assert header[-4:] == TIME_COLUMNS
    assert header[:10] == ["timestamp", "audio_path", "primary_asr", "secondary_asr", "polished",
                           "post_processor", "failed_step", "polish", "asr_service", "asr_model"]


def test_each_asr_service_and_polish_are_timed(fake_service, recording, config_root, api_key_file):
    primary = fake_service(asr_reply(LONG_PRIMARY), delay_s=0.3)
    secondary = fake_service(asr_reply(SECONDARY_TEXT), delay_s=0.8)
    polishing = fake_service(polish_reply(POLISHED), delay_s=0.5)

    result = run_cli(recording, config_root, api_key_file, primary, secondary, polishing)

    assert result.returncode == 0, result
    [row] = csv_records(config_root)
    assert_took(row["primary_asr_s"], 0.3)
    assert_took(row["secondary_asr_s"], 0.8)
    assert_took(row["polish_s"], 0.5)
    assert row["typing_s"] == ""  # `votype transcribe` prints the text, it types nothing


def test_failed_polish_is_timed_until_it_failed(fake_service, recording, config_root, api_key_file):
    primary = fake_service(asr_reply(LONG_PRIMARY))
    secondary = fake_service(asr_reply(SECONDARY_TEXT))
    polishing = fake_service(lambda _request: (500, {"error": "boom"}), delay_s=0.4)

    result = run_cli(recording, config_root, api_key_file, primary, secondary, polishing)

    assert result.returncode == 0, result
    [row] = csv_records(config_root)
    assert row["failed_step"] == "polish"
    assert_took(row["polish_s"], 0.4)


def test_short_transcript_has_no_polish_time(fake_service, recording, config_root, api_key_file):
    primary = fake_service(asr_reply("好的。"))
    secondary = fake_service(asr_reply(SECONDARY_TEXT))
    polishing = fake_service(polish_reply("never used"))

    result = run_cli(recording, config_root, api_key_file, primary, secondary, polishing)

    assert result.returncode == 0, result
    [row] = csv_records(config_root)
    assert row["polish"] == "short"
    assert seconds(row["primary_asr_s"]) >= 0 and seconds(row["secondary_asr_s"]) >= 0
    assert row["polish_s"] == ""


@pytest.mark.parametrize("single_asr,timed,untimed", [
    ("primary-asr", "primary_asr_s", "secondary_asr_s"),
    ("secondary-asr", "secondary_asr_s", "primary_asr_s"),
], ids=["primary", "secondary"])
def test_polish_off_times_only_the_single_asr(fake_service, recording, config_root, single_asr, timed, untimed):
    primary = fake_service(asr_reply("主识别文本。"), delay_s=0.3)
    secondary = fake_service(asr_reply("副识别文本。"), delay_s=0.3)
    settings_db.write_rows(config_root, {
        "primary-asr": primary.base_url, "secondary-asr": secondary.base_url, "secondary-asr-state": "on",
        "polish": "off", "phoneme-service-state": "off", "single-asr": single_asr})

    result = votype_cmd.run("--root", config_root, "transcribe", recording)

    assert result.returncode == 0, result
    [row] = csv_records(config_root)
    assert_took(row[timed], 0.3)
    assert row[untimed] == "" and row["polish_s"] == "" and row["typing_s"] == ""


XDOTOOL_DELAY_US = 300_000  # typing into a GTK window runs xdotool twice (getactivewindow, key): 0.6 s more


def test_daemon_times_typing_and_writes_the_row_after_it(dictation, tmp_path):
    app = dictation(polish_delay_s=0.3, fault=execve_delay(tmp_path / "xdotool.strace", XDOTOOL_DELAY_US))

    app.toggle_round()

    assert app.wait_typed([POLISHED])
    [row] = csv_records(app.root)
    assert_took(row["polish_s"], 0.3)
    assert_took(row["typing_s"], 0.6)


def test_daemon_that_typed_nothing_has_no_typing_time(dictation):
    app = dictation(primary_reply=asr_reply("。"))  # silence

    app.toggle_round()

    app.nothing_typed()
    [row] = csv_records(app.root)
    assert row["typing_s"] == "" and row["polish_s"] == ""


def test_csv_with_the_previous_header_gets_the_time_columns(fake_service, recording, config_root, api_key_file):
    """transcriptions.csv written by the 2026-10-02..05 versions (10 columns) stays readable."""
    config_root.mkdir()
    old_row = ["2026-10-04 10:00:00", "/r/recording_1.wav", "主", "secondary", "主。", "gpt-5.6-terra", "",
               "on", "", ""]
    with open(config_root / "transcriptions.csv", "w", newline="", encoding="utf-8") as f:
        csv.writer(f).writerows([PREVIOUS_HEADER, old_row])
    old_row_bytes = (config_root / "transcriptions.csv").read_bytes().split(b"\n", 1)[1]

    result = run_cli(recording, config_root, api_key_file, fake_service(asr_reply(LONG_PRIMARY)),
                     fake_service(asr_reply(SECONDARY_TEXT)), fake_service(polish_reply(POLISHED)))

    assert result.returncode == 0, result
    content = (config_root / "transcriptions.csv").read_bytes()
    assert content.split(b"\r\n", 1)[0].decode() == ",".join(HEADER)
    assert old_row_bytes in content
    old, new = csv_records(config_root)
    assert [old[column] for column in PREVIOUS_HEADER] == old_row
    assert all(old[column] in (None, "") for column in TIME_COLUMNS)
    assert seconds(new["polish_s"]) >= 0
