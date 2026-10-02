"""Headless tests for the settings dialog's logic (votype.model_picker).

The GTK dialog is a thin view over this module, and this module goes through
votype.settings, the same store the CLI uses.
"""

import threading

import pytest

from tests.thin.conftest import models_reply
from votype import cli, config, daemon, model_picker, settings
from votype.config import ConfigRoot

SECRET = "test-secret-key"
MODELS = ["gpt-5.6-terra", "gpt-5.6-luna", "gpt-5.5"]


@pytest.fixture
def root(config_root) -> ConfigRoot:
    return ConfigRoot(config_root)


@pytest.fixture
def endpoint(fake_service, root):
    """A fake Polishing endpoint offering MODELS, stored as the root's endpoint."""
    service = fake_service(models_reply(MODELS))
    settings.set_url(root, settings.POLISHING_ENDPOINT, service.base_url)
    return service


def votype(root, *args):
    return cli.main(["--root", str(root.path), *args])


def shown_settings(root, capsys) -> dict:
    capsys.readouterr()
    assert votype(root, "settings", "show") == 0
    lines = capsys.readouterr().out.splitlines()
    return {line.split(" = ")[0]: line.split(" = ")[1].removesuffix(" (default)") for line in lines}


# --- fetch ---------------------------------------------------------------------


def test_fetch_lists_endpoint_models_with_current_selected(root, endpoint, api_key_file):
    state = model_picker.fetch_state(root, api_key_file)

    assert state.models == tuple(MODELS)
    assert state.current_model == config.DEFAULT_POLISHING_MODEL
    assert state.selected_index == 0
    assert state.error is None
    assert state.can_save


def test_fetch_sends_key_from_file_and_asks_only_for_models(root, endpoint, api_key_file):
    model_picker.fetch_state(root, api_key_file)

    assert [(r.method, r.path) for r in endpoint.requests] == [("GET", "/v1/models")]
    assert endpoint.requests[0].headers["Authorization"] == f"Bearer {SECRET}"


def test_fetch_shows_the_three_service_urls(root, endpoint, api_key_file):
    settings.set_url(root, settings.PRIMARY_ASR, "http://10.0.0.1:8040/v1")

    state = model_picker.fetch_state(root, api_key_file)

    assert state.urls == (
        (settings.PRIMARY_ASR, "http://10.0.0.1:8040/v1"),
        (settings.SECONDARY_ASR, config.DEFAULT_SECONDARY_ASR_URL),
        (settings.POLISHING_ENDPOINT, endpoint.base_url),
    )


def test_unreachable_endpoint_gives_error_and_no_save(root, closed_port_url, api_key_file):
    settings.set_url(root, settings.POLISHING_ENDPOINT, closed_port_url)

    state = model_picker.fetch_state(root, api_key_file)

    assert state.models == ()
    assert state.selected_index is None
    assert not state.can_save
    assert "Polishing endpoint" in state.error and closed_port_url in state.error


def test_http_error_gives_error_state(root, fake_service, api_key_file):
    service = fake_service(lambda _r: (401, {"error": "bad key"}))
    settings.set_url(root, settings.POLISHING_ENDPOINT, service.base_url)

    state = model_picker.fetch_state(root, api_key_file)

    assert not state.can_save
    assert "HTTP 401" in state.error


def test_error_never_contains_the_api_key(root, fake_service, api_key_file):
    service = fake_service(lambda _r: (500, {"echo": SECRET}))
    settings.set_url(root, settings.POLISHING_ENDPOINT, service.base_url)

    state = model_picker.fetch_state(root, api_key_file)

    assert state.error and SECRET not in state.error


def test_missing_api_key_file_gives_error_state(root, endpoint, tmp_path):
    state = model_picker.fetch_state(root, tmp_path / "no-such-key")

    assert not state.can_save
    assert "no-such-key" in state.error
    assert endpoint.requests == []


def test_endpoint_offering_no_models_cannot_save(root, fake_service, api_key_file):
    service = fake_service(models_reply([]))
    settings.set_url(root, settings.POLISHING_ENDPOINT, service.base_url)

    state = model_picker.fetch_state(root, api_key_file)

    assert not state.can_save
    assert "no models" in state.error


