"""How long each step of a Recording took, stored in the Training data CSV.

The old version logged it for every Recording (voice_input.py:1276-1287 "TIMING primary ASR /
secondary ASR", :1209-1210 "PP output (N s)" in `git show 0325bf6^`). It is kept as four columns
appended to the CSV: primary_asr_s, secondary_asr_s, polish_s and typing_s, in seconds with two
decimals, empty for a step that did not run. Each ASR column is the wall time until that service
had answered every piece; Polish is timed until its reply or its failure; typing until the text was
handed to the window. Older CSV files get the new columns appended to their header; their rows stay
byte for byte as they were.
"""

import csv

import pytest

from tests.thin.conftest import LONG_PRIMARY, asr_reply, polish_reply, store, store_services
from tests.thin.test_daemon import start_daemon, toggle_round  # noqa: F401 - start_daemon is a fixture
from votype import cli, settings, training_data
from votype.config import ConfigRoot

TIME_COLUMNS = ["primary_asr_s", "secondary_asr_s", "polish_s", "typing_s"]
SLACK_S = 1.5  # scheduling and HTTP overhead in the sandbox


def rows(config_root) -> list[dict]:
    with open(config_root / "transcriptions.csv", newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def seconds(value: str) -> float:
    assert value == f"{float(value):.2f}", value
    return float(value)


def assert_took(value: str, at_least_s: float) -> None:
    assert at_least_s <= seconds(value) < at_least_s + SLACK_S, value


def run_cli(recording, config_root, api_key_file, primary, secondary, polishing):
    store_services(config_root, primary.base_url, secondary.base_url, polishing.base_url, api_key_file)
    return cli.main([
        "--root", str(config_root), "transcribe", str(recording),
        "--primary-asr", primary.base_url, "--secondary-asr", secondary.base_url,
        "--polishing-endpoint", polishing.base_url, "--polishing-model", "test-model",
        "--api-key-file", str(api_key_file),
    ])


def test_time_columns_are_appended_to_the_header():
    assert training_data.CSV_HEADER[-4:] == TIME_COLUMNS
    assert training_data.CSV_HEADER[:10] == ["timestamp", "audio_path", "primary_asr", "secondary_asr", "polished",
                                             "post_processor", "failed_step", "polish", "asr_service", "asr_model"]


def test_each_asr_service_and_polish_are_timed(fake_service, recording, config_root, api_key_file):
    primary = fake_service(asr_reply(LONG_PRIMARY), delay_s=0.3)
    secondary = fake_service(asr_reply("secondary text"), delay_s=0.8)
    polishing = fake_service(polish_reply("打好的字。"), delay_s=0.5)

    assert run_cli(recording, config_root, api_key_file, primary, secondary, polishing) == 0

    [row] = rows(config_root)
    assert_took(row["primary_asr_s"], 0.3)
    assert_took(row["secondary_asr_s"], 0.8)
    assert_took(row["polish_s"], 0.5)
    assert row["typing_s"] == ""  # `votype transcribe` prints the text, it types nothing


def test_failed_polish_is_timed_until_it_failed(fake_service, recording, config_root, api_key_file):
    primary = fake_service(asr_reply(LONG_PRIMARY))
    secondary = fake_service(asr_reply("secondary text"))
    polishing = fake_service(lambda _request: (500, {"error": "boom"}), delay_s=0.4)

    assert run_cli(recording, config_root, api_key_file, primary, secondary, polishing) == 0

    [row] = rows(config_root)
    assert row["failed_step"] == "polish"
    assert_took(row["polish_s"], 0.4)


def test_short_transcript_has_no_polish_time(fake_service, recording, config_root, api_key_file):
    primary = fake_service(asr_reply("好的。"))
    secondary = fake_service(asr_reply("secondary text"))
    polishing = fake_service(polish_reply("never used"))

    assert run_cli(recording, config_root, api_key_file, primary, secondary, polishing) == 0

    [row] = rows(config_root)
    assert row["polish"] == "short"
    assert seconds(row["primary_asr_s"]) >= 0 and seconds(row["secondary_asr_s"]) >= 0
    assert row["polish_s"] == ""


@pytest.mark.parametrize("single_asr,timed,untimed", [
    (settings.PRIMARY_ASR, "primary_asr_s", "secondary_asr_s"),
    (settings.SECONDARY_ASR, "secondary_asr_s", "primary_asr_s"),
], ids=["primary", "secondary"])
def test_polish_off_times_only_the_single_asr(fake_service, recording, config_root, single_asr, timed, untimed):
    root = ConfigRoot(config_root)
    primary = fake_service(asr_reply("主识别文本。"), delay_s=0.3)
    secondary = fake_service(asr_reply("副识别文本。"), delay_s=0.3)
    store(root, settings.Settings(primary_asr=primary.base_url, secondary_asr=secondary.base_url,
                                  secondary_asr_on=True, single_asr=single_asr))  # Polish off

    assert cli.main(["--root", str(config_root), "transcribe", str(recording)]) == 0

    [row] = rows(config_root)
    assert_took(row[timed], 0.3)
    assert row[untimed] == "" and row["polish_s"] == "" and row["typing_s"] == ""


def test_daemon_times_typing_and_writes_the_row_after_it(start_daemon):  # noqa: F811 - pytest fixture
    under_test = start_daemon(polish_delay_s=0.3, typing_delay_s=0.6)

    toggle_round(under_test)

    assert under_test.typed == ["打好的字。"]
    [row] = rows(under_test.root)
    assert_took(row["polish_s"], 0.3)
    assert_took(row["typing_s"], 0.6)


def test_daemon_that_typed_nothing_has_no_typing_time(start_daemon):  # noqa: F811 - pytest fixture
    under_test = start_daemon(primary_reply=asr_reply("。"))  # silence

    toggle_round(under_test)

    assert under_test.typed == []
    [row] = rows(under_test.root)
    assert row["typing_s"] == "" and row["polish_s"] == ""


def test_csv_with_the_previous_header_gets_the_time_columns(fake_service, recording, config_root, api_key_file):
    """transcriptions.csv written by the 2026-10-02..05 versions (10 columns) stays readable."""
    config_root.mkdir()
    previous_header = training_data.CSV_HEADER[:10]
    old_row = ["2026-10-04 10:00:00", "/r/recording_1.wav", "主", "secondary", "主。", "gpt-5.6-terra", "",
               "on", "", ""]
    with open(config_root / "transcriptions.csv", "w", newline="", encoding="utf-8") as f:
        csv.writer(f).writerows([previous_header, old_row])
    old_row_bytes = (config_root / "transcriptions.csv").read_bytes().split(b"\n", 1)[1]
    primary = fake_service(asr_reply(LONG_PRIMARY))
    secondary = fake_service(asr_reply("secondary text"))
    polishing = fake_service(polish_reply("打好的字。"))

    assert run_cli(recording, config_root, api_key_file, primary, secondary, polishing) == 0

    content = (config_root / "transcriptions.csv").read_bytes()
    assert content.split(b"\r\n", 1)[0].decode() == ",".join(training_data.CSV_HEADER)
    assert old_row_bytes in content
    old, new = rows(config_root)
    assert [old[column] for column in previous_header] == old_row
    assert all(old[column] in (None, "") for column in TIME_COLUMNS)
    assert seconds(new["polish_s"]) >= 0
