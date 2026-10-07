"""tests/settings_db.py writes settings.db exactly as votype's own save does.

The proof: the same Settings stored once by the helper and once by votype (`votype settings set`, the
settings page) give the same rows and the same table.
"""

import json
import re
import sqlite3
import urllib.request
from contextlib import closing
from urllib.parse import urlsplit

import pytest

from tests import settings_db, votype_cmd
from tests.fake_http import asr_reply, openai_endpoint

TIMESTAMP = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d")


@pytest.fixture
def services(fake_service, tmp_path):
    """Fake primary + secondary ASR services, a Polishing endpoint offering test-model, and a key file."""
    key_file = tmp_path / "client_api_key"
    key_file.write_text("test-key\n")
    return (fake_service(asr_reply("主")).base_url, fake_service(asr_reply("secondary")).base_url,
            fake_service(openai_endpoint("好。", ["test-model"])).base_url, str(key_file))


def table_sql(root) -> str:
    with closing(sqlite3.connect(settings_db.db_path(root))) as db:
        return db.execute("SELECT sql FROM sqlite_master WHERE name = 'settings'").fetchone()[0]


def assert_same_database(helper_root, votype_root) -> None:
    helper, written = settings_db.read_rows_with_times(helper_root), settings_db.read_rows_with_times(votype_root)
    assert {k: v for k, (v, _) in helper.items()} == {k: v for k, (v, _) in written.items()}
    assert all(TIMESTAMP.fullmatch(at) for _, at in [*helper.values(), *written.values()]), (helper, written)
    assert table_sql(helper_root) == table_sql(votype_root)


def test_rows_match_votype_settings_set(services, tmp_path):
    primary, secondary, polishing, key_file = services
    by_votype = tmp_path / "by-votype"
    for key, value in (("primary-asr", primary), ("secondary-asr", secondary), ("secondary-asr-state", "on"),
                       ("polishing-endpoint", polishing), ("polishing-model", "test-model"),
                       ("api-key-file", key_file), ("polish", "on")):
        result = votype_cmd.run("--root", by_votype, "settings", "set", key, value)
        assert result.returncode == 0, result.stderr

    written = settings_db.write_rows(tmp_path / "by-helper",
                                     settings_db.all_on_rows(primary, secondary, polishing, key_file))

    assert_same_database(tmp_path / "by-helper", by_votype)
    assert settings_db.read_rows(by_votype) == {k: v for k, v in written.items() if v}


def test_rows_of_the_primary_alone_match_votype_settings_set(services, tmp_path):
    """The first save (only a primary ASR URL) writes every switch row as off and the single ASR."""
    primary = services[0]
    by_votype = tmp_path / "by-votype"
    assert votype_cmd.run("--root", by_votype, "settings", "set", "primary-asr", primary).returncode == 0

    settings_db.write_rows(tmp_path / "by-helper", primary_asr=primary)

    assert_same_database(tmp_path / "by-helper", by_votype)
    assert settings_db.read_rows(by_votype) == {
        "primary-asr": primary, "secondary-asr-state": "off", "polish": "off", "phoneme-service-state": "off",
        "single-asr": "primary-asr"}


def test_timeout_rows_match_votype_settings_set(services, tmp_path):
    """A timeout is stored as votype's seconds text; one set to "" has no row."""
    primary = services[0]
    timeouts = {"asr-timeout-s": "45", "asr-timeout-s-per-audio-s": "0", "polish-timeout-s": "12.5",
                "long-polish-base-s": "", "long-polish-s-per-char": "0.03"}
    by_votype = tmp_path / "by-votype"
    for key, value in (("primary-asr", primary), *timeouts.items()):
        result = votype_cmd.run("--root", by_votype, "settings", "set", key, value)
        assert result.returncode == 0, result.stderr

    settings_db.write_rows(tmp_path / "by-helper", timeouts, primary_asr=primary)

    assert_same_database(tmp_path / "by-helper", by_votype)
    assert "long-polish-base-s" not in settings_db.read_rows(by_votype)


