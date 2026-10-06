"""R9: the ASR and Polish timeouts are Settings (user decision 2026-10-06).

Five rows in settings.db, changed with `votype settings set` or on the settings page; Setup does
not ask about them. A missing row is the timeout Votype used before they were settings, so a
database without these rows (every Production database of 2026-10-06) behaves exactly as before.
"""

import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests.drivers.setup_driver import CLEAR, ENTER, drive, votype_command
from tests.thin.conftest import LONG_PRIMARY, all_on, asr_reply, openai_endpoint, polish_reply, store, tone, \
    write_wav
from votype import asr, cli, polish, settings
from votype.config import ConfigRoot

REPO_ROOT = Path(__file__).resolve().parents[2]
TIMEOUT_KEYS = ("asr-timeout-s", "asr-timeout-s-per-audio-s", "polish-timeout-s", "long-polish-base-s",
                "long-polish-s-per-char")
POLISHED = "最终文本。"
SLOW_S = 3.0  # a fake service this slow answers after any short timeout below


def votype(config_root, *args) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-m", "votype", "--root", str(config_root), *args],
                          cwd=REPO_ROOT, capture_output=True, text=True, timeout=60)


def db_rows(config_root) -> dict:
    with sqlite3.connect(Path(config_root) / "settings.db") as db:
        return dict(db.execute("SELECT key, value FROM settings").fetchall())


@pytest.fixture
def services(fake_service, config_root, api_key_file):
    """Factory: fake primary, secondary and Polishing endpoint, stored as on with the given Settings fields."""

    def start(asr_delay_s=0.0, polish_delay_s=0.0, **fields):
        primary = fake_service(asr_reply(LONG_PRIMARY), delay_s=asr_delay_s)
        secondary = fake_service(asr_reply("secondary text"))
        polishing = fake_service(openai_endpoint(POLISHED, ["test-model"]), delay_s=polish_delay_s)
        store(config_root, all_on(primary.base_url, secondary.base_url, polishing.base_url, api_key_file,
                                  **fields))
        return primary, secondary, polishing

    return start


# --- the defaults: a missing row is today's timeout -------------------------------------------


def test_the_defaults_are_the_timeouts_votype_used_before_they_were_settings():
    assert (asr.ASR_TIMEOUT_S, asr.ASR_TIMEOUT_S_PER_AUDIO_S) == (30.0, 0.3)
    assert (polish.POLISH_TIMEOUT_S, polish.LONG_POLISH_BASE_S, polish.LONG_POLISH_S_PER_CHAR) == (30.0, 60.0, 0.03)


def test_a_database_without_timeout_rows_uses_the_defaults(services, config_root, recording, monkeypatch, capsys):
    """No row: the module constant applies (shortened here, as the long-recording tests do)."""
    services(asr_delay_s=SLOW_S)
    monkeypatch.setattr(asr, "ASR_TIMEOUT_S", 0.5)
    monkeypatch.setattr(asr, "ASR_TIMEOUT_S_PER_AUDIO_S", 0.0)

    assert cli.main(["--root", str(config_root), "transcribe", str(recording)]) == 1

    assert not set(TIMEOUT_KEYS) & set(db_rows(config_root))
    assert "primary ASR service failed: no response within 0.5 s" in capsys.readouterr().err


def test_without_timeout_rows_slow_services_still_answer_in_time(services, config_root, recording):
    services(asr_delay_s=1.5, polish_delay_s=1.5)

    result = votype(config_root, "transcribe", str(recording))

    assert (result.returncode, result.stdout, result.stderr) == (0, f"{POLISHED}\n", "")


# --- the stored timeouts apply to the next Recording -------------------------------------------


def test_a_short_asr_timeout_in_settings_db_times_out_a_slow_asr_service(services, config_root, recording):
    services(asr_delay_s=SLOW_S, asr_timeout_s=0.5, asr_timeout_s_per_audio_s=0.0)

    started = time.monotonic()
    result = votype(config_root, "transcribe", str(recording))

    assert result.returncode == 1 and result.stdout == ""
    assert "primary ASR service failed: no response within 0.5 s" in result.stderr
    assert time.monotonic() - started < SLOW_S + 2  # did not wait for the slow service


def test_the_per_second_asr_setting_lengthens_the_timeout_of_longer_audio(services, config_root, tmp_path):
    recording = write_wav(tmp_path / "ten-seconds.wav", tone(10.0, 3000))
    services(asr_delay_s=1.5, asr_timeout_s=0.5, asr_timeout_s_per_audio_s=0.3)  # 10 s of audio: 3 s

    result = votype(config_root, "transcribe", str(recording))

    assert (result.returncode, result.stdout, result.stderr) == (0, f"{POLISHED}\n", "")


def test_a_short_polish_timeout_in_settings_db_types_the_primary_text(services, config_root, recording):
    services(polish_delay_s=SLOW_S, polish_timeout_s=0.5)

    result = votype(config_root, "transcribe", str(recording))

    assert result.returncode == 0 and result.stdout == f"{LONG_PRIMARY}\n"
    assert "Polishing endpoint failed: no response within 0.5 s" in result.stderr