def test_current_model_not_offered_selects_nothing(root, fake_service, api_key_file):
    service = fake_service(models_reply(["other-model"]))
    settings.set_url(root, settings.POLISHING_ENDPOINT, service.base_url)

    state = model_picker.fetch_state(root, api_key_file)

    assert state.selected_index is None
    assert state.can_save  # the user may pick an offered model


def test_loading_state_cannot_save(root):
    state = model_picker.loading_state(root)

    assert state.loading
    assert state.current_model == config.DEFAULT_POLISHING_MODEL
    assert not state.can_save


def test_fetch_in_background_delivers_on_another_thread(root, endpoint, api_key_file):
    delivered = []
    done = threading.Event()

    def deliver(state):
        delivered.append((state, threading.current_thread()))
        done.set()

    thread = model_picker.fetch_in_background(root, api_key_file, deliver)

    assert done.wait(10)
    thread.join(5)
    state, delivered_on = delivered[0]
    assert state.models == tuple(MODELS)
    assert delivered_on is not threading.main_thread()


def test_fetch_in_background_delivers_error_state(root, closed_port_url, api_key_file):
    settings.set_url(root, settings.POLISHING_ENDPOINT, closed_port_url)
    delivered = []

    model_picker.fetch_in_background(root, api_key_file, delivered.append).join(10)

    assert len(delivered) == 1 and not delivered[0].can_save


# --- save ----------------------------------------------------------------------


def test_save_stores_the_chosen_model(root, endpoint, api_key_file):
    state = model_picker.fetch_state(root, api_key_file)

    updated = model_picker.save(root, state, "gpt-5.6-luna")

    assert updated.polishing_model == "gpt-5.6-luna"
    assert settings.load(root).polishing_model == "gpt-5.6-luna"


def test_save_rejects_model_not_offered(root, endpoint, api_key_file):
    state = model_picker.fetch_state(root, api_key_file)

    with pytest.raises(settings.UnknownModelError):
        model_picker.save(root, state, "not-offered")
    assert settings.load(root).polishing_model == config.DEFAULT_POLISHING_MODEL


@pytest.mark.parametrize("chosen", [None, "", "  "])
def test_save_never_stores_an_empty_name(root, endpoint, api_key_file, chosen):
    state = model_picker.fetch_state(root, api_key_file)

    with pytest.raises(settings.InvalidSettingError):
        model_picker.save(root, state, chosen)
    assert not root.settings_db.exists() or settings.load(root).polishing_model == config.DEFAULT_POLISHING_MODEL


def test_save_refused_in_error_state(root, closed_port_url, api_key_file):
    settings.set_url(root, settings.POLISHING_ENDPOINT, closed_port_url)
    state = model_picker.fetch_state(root, api_key_file)

    with pytest.raises(settings.InvalidSettingError):
        model_picker.save(root, state, config.DEFAULT_POLISHING_MODEL)
    assert settings.load(root).polishing_model == config.DEFAULT_POLISHING_MODEL


def test_save_refused_while_loading(root):
    with pytest.raises(settings.InvalidSettingError):
        model_picker.save(root, model_picker.loading_state(root), config.DEFAULT_POLISHING_MODEL)


# --- one store shared with the CLI ---------------------------------------------


def test_cli_change_is_shown_by_the_dialog(root, endpoint, api_key_file):
    assert votype(root, "settings", "set", "polishing-model", "gpt-5.5", "--api-key-file", str(api_key_file)) == 0

    state = model_picker.fetch_state(root, api_key_file)

    assert state.current_model == "gpt-5.5"
    assert state.selected_index == MODELS.index("gpt-5.5")


def test_dialog_save_is_shown_by_the_cli(root, endpoint, api_key_file, capsys):
    state = model_picker.fetch_state(root, api_key_file)
    model_picker.save(root, state, "gpt-5.6-luna")

    assert shown_settings(root, capsys)["polishing-model"] == "gpt-5.6-luna"


def test_dialog_save_reaches_the_daemon_status_model(root, endpoint, api_key_file):
    model_picker.save(root, model_picker.fetch_state(root, api_key_file), "gpt-5.5")

    assert daemon.stored_polishing_model(root)() == "gpt-5.5"


def test_dialog_keeps_no_store_of_its_own(root, endpoint, api_key_file):
    model_picker.save(root, model_picker.fetch_state(root, api_key_file), "gpt-5.5")

    assert sorted(p.name for p in root.path.iterdir()) == ["settings.db"]
