"""The settings page server at the HTTP level: who may talk to it, and what save/models do.

The page in a real browser is covered by the Chinese scenarios in tests/features/.
"""

import http.client
import json
import subprocess
import sys
import threading
import time
import urllib.request
from dataclasses import replace
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from tests.thin.conftest import all_on, asr_reply, openai_endpoint, store
from votype import daemon, settings, settings_page
from votype.config import ConfigRoot
from votype.settings_page import SettingsPage

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def root(config_root) -> ConfigRoot:
    return ConfigRoot(config_root)


@pytest.fixture
def page(root):
    server = SettingsPage(root).start()
    yield server
    server.stop()


@pytest.fixture
def services(fake_service, root, api_key_file):
    primary = fake_service(asr_reply(""))
    secondary = fake_service(asr_reply(""))
    polishing = fake_service(openai_endpoint("x", ["gpt-a", "gpt-b"]))
    return store(root, all_on(primary.base_url, secondary.base_url, polishing.base_url, api_key_file, "gpt-a"))


def request(page, method, path, body=None, *, token=True, host=None, content_type="application/json"):
    connection = http.client.HTTPConnection("127.0.0.1", page.port, timeout=30)
    headers = {"Host": host or page.host}
    if token:
        headers["X-Votype-Token"] = page.token
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = content_type
    connection.request(method, path, body=data, headers=headers)
    response = connection.getresponse()
    payload = response.read()
    connection.close()
    return response.status, response, payload


def test_page_url_is_local_with_a_long_random_token(page):
    assert page.url.startswith(f"http://127.0.0.1:{page.port}/?token=")
    assert len(page.token) >= 40
    assert SettingsPage(page.root).token != page.token


def test_page_needs_the_token_in_its_url(page):
    assert request(page, "GET", "/", token=False)[0] == 403
    assert request(page, "GET", "/?token=wrong", token=False)[0] == 403
    status, response, body = request(page, "GET", f"/?token={page.token}", token=False)
    assert status == 200 and b"Votype Settings" in body
    assert "frame-ancestors 'none'" in response.getheader("Content-Security-Policy")
    assert response.getheader("Referrer-Policy") == "no-referrer"


def test_api_needs_the_token_header_not_the_query(page, services):
    assert request(page, "GET", "/api/settings", token=False)[0] == 403
    assert request(page, "GET", f"/api/settings?token={page.token}", token=False)[0] == 403
    assert request(page, "GET", "/api/settings")[0] == 200


def test_another_host_name_is_refused(page):
    """DNS rebinding: a page on evil.example resolving to 127.0.0.1 sends its own Host header."""
    assert request(page, "GET", f"/?token={page.token}", token=False, host=f"evil.example:{page.port}")[0] == 403
    assert request(page, "GET", "/api/settings", host=f"localhost:{page.port}")[0] == 403


def test_save_without_json_content_type_is_refused(page, services, root):
    """A cross-site HTML form can only send form encodings; it can never save."""
    status, _response, _body = request(page, "POST", "/api/save", {"rows": {}},
                                       content_type="application/x-www-form-urlencoded")

    assert status == 415
    assert settings.load(root) == services


def test_settings_shows_exactly_the_stored_rows(page, services):
    status, _response, body = request(page, "GET", "/api/settings")

    reply = json.loads(body)
    assert status == 200 and reply["configured"]
    assert reply["rows"] == services.as_rows()


def test_settings_before_setup_are_empty(page):
    reply = json.loads(request(page, "GET", "/api/settings")[2])

    assert not reply["configured"]
    assert set(reply["rows"].values()) <= {"", "off", "primary-asr"}


def test_save_runs_the_checks_and_stores_all_rows(page, services, root):
    rows = replace(services, polishing_model="gpt-b", secondary_asr_on=False).as_rows()

    reply = json.loads(request(page, "POST", "/api/save", {"rows": rows})[2])

    assert reply == {"ok": True, "rows": rows, "message": "Saved. The next Recording is polished with gpt-b."}
    assert settings.load(root) == replace(services, polishing_model="gpt-b", secondary_asr_on=False)


def test_failed_check_saves_nothing_and_names_the_service(page, services, root, closed_port_url):
    rows = replace(services, phoneme_service=closed_port_url, phoneme_service_on=True,
                   polishing_model="gpt-b").as_rows()

    reply = json.loads(request(page, "POST", "/api/save", {"rows": rows})[2])

    assert not reply["ok"]
    assert len(reply["errors"]) == 1 and reply["errors"][0].startswith("Phoneme service failed its check")
    assert settings.load(root) == services