def test_a_timeout_set_with_the_cli_applies_to_the_next_recording(services, config_root, recording):
    services(polish_delay_s=SLOW_S)
    assert votype(config_root, "settings", "set", "polish-timeout-s", "0.5").returncode == 0

    result = votype(config_root, "transcribe", str(recording))

    assert result.stdout == f"{LONG_PRIMARY}\n"
    assert "Polishing endpoint failed: no response within 0.5 s" in result.stderr


# --- votype settings set / show -----------------------------------------------------------------


GREATER_THAN_0 = "a number of seconds greater than 0"
ZERO_OR_MORE = "a number of seconds, 0 or more"


@pytest.mark.parametrize("key, value, expected", [
    ("asr-timeout-s", "0", GREATER_THAN_0),
    ("asr-timeout-s", "-1", GREATER_THAN_0),
    ("polish-timeout-s", "abc", GREATER_THAN_0),
    ("polish-timeout-s", "nan", GREATER_THAN_0),
    ("long-polish-base-s", "inf", GREATER_THAN_0),
    ("asr-timeout-s-per-audio-s", "-0.1", ZERO_OR_MORE),
    ("long-polish-s-per-char", "1 s", ZERO_OR_MORE),
])
def test_set_rejects_an_invalid_timeout_and_saves_nothing(config_root, api_key_file, key, value, expected):
    store(config_root, all_on("http://127.0.0.1:1/v1", "http://127.0.0.1:1/v1", "http://127.0.0.1:1/v1",
                              api_key_file, polish_timeout_s=45.0))
    before = db_rows(config_root)

    result = votype(config_root, "settings", "set", key, value)

    assert result.returncode == 1
    assert result.stderr == f"votype: invalid {key} {value!r} (expected {expected})\n"
    assert db_rows(config_root) == before


@pytest.mark.parametrize("key, value", [
    ("asr-timeout-s", "45"),
    ("asr-timeout-s-per-audio-s", "0"),
    ("polish-timeout-s", "12.5"),
    ("long-polish-base-s", "90"),
    ("long-polish-s-per-char", "0"),
])
def test_set_stores_a_valid_timeout_and_show_prints_it(services, config_root, key, value):
    services()

    result = votype(config_root, "settings", "set", key, value)

    assert (result.returncode, result.stdout) == (0, f"{key} = {value}\n"), result.stderr
    assert db_rows(config_root)[key] == value
    assert f"{key} = {value}" in votype(config_root, "settings", "show").stdout.splitlines()


def test_set_to_empty_removes_the_row_and_the_default_applies_again(services, config_root):
    services(polish_timeout_s=12.5)

    result = votype(config_root, "settings", "set", "polish-timeout-s", "")

    assert (result.returncode, result.stdout) == (0, "polish-timeout-s = 30 (default)\n"), result.stderr
    assert "polish-timeout-s" not in db_rows(config_root)


def test_show_prints_no_timeout_rows_that_are_not_stored(services, config_root):
    services(long_polish_base_s=90.0)

    shown = votype(config_root, "settings", "show").stdout.splitlines()

    assert [line for line in shown if line.split(" = ")[0] in TIMEOUT_KEYS] == ["long-polish-base-s = 90"]


def test_a_damaged_timeout_row_is_ignored_and_the_default_applies(services, config_root):
    services()
    with sqlite3.connect(config_root / "settings.db") as db:
        db.execute("INSERT INTO settings VALUES ('polish-timeout-s', 'soon', 'now')")

    assert settings.load(ConfigRoot(config_root)).polish_timeout_s is None


# --- votype setup does not ask about them -------------------------------------------------------


def run_setup(config_root, primary_url: str, primary_answer: str):
    answers = [("primary-asr", primary_answer), ("secondary-asr", CLEAR), ("polishing-endpoint", CLEAR),
               ("phoneme-service", CLEAR)]
    result = drive(votype_command(config_root), answers)
    assert result.exit_code == 0, result.transcript
    assert result.asked == ["primary-asr", "secondary-asr", "polishing-endpoint", "phoneme-service"]
    assert "timeout" not in result.transcript.lower()
    return result


def test_setup_does_not_ask_about_timeouts_and_stores_no_timeout_rows(fake_service, config_root):
    primary = fake_service(asr_reply(""))

    run_setup(config_root, primary.base_url, primary.base_url)

    rows = db_rows(config_root)
    assert rows["primary-asr"] == primary.base_url
    assert not set(TIMEOUT_KEYS) & set(rows)


def test_running_setup_again_keeps_the_stored_timeouts(fake_service, config_root):
    primary = fake_service(asr_reply(""))
    store(config_root, settings.Settings(primary_asr=primary.base_url, asr_timeout_s=45.0,
                                         long_polish_s_per_char=0.0))

    run_setup(config_root, primary.base_url, ENTER)

    rows = db_rows(config_root)
    assert (rows["asr-timeout-s"], rows["long-polish-s-per-char"]) == ("45", "0")
    assert not {"asr-timeout-s-per-audio-s", "polish-timeout-s", "long-polish-base-s"} & set(rows)
