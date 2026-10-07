"""The settings page of the real daemon at the HTTP level: who may talk to it, and what save/models do.

Black-box: `votype --root R daemon --no-tray` runs as a process (tests/blackbox_daemon.py), the page URL is
what `votype settings page` prints, settings.db is read and written with plain sqlite3 (tests/settings_db.py).
The page in a real browser is covered by the Chinese scenarios in tests/features/.
"""

import json
import threading
import time
import urllib.request

import pytest

from tests import daemon_protocol, settings_db
from tests.blackbox_daemon import daemons  # noqa: F401 - fixture
from tests.fake_http import asr_reply, openai_endpoint
from tests.settings_page_client import URL, SettingsPage, page_url


@pytest.fixture
def root(config_root):
    return config_root


@pytest.fixture
def page(root, daemons) -> SettingsPage:
    daemons(root)
    return SettingsPage(page_url(root))


@pytest.fixture
def services(fake_service, root, api_key_file) -> dict:
    """The rows stored: the primary, the secondary ASR service and the Polishing endpoint (gpt-a, gpt-b) on."""
    primary = fake_service(asr_reply(""))
    secondary = fake_service(asr_reply(""))
    polishing = fake_service(openai_endpoint("x", ["gpt-a", "gpt-b"]))
    return shown(settings_db.write_rows(root, settings_db.all_on_rows(
        primary.base_url, secondary.base_url, polishing.base_url, api_key_file, "gpt-a")))


def shown(rows: dict) -> dict:
    """The rows as the page shows and saves them: the ten settings; a timeout only when it is set."""
    return {key: value for key, value in rows.items() if key not in settings_db.TIMEOUT_KEYS or value}


def stored(rows: dict) -> dict:
    """The rows a save of `rows` leaves in settings.db: an empty setting has no row."""
    return {key: value for key, value in rows.items() if value}


def test_page_url_is_local_with_a_long_random_token(root, daemons):
    first = daemons(root)
    url = page_url(root)
    match = URL.match(url)
    assert match, url
    token = match[2]
    assert len(token) >= 40
    page = SettingsPage(url)
    status, _headers, body = page.request("GET", f"/?token={token}", token=False)
    assert status == 200 and b"Votype Settings" in body

    assert first.stop() == 0
    daemon_protocol.wait_socket_free(root)
    daemons(root)
    second = page_url(root)

    assert URL.match(second) and URL.match(second)[2] != token


def test_page_needs_the_token_in_its_url(page):
    assert page.request("GET", "/", token=False)[0] == 403
    assert page.request("GET", "/?token=wrong", token=False)[0] == 403
    status, headers, body = page.request("GET", f"/?token={page.token}", token=False)
    assert status == 200 and b"Votype Settings" in body
    assert "frame-ancestors 'none'" in headers["Content-Security-Policy"]
    assert headers["Referrer-Policy"] == "no-referrer"


def test_api_needs_the_token_header_not_the_query(page, services):
    assert page.request("GET", "/api/settings", token=False)[0] == 403
    assert page.request("GET", f"/api/settings?token={page.token}", token=False)[0] == 403
    assert page.request("GET", "/api/settings")[0] == 200


def test_another_host_name_is_refused(page):
    """DNS rebinding: a page on evil.example resolving to 127.0.0.1 sends its own Host header."""
    assert page.request("GET", f"/?token={page.token}", token=False, host=f"evil.example:{page.port}")[0] == 403
    assert page.request("GET", "/api/settings", host=f"localhost:{page.port}")[0] == 403


def test_save_without_json_content_type_is_refused(page, services, root):
    """A cross-site HTML form can only send form encodings; it can never save."""
    status, _headers, _body = page.request("POST", "/api/save", {"rows": {}},
                                           content_type="application/x-www-form-urlencoded")

    assert status == 415
    assert settings_db.read_rows(root) == stored(services)


def test_settings_shows_exactly_the_stored_rows(page, services):
    status, _headers, body = page.request("GET", "/api/settings")

    reply = json.loads(body)
    assert status == 200 and reply["configured"]
    assert reply["rows"] == services
    assert list(services) == ["primary-asr", "secondary-asr", "secondary-asr-state", "polishing-endpoint", "polish",
                              "polishing-model", "api-key-file", "phoneme-service", "phoneme-service-state",
                              "single-asr"]
    assert [services[k] for k in ("secondary-asr-state", "polish", "polishing-model", "phoneme-service",
                                  "phoneme-service-state", "single-asr")] == ["on", "on", "gpt-a", "", "off",
                                                                              "primary-asr"]


def test_settings_before_setup_are_empty(page):
    """Every setting with its empty value: the ten service rows; the five timeouts are not shown until they are
    stored (their defaults apply; see the timeout tests below)."""
    reply = page.get_json("/api/settings")

    assert not reply["configured"]
    assert reply["rows"] == {key: value for key, value in settings_db.DEFAULT_ROWS.items()
                             if key not in settings_db.TIMEOUT_KEYS}
    assert sorted(reply["rows"]) == sorted(set(settings_db.KEYS) - set(settings_db.TIMEOUT_KEYS))
    assert len(reply["rows"]) == 10 and len(settings_db.TIMEOUT_KEYS) == 5