def test_incomplete_settings_save_nothing(page, services, root):
    rows = services.as_rows() | {"primary-asr": ""}

    reply = json.loads(request(page, "POST", "/api/save", {"rows": rows})[2])

    assert not reply["ok"] and "primary ASR service needs a URL" in reply["errors"][0]
    assert settings.load(root) == services


def models_body(url, key_file):
    return {"polishing-endpoint": url, "api-key-file": str(key_file)}


def post_json(page, path, body) -> dict:
    return json.loads(request(page, "POST", path, body)[2])


def test_models_come_from_the_endpoint_and_key_file_in_the_form(page, services):
    reply = post_json(page, "/api/models", models_body(services.polishing_endpoint, services.api_key_file))

    assert reply == {"ok": True, "models": ["gpt-a", "gpt-b"]}


def test_models_send_the_key_from_the_file_and_ask_only_for_models(page, fake_service, api_key_file):
    endpoint = fake_service(openai_endpoint("x", ["gpt-a"]))

    post_json(page, "/api/models", models_body(endpoint.base_url, api_key_file))

    assert [(r.method, r.path) for r in endpoint.requests] == [("GET", "/v1/models")]
    assert endpoint.requests[0].headers["Authorization"] == "Bearer test-secret-key"


def test_models_missing_api_key_file_gives_an_error(page, services, tmp_path):
    reply = post_json(page, "/api/models", models_body(services.polishing_endpoint, tmp_path / "no-such-key"))

    assert not reply["ok"] and "no-such-key" in reply["error"]


def test_models_http_error_gives_an_error(page, fake_service, api_key_file):
    endpoint = fake_service(lambda _r: (401, {"error": "unauthorized"}))

    reply = post_json(page, "/api/models", models_body(endpoint.base_url, api_key_file))

    assert not reply["ok"] and "401" in reply["error"] and "Polishing endpoint" in reply["error"]


def test_models_error_never_contains_the_api_key(page, fake_service, api_key_file):
    endpoint = fake_service(lambda r: (403, {"error": f"bad key {r.headers['Authorization']}"}))

    reply = post_json(page, "/api/models", models_body(endpoint.base_url, api_key_file))

    assert not reply["ok"] and "test-secret-key" not in json.dumps(reply)


def test_models_unreachable_endpoint_gives_an_error(page, closed_port_url, api_key_file):
    """An error is a normal reply the page shows, not a failed request."""
    status, _response, body = request(page, "POST", "/api/models", models_body(closed_port_url, api_key_file))

    assert status == 200
    reply = json.loads(body)
    assert not reply["ok"] and closed_port_url in reply["error"]


def test_endpoint_offering_no_models_cannot_save(page, services, root, fake_service):
    empty = fake_service(openai_endpoint("x", []))
    rows = replace(services, polishing_endpoint=empty.base_url).as_rows()

    reply = post_json(page, "/api/save", {"rows": rows})

    assert not reply["ok"] and reply["errors"][0].startswith("Polishing endpoint failed its check")
    assert settings.load(root) == services


def test_save_rejects_a_model_not_offered(page, services, root):
    reply = post_json(page, "/api/save", {"rows": services.as_rows() | {"polishing-model": "not-offered"}})

    assert not reply["ok"] and "not-offered" in reply["errors"][0]
    assert settings.load(root) == services


@pytest.mark.parametrize("model", [None, "", "  "], ids=["missing", "empty", "blank"])
def test_save_never_stores_an_empty_model_name(page, services, root, model):
    rows = services.as_rows()
    if model is None:
        del rows["polishing-model"]
    else:
        rows["polishing-model"] = model

    reply = post_json(page, "/api/save", {"rows": rows})

    assert not reply["ok"] and "no Polishing model" in reply["errors"][0]
    assert settings.load(root) == services


def test_save_refused_when_the_endpoint_is_unreachable(page, services, root, closed_port_url):
    rows = replace(services, polishing_endpoint=closed_port_url, polishing_model="gpt-b").as_rows()

    reply = post_json(page, "/api/save", {"rows": rows})

    assert not reply["ok"] and reply["errors"][0].startswith("Polishing endpoint failed its check")
    assert settings.load(root) == services


def test_save_rejects_an_unknown_single_asr(page, services, root):
    reply = post_json(page, "/api/save", {"rows": services.as_rows() | {"single-asr": "nope"}})

    assert not reply["ok"] and "single-asr" in json.dumps(reply)
    assert settings.load(root) == services