def page_save(page_url: str, rows: dict) -> dict:
    parts = urlsplit(page_url)
    request = urllib.request.Request(
        f"{parts.scheme}://{parts.netloc}/api/save", data=json.dumps({"rows": rows}).encode(), method="POST",
        headers={"Content-Type": "application/json", "Host": parts.netloc,
                 "X-Votype-Token": parts.query.removeprefix("token=")})
    with urllib.request.urlopen(request, timeout=30) as reply:
        return json.load(reply)


def test_rows_match_a_save_on_the_settings_page(services, daemons, tmp_path):
    primary, secondary, polishing, key_file = services
    by_page = tmp_path / "by-page"
    rows = settings_db.all_on_rows(primary, secondary, polishing, key_file, single_asr="secondary-asr")
    daemon = daemons(by_page)
    page_url = daemon.votype("settings", "page").stdout.strip()

    reply = page_save(page_url, rows)

    assert reply["ok"], reply
    settings_db.write_rows(tmp_path / "by-helper", rows)
    assert_same_database(tmp_path / "by-helper", by_page)


def test_votype_reads_the_rows_the_helper_writes(tmp_path):
    """Switch rows are explicit: a secondary ASR URL with its switch off is off."""
    root = tmp_path / "root"
    settings_db.write_rows(root, primary_asr="http://127.0.0.1:9/v1", secondary_asr="http://127.0.0.1:10/v1")

    shown = votype_cmd.run("--root", root, "settings", "show")

    assert shown.returncode == 0, shown.stderr
    assert shown.stdout.splitlines() == [
        "primary-asr = http://127.0.0.1:9/v1", "secondary-asr = http://127.0.0.1:10/v1",
        "secondary-asr-state = off", "polishing-endpoint = (not set)", "polish = off",
        "polishing-model = (not set)", "api-key-file = (not set)", "phoneme-service = (not set)",
        "phoneme-service-state = off", "single-asr = primary-asr"]


def test_empty_values_have_no_row_and_unknown_rows_stay(tmp_path):
    root = tmp_path / "root"
    settings_db.update_rows(root, {"row-of-a-newer-version": "kept"})
    settings_db.write_rows(root, primary_asr="http://a/v1", polishing_model="m")

    settings_db.write_rows(root, primary_asr="http://a/v1")

    assert settings_db.read_rows(root) == {
        "primary-asr": "http://a/v1", "secondary-asr-state": "off", "polish": "off",
        "phoneme-service-state": "off", "single-asr": "primary-asr", "row-of-a-newer-version": "kept"}


def test_switch_rows_must_be_on_or_off(tmp_path):
    with pytest.raises(ValueError, match="switch polish"):
        settings_db.write_rows(tmp_path / "root", primary_asr="http://a/v1", polish="")
    assert settings_db.read_rows(tmp_path / "root") is None


def test_update_rows_can_remove_a_switch_row_as_an_older_version_stored_it(tmp_path):
    root = tmp_path / "root"
    settings_db.write_rows(root, primary_asr="http://a/v1", secondary_asr="http://b/v1")

    settings_db.update_rows(root, {"secondary-asr-state": ""})

    assert "secondary-asr-state" not in settings_db.read_rows(root)
    shown = votype_cmd.run("--root", root, "settings", "show")
    assert "secondary-asr-state = on" in shown.stdout.splitlines()  # a URL without a switch row reads as on


def test_configured_and_missing_database(tmp_path):
    root = tmp_path / "root"
    assert settings_db.read_rows(root) is None and not settings_db.configured(root)
    settings_db.update_rows(root, {"polishing-model": "m"})
    assert not settings_db.configured(root)
    settings_db.update_rows(root, {"primary-asr": "http://a/v1"})
    assert settings_db.configured(root)