def test_save_runs_the_checks_and_stores_all_rows(page, services, root):
    rows = services | {"polishing-model": "gpt-b", "secondary-asr-state": "off"}

    reply = page.post_json("/api/save", {"rows": rows})

    assert reply == {"ok": True, "rows": rows, "message": "Saved. The next Recording is polished with gpt-b."}
    assert settings_db.read_rows(root) == stored(rows)


def test_failed_check_saves_nothing_and_names_the_service(page, services, root, closed_port_url):
    rows = services | {"phoneme-service": closed_port_url, "phoneme-service-state": "on", "polishing-model": "gpt-b"}

    reply = page.post_json("/api/save", {"rows": rows})

    assert not reply["ok"]
    assert len(reply["errors"]) == 1 and reply["errors"][0].startswith("Phoneme service failed its check")
    assert settings_db.read_rows(root) == stored(services)


def test_incomplete_settings_save_nothing(page, services, root):
    rows = services | {"primary-asr": ""}

    reply = page.post_json("/api/save", {"rows": rows})

    assert not reply["ok"] and "primary ASR service needs a URL" in reply["errors"][0]
    assert settings_db.read_rows(root) == stored(services)


def models_body(url, key_file):
    return {"polishing-endpoint": url, "api-key-file": str(key_file)}


def test_models_come_from_the_endpoint_and_key_file_in_the_form(page, services):
    reply = page.post_json("/api/models", models_body(services["polishing-endpoint"], services["api-key-file"]))

    assert reply == {"ok": True, "models": ["gpt-a", "gpt-b"]}


def test_models_send_the_key_from_the_file_and_ask_only_for_models(page, fake_service, api_key_file):
    endpoint = fake_service(openai_endpoint("x", ["gpt-a"]))

    page.post_json("/api/models", models_body(endpoint.base_url, api_key_file))

    assert [(r.method, r.path) for r in endpoint.requests] == [("GET", "/v1/models")]
    assert endpoint.requests[0].headers["Authorization"] == "Bearer test-secret-key"


def test_models_missing_api_key_file_gives_an_error(page, services, tmp_path):
    reply = page.post_json("/api/models", models_body(services["polishing-endpoint"], tmp_path / "no-such-key"))

    assert not reply["ok"] and "no-such-key" in reply["error"]


def test_models_http_error_gives_an_error(page, fake_service, api_key_file):
    endpoint = fake_service(lambda _r: (401, {"error": "unauthorized"}))

    reply = page.post_json("/api/models", models_body(endpoint.base_url, api_key_file))

    assert not reply["ok"] and "401" in reply["error"] and "Polishing endpoint" in reply["error"]


def test_models_error_never_contains_the_api_key(page, fake_service, api_key_file):
    endpoint = fake_service(lambda r: (403, {"error": f"bad key {r.headers['Authorization']}"}))

    reply = page.post_json("/api/models", models_body(endpoint.base_url, api_key_file))

    assert not reply["ok"] and "test-secret-key" not in json.dumps(reply)


def test_models_unreachable_endpoint_gives_an_error(page, closed_port_url, api_key_file):
    """An error is a normal reply the page shows, not a failed request."""
    status, _headers, body = page.request("POST", "/api/models", models_body(closed_port_url, api_key_file))

    assert status == 200
    reply = json.loads(body)
    assert not reply["ok"] and closed_port_url in reply["error"]


def test_endpoint_offering_no_models_cannot_save(page, services, root, fake_service):
    empty = fake_service(openai_endpoint("x", []))
    rows = services | {"polishing-endpoint": empty.base_url}

    reply = page.post_json("/api/save", {"rows": rows})

    assert not reply["ok"] and reply["errors"][0].startswith("Polishing endpoint failed its check")
    assert settings_db.read_rows(root) == stored(services)


def test_save_rejects_a_model_not_offered(page, services, root):
    reply = page.post_json("/api/save", {"rows": services | {"polishing-model": "not-offered"}})

    assert not reply["ok"] and "not-offered" in reply["errors"][0]
    assert settings_db.read_rows(root) == stored(services)


@pytest.mark.parametrize("model", [None, "", "  "], ids=["missing", "empty", "blank"])
def test_save_never_stores_an_empty_model_name(page, services, root, model):
    rows = dict(services)
    if model is None:
        del rows["polishing-model"]
    else:
        rows["polishing-model"] = model

    reply = page.post_json("/api/save", {"rows": rows})

    assert not reply["ok"] and "no Polishing model" in reply["errors"][0]
    assert settings_db.read_rows(root) == stored(services)