def test_page_keeps_no_store_of_its_own(page, services, root):
    post_json(page, "/api/save", {"rows": replace(services, polishing_model="gpt-b").as_rows()})

    assert sorted(p.name for p in root.path.iterdir()) == ["settings.db"]


def test_page_texts_name_the_asr_and_the_polish_mode():
    choice = settings.AsrChoice(settings.SECONDARY_ASR, "http://h:1/v1", "http://h:1/v1", error="refused")
    off = settings.Settings("a", polish_enabled=False, polishing_model="gpt-x", single_asr=settings.SECONDARY_ASR)

    assert settings_page.asr_choice_text(choice) == "http://h:1/v1 (secondary-asr) - unreachable"
    assert "only secondary-asr" in settings_page.saved_message(off)
    assert "gpt-x" in settings_page.saved_message(replace(off, polish_enabled=True))


def test_slow_model_list_does_not_block_the_daemon(fake_service, tmp_path):
    """The page runs on its own threads: while it waits for a slow endpoint, Super+R still answers."""
    slow = fake_service(openai_endpoint("x", ["gpt-a"]), delay_s=3)
    primary, secondary = fake_service(asr_reply("")), fake_service(asr_reply(""))
    root, out_dir = tmp_path / "root", tmp_path / "out"
    out_dir.mkdir()
    harness = subprocess.Popen(
        [sys.executable, "-m", "tests.thin.daemon_harness", "--root", str(root), "--out-dir", str(out_dir),
         "--primary-asr", primary.base_url, "--secondary-asr", secondary.base_url,
         "--polishing-endpoint", slow.base_url],
        cwd=REPO_ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert harness.stdout.readline().strip() == "ready"
        url = urlsplit((out_dir / "settings_page_url").read_text())
        token = parse_qs(url.query)["token"][0]
        body = json.dumps(models_body(slow.base_url, out_dir / "client_api_key")).encode()
        waiting = threading.Thread(target=lambda: urllib.request.urlopen(urllib.request.Request(
            f"http://{url.netloc}/api/models", data=body, method="POST",
            headers={"Content-Type": "application/json", "X-Votype-Token": token}), timeout=30).read())
        waiting.start()
        time.sleep(0.5)  # the models request is now waiting on the slow endpoint

        started = time.monotonic()
        assert daemon.send_command(root, "status")["status"] == "idle"
        assert time.monotonic() - started < 1.0
        assert waiting.is_alive()
        waiting.join(timeout=10)
    finally:
        harness.terminate()
        harness.wait(timeout=10)


# --- the timeouts (R9; the fields in a real browser: tests/features/settings_page.feature) ----------


TIMEOUT_DEFAULTS = {"asr-timeout-s": "30", "asr-timeout-s-per-audio-s": "0.3", "polish-timeout-s": "30",
                    "long-polish-base-s": "60", "long-polish-s-per-char": "0.03"}


def test_settings_show_the_stored_timeouts_and_the_defaults(page, services, root):
    store(root, replace(services, polish_timeout_s=12.5))

    reply = json.loads(request(page, "GET", "/api/settings")[2])

    assert reply["rows"]["polish-timeout-s"] == "12.5"
    assert not (set(TIMEOUT_DEFAULTS) - {"polish-timeout-s"}) & set(reply["rows"])  # not stored: no row
    assert reply["timeout_defaults"] == TIMEOUT_DEFAULTS


def test_save_stores_timeouts_and_an_empty_one_has_no_row(page, services, root):
    store(root, replace(services, polish_timeout_s=12.5))
    rows = services.as_rows() | {"asr-timeout-s": "5", "long-polish-s-per-char": "0", "polish-timeout-s": ""}

    reply = post_json(page, "/api/save", {"rows": rows})

    assert reply["ok"], reply
    assert reply["rows"] == services.as_rows() | {"asr-timeout-s": "5", "long-polish-s-per-char": "0"}
    assert settings.load(root) == replace(services, asr_timeout_s=5.0, long_polish_s_per_char=0.0)


def test_save_rejects_an_invalid_timeout(page, services, root):
    reply = post_json(page, "/api/save", {"rows": services.as_rows() | {"long-polish-base-s": "0"}})

    assert reply == {"ok": False,
                     "errors": ["invalid long-polish-base-s '0' (expected a number of seconds greater than 0)"]}
    assert settings.load(root) == services