def test_save_refused_when_the_endpoint_is_unreachable(page, services, root, closed_port_url):
    rows = services | {"polishing-endpoint": closed_port_url, "polishing-model": "gpt-b"}

    reply = page.post_json("/api/save", {"rows": rows})

    assert not reply["ok"] and reply["errors"][0].startswith("Polishing endpoint failed its check")
    assert settings_db.read_rows(root) == stored(services)


def test_save_rejects_an_unknown_single_asr(page, services, root):
    reply = page.post_json("/api/save", {"rows": services | {"single-asr": "nope"}})

    assert not reply["ok"] and "single-asr" in json.dumps(reply)
    assert settings_db.read_rows(root) == stored(services)


def test_page_keeps_no_store_of_its_own(page, services, root):
    reply = page.post_json("/api/save", {"rows": services | {"polishing-model": "gpt-b"}})

    assert reply["ok"], reply
    assert sorted(p.name for p in root.iterdir()) == ["settings.db"]


def test_page_texts_name_the_asr_and_the_polish_mode(page, root, fake_service, api_key_file):
    """The texts the page shows for an ASR choice and after a save, through the page's own API."""
    primary, secondary = fake_service(asr_reply("")), fake_service(asr_reply(""))
    polishing = fake_service(openai_endpoint("x", ["gpt-x"]))
    off = settings_db.all_on_rows(primary.base_url, secondary.base_url, polishing.base_url, api_key_file, "gpt-x",
                                  polish="off", single_asr="secondary-asr")

    choices = page.post_json("/api/asr", {"secondary-asr": "http://h:1/v1", "secondary-asr-state": "on"})
    saved_off = page.post_json("/api/save", {"rows": off})
    saved_on = page.post_json("/api/save", {"rows": off | {"polish": "on"}})

    assert "http://h:1/v1 (secondary-asr) - unreachable" in [choice["text"] for choice in choices["choices"]]
    assert saved_off["ok"] and "only secondary-asr" in saved_off["message"], saved_off
    assert saved_on["ok"] and "gpt-x" in saved_on["message"], saved_on


def test_slow_model_list_does_not_block_the_daemon(fake_service, tmp_path, daemons, api_key_file):
    """The page runs on its own threads: while it waits for a slow endpoint, Super+R still answers."""
    slow = fake_service(openai_endpoint("x", ["gpt-a"]), delay_s=3)
    primary, secondary = fake_service(asr_reply("")), fake_service(asr_reply(""))
    root = tmp_path / "root"
    settings_db.write_rows(root, settings_db.all_on_rows(primary.base_url, secondary.base_url, slow.base_url,
                                                         api_key_file, "gpt-a"))
    daemons(root)
    page = SettingsPage(page_url(root))
    body = json.dumps(models_body(slow.base_url, api_key_file)).encode()
    waiting = threading.Thread(target=lambda: urllib.request.urlopen(urllib.request.Request(
        f"http://{page.host}/api/models", data=body, method="POST",
        headers={"Content-Type": "application/json", "X-Votype-Token": page.token}), timeout=30).read())
    waiting.start()
    slow.wait_for_requests(1)  # the models request is now waiting on the slow endpoint

    started = time.monotonic()
    assert daemon_protocol.send(root, "status")["status"] == "idle"
    assert time.monotonic() - started < 1.0
    assert waiting.is_alive()
    waiting.join(timeout=10)


# --- the timeouts (R9; the fields in a real browser: tests/features/settings_page.feature) ----------


TIMEOUT_DEFAULTS = {"asr-timeout-s": "30", "asr-timeout-s-per-audio-s": "0.3", "polish-timeout-s": "30",
                    "long-polish-base-s": "60", "long-polish-s-per-char": "0.03"}


def test_settings_show_the_stored_timeouts_and_the_defaults(page, services, root):
    settings_db.update_rows(root, {"polish-timeout-s": "12.5"})

    reply = page.get_json("/api/settings")

    assert reply["rows"]["polish-timeout-s"] == "12.5"
    assert not (set(TIMEOUT_DEFAULTS) - {"polish-timeout-s"}) & set(reply["rows"])  # not stored: no row
    assert reply["timeout_defaults"] == TIMEOUT_DEFAULTS


def test_save_stores_timeouts_and_an_empty_one_has_no_row(page, services, root):
    settings_db.update_rows(root, {"polish-timeout-s": "12.5"})
    rows = services | {"asr-timeout-s": "5", "long-polish-s-per-char": "0", "polish-timeout-s": ""}

    reply = page.post_json("/api/save", {"rows": rows})

    assert reply["ok"], reply
    assert reply["rows"] == services | {"asr-timeout-s": "5", "long-polish-s-per-char": "0"}
    assert settings_db.read_rows(root) == stored(services) | {"asr-timeout-s": "5", "long-polish-s-per-char": "0"}


def test_save_rejects_an_invalid_timeout(page, services, root):
    reply = page.post_json("/api/save", {"rows": services | {"long-polish-base-s": "0"}})

    assert reply == {"ok": False,
                     "errors": ["invalid long-polish-base-s '0' (expected a number of seconds greater than 0)"]}
    assert settings_db.read_rows(root) == stored(services)
