"""Polish off: each Recording goes to one chosen ASR service and its text is typed without Polish.

Covers the settings (CLI and dialog logic share one store), the runtime ASR list built from
GET /v1/models, the pipeline (only the chosen service is called, never the Polishing endpoint),
Traditional -> Simplified conversion, failure semantics and the Training data row.
"""

import csv
import sqlite3

import pytest

from tests.thin.conftest import LONG_PRIMARY, asr_reply, models_reply, openai_endpoint
from votype import chinese, cli, daemon, model_picker, settings, training_data
from votype.config import ConfigRoot

FAKE_T2S = str.maketrans("這個軟體們說", "这个软体们说")
POLISH_OFF_COLUMNS = ["polish", "asr_service", "asr_model"]


@pytest.fixture(autouse=True)
def fake_converter(monkeypatch):
    """The sandbox has no libopencc: replace the converter with a tiny table (real one is tested below)."""
    calls = []

    def convert(text):
        calls.append(text)
        return text.translate(FAKE_T2S)

    monkeypatch.setattr(chinese, "to_simplified", convert)
    return calls


@pytest.fixture
def root(config_root) -> ConfigRoot:
    return ConfigRoot(config_root)


def asr_service(reply_text, model_ids=None):
    """A fake ASR service: POST transcriptions, and GET /models (404 when model_ids is None)."""
    transcription = asr_reply(reply_text)

    def respond(request):
        if request.method == "GET":
            if model_ids is None:
                return 404, {"error": "not found"}
            return models_reply(model_ids)(request)
        return transcription(request)

    return respond


@pytest.fixture
def services(fake_service, root):
    """Primary (reports sensevoice-small), secondary (404 on /models) and Polishing endpoint, all stored."""
    primary = fake_service(asr_service(LONG_PRIMARY, ["sensevoice-small"]))
    secondary = fake_service(asr_service("這個軟體"))
    polishing = fake_service(openai_endpoint("润色。", ["gpt-x"]))
    settings.set_url(root, settings.PRIMARY_ASR, primary.base_url)
    settings.set_url(root, settings.SECONDARY_ASR, secondary.base_url)
    settings.set_url(root, settings.POLISHING_ENDPOINT, polishing.base_url)
    return primary, secondary, polishing


def votype(root, *args):
    return cli.main(["--root", str(root.path), *args])


def transcribe(root, recording, api_key_file):
    return votype(root, "transcribe", str(recording), "--api-key-file", str(api_key_file))


def posts(service):
    return [r for r in service.requests if r.method == "POST"]


def read_records(root) -> list[dict]:
    with open(root.training_csv, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


# --- settings -----------------------------------------------------------------------------


def test_polish_is_on_and_primary_is_the_single_asr_by_default(root):
    current = settings.load(root)

    assert current.polish_enabled
    assert current.single_asr == settings.PRIMARY_ASR


def test_cli_sets_polish_off_and_the_single_asr(root, capsys):
    assert votype(root, "settings", "set", "polish", "off") == 0
    assert votype(root, "settings", "set", "single-asr", "secondary-asr") == 0

    current = settings.load(root)
    assert not current.polish_enabled
    assert current.single_asr == settings.SECONDARY_ASR
    capsys.readouterr()
    votype(root, "settings", "show")
    shown = capsys.readouterr().out.splitlines()
    assert "polish = off" in shown and "single-asr = secondary-asr" in shown


@pytest.mark.parametrize("key,value", [("polish", "maybe"), ("single-asr", "polishing-endpoint"),
                                       ("single-asr", "http://127.0.0.1:1/v1")])
def test_invalid_values_are_rejected_and_nothing_stored(root, capsys, key, value):
    assert votype(root, "settings", "set", key, value) == 1

    assert "votype:" in capsys.readouterr().err
    assert not root.settings_db.exists()


def test_polish_off_keeps_the_stored_polishing_model(root):
    settings.set_polishing_model(root, "gpt-y", ["gpt-y"])

    settings.set_polish(root, False)
    settings.set_polish(root, True)

    assert settings.load(root).polishing_model == "gpt-y"


def test_unknown_stored_values_fall_back_to_defaults(root):
    """Downgrade/upgrade safety: a value this version does not know never breaks loading."""
    settings.set_polish(root, False)
    with sqlite3.connect(root.settings_db) as db:
        db.execute("UPDATE settings SET value = 'later' WHERE key = 'polish'")
        db.execute("INSERT INTO settings VALUES ('single-asr', 'tertiary-asr', 'now')")

    current = settings.load(root)
    assert current.polish_enabled and current.single_asr == settings.PRIMARY_ASR


# --- the ASR list, built at runtime from GET /v1/models ------------------------------------


def test_asr_choices_come_from_the_services_models(root, services):
    primary, secondary, _polishing = services

    choices = settings.list_asr_choices(settings.load(root))

    assert [(c.key, c.url, c.label) for c in choices] == [
        (settings.PRIMARY_ASR, primary.base_url, "sensevoice-small"),
        (settings.SECONDARY_ASR, secondary.base_url, secondary.base_url),  # 404: shown by address
    ]
    assert all(c.error is None for c in choices)
    assert [(r.method, r.path) for r in primary.requests] == [("GET", "/v1/models")]


def test_unreachable_asr_service_is_listed_by_address_with_the_error(root, services, closed_port_url):
    settings.set_url(root, settings.SECONDARY_ASR, closed_port_url)

    secondary = settings.list_asr_choices(settings.load(root))[1]

    assert secondary.label == closed_port_url
    assert closed_port_url in secondary.error


def test_cli_lists_asr_choices_with_the_selected_one_marked(root, services, capsys):
    primary, secondary, _polishing = services
    votype(root, "settings", "set", "single-asr", "secondary-asr")
    capsys.readouterr()

    assert votype(root, "settings", "asr") == 0

    assert capsys.readouterr().out.splitlines() == [
        f"  primary-asr    sensevoice-small  ({primary.base_url})",
        f"* secondary-asr  {secondary.base_url}",
    ]


# --- the pipeline with Polish off ------------------------------------------------------------


def test_polish_off_sends_only_to_the_chosen_asr_and_never_polishes(root, services, recording,
                                                                     api_key_file, capsys):
    primary, secondary, polishing = services
    settings.set_polish(root, False)

    assert transcribe(root, recording, api_key_file) == 0

    assert capsys.readouterr().out.strip() == LONG_PRIMARY
    assert len(posts(primary)) == 1
    assert secondary.requests == [] and polishing.requests == []


def test_polish_off_with_secondary_converts_to_simplified(root, services, recording, api_key_file,
                                                          capsys, fake_converter):
    primary, secondary, polishing = services
    settings.set_polish(root, False)
    settings.set_single_asr(root, settings.SECONDARY_ASR)

    assert transcribe(root, recording, api_key_file) == 0

    assert capsys.readouterr().out.strip() == "这个软体"
    assert fake_converter == ["這個軟體"]
    assert primary.requests == [] and polishing.requests == []
    fields = posts(secondary)[0].multipart_fields()
    assert fields["model"] == b"small" and fields["file"][:4] == b"RIFF"


def test_polish_off_needs_no_api_key(root, services, recording, tmp_path, capsys):
    settings.set_polish(root, False)

    assert transcribe(root, recording, tmp_path / "no-such-key") == 0

    assert capsys.readouterr().out.strip() == LONG_PRIMARY


def test_chosen_asr_failure_reports_and_types_nothing(root, services, recording, api_key_file,
                                                      closed_port_url, notifications, capsys):
    _primary, secondary, polishing = services
    settings.set_polish(root, False)
    settings.set_url(root, settings.PRIMARY_ASR, closed_port_url)

    assert transcribe(root, recording, api_key_file) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "primary ASR service failed" in captured.err and "Nothing was typed." in captured.err
    assert len(notifications) == 1
    assert secondary.requests == [] and polishing.requests == []
    assert read_records(root)[0]["failed_step"] == "single_asr"


def test_unavailable_converter_reports_and_types_the_asr_text(root, services, recording, api_key_file,
                                                              monkeypatch, notifications, capsys):
    def broken(_text):
        raise chinese.ConversionUnavailable("libopencc missing")

    monkeypatch.setattr(chinese, "to_simplified", broken)
    settings.set_polish(root, False)
    settings.set_single_asr(root, settings.SECONDARY_ASR)

    assert transcribe(root, recording, api_key_file) == 0

    captured = capsys.readouterr()
    assert captured.out.strip() == "這個軟體"
    assert "libopencc missing" in captured.err
    assert len(notifications) == 1


def test_polish_off_csv_row_records_the_service_model_and_polish_off(root, services, recording,
                                                                       api_key_file):
    _primary, secondary, _polishing = services
    settings.set_polish(root, False)
    settings.set_single_asr(root, settings.SECONDARY_ASR)

    transcribe(root, recording, api_key_file)

    record = read_records(root)[0]
    assert list(record)[7:10] == POLISH_OFF_COLUMNS  # then the step times (tests/thin/test_step_times.py)
    assert record["primary_asr"] == "" and record["secondary_asr"] == "這個軟體"
    assert record["polished"] == "这个软体" and record["post_processor"] == ""
    assert (record["polish"], record["asr_service"], record["asr_model"]) == ("off", secondary.base_url, "small")
    assert record["failed_step"] == ""


def test_polish_on_behaves_as_before(root, services, recording, api_key_file, capsys, fake_converter):
    primary, secondary, polishing = services
    settings.set_polish(root, False)
    settings.set_polish(root, True)

    assert transcribe(root, recording, api_key_file) == 0

    assert capsys.readouterr().out.strip() == "润色。"
    assert len(posts(primary)) == 1 and len(posts(secondary)) == 1
    assert [r.path for r in polishing.requests] == ["/v1/chat/completions"]
    assert fake_converter == []
    record = read_records(root)[0]
    assert (record["polish"], record["asr_service"], record["asr_model"]) == ("on", "", "")


def test_daemon_transcriber_reads_polish_off_per_recording(root, services, recording, api_key_file):
    primary, _secondary, polishing = services
    polishing_started, typed = [], []
    transcriber = daemon.pipeline_transcriber(root, api_key_file, notifier=_SilentNotifier())

    settings.set_polish(root, False)
    transcriber(recording, lambda: polishing_started.append(1), typed.append)
    settings.set_polish(root, True)
    transcriber(recording, lambda: polishing_started.append(1), typed.append)

    assert typed == [LONG_PRIMARY, "润色。"]
    assert polishing_started == [1]
    assert [r.path for r in polishing.requests] == ["/v1/chat/completions"]


class _SilentNotifier:
    def notify(self, message, urgent=False):
        pass


# --- Training data header upgrade ------------------------------------------------------------


@pytest.mark.parametrize("old_header", [training_data.CSV_HEADER[:6], training_data.CSV_HEADER[:7]])
def test_older_csv_headers_get_the_new_columns_appended(root, services, recording, api_key_file, old_header):
    old_row = ["2026-01-01 00:00:00", "/old.wav", "旧", "old", "旧。", "gemini-merge", ""][:len(old_header)]
    root.path.mkdir(parents=True, exist_ok=True)
    with open(root.training_csv, "w", newline="", encoding="utf-8") as f:
        csv.writer(f).writerows([old_header, old_row])
    settings.set_polish(root, False)

    transcribe(root, recording, api_key_file)

    with open(root.training_csv, newline="", encoding="utf-8") as f:
        rows = list(csv.reader(f))
    assert rows[0] == training_data.CSV_HEADER
    assert rows[0][7:10] == POLISH_OFF_COLUMNS
    assert rows[1] == old_row
    assert rows[2][7] == "off"


# --- the dialog logic shares the store with the CLI ----------------------------------------------


def test_dialog_state_shows_polish_flag_and_asr_choices(root, services, api_key_file):
    votype(root, "settings", "set", "polish", "off")
    votype(root, "settings", "set", "single-asr", "secondary-asr")

    state = model_picker.fetch_state(root, api_key_file)

    assert not state.polish_enabled
    assert state.single_asr == settings.SECONDARY_ASR
    assert [c.label for c in state.asr_choices] == ["sensevoice-small", services[1].base_url]
    assert state.selected_asr_index == 1
    assert not state.polishing_model_sensitive
    assert state.models == ("gpt-x",)  # the stored model list is kept, only greyed out


def test_dialog_save_polish_off_is_shown_by_the_cli(root, services, api_key_file, capsys):
    settings.set_polishing_model(root, "gpt-x", ["gpt-x"])
    state = model_picker.fetch_state(root, api_key_file)

    model_picker.save(root, state, None, polish_enabled=False, single_asr=settings.SECONDARY_ASR)

    capsys.readouterr()
    votype(root, "settings", "show")
    shown = capsys.readouterr().out.splitlines()
    assert "polish = off" in shown and "single-asr = secondary-asr" in shown
    assert "polishing-model = gpt-x" in shown


def test_dialog_can_turn_polish_off_while_the_endpoint_is_down(root, services, api_key_file, closed_port_url):
    settings.set_url(root, settings.POLISHING_ENDPOINT, closed_port_url)
    state = model_picker.fetch_state(root, api_key_file)
    assert not state.can_save and state.can_save_polish_off

    model_picker.save(root, state, None, polish_enabled=False, single_asr=settings.PRIMARY_ASR)

    assert not settings.load(root).polish_enabled


def test_dialog_turning_polish_on_still_checks_the_model(root, services, api_key_file):
    settings.set_polish(root, False)
    state = model_picker.fetch_state(root, api_key_file)

    with pytest.raises(settings.UnknownModelError):
        model_picker.save(root, state, "not-offered", polish_enabled=True, single_asr=settings.PRIMARY_ASR)
    assert not settings.load(root).polish_enabled  # nothing stored

    model_picker.save(root, state, "gpt-x", polish_enabled=True, single_asr=settings.PRIMARY_ASR)
    assert settings.load(root).polish_enabled and settings.load(root).polishing_model == "gpt-x"


def test_dialog_rejects_an_unknown_single_asr(root, services, api_key_file):
    state = model_picker.fetch_state(root, api_key_file)

    with pytest.raises(settings.InvalidSettingError):
        model_picker.save(root, state, None, polish_enabled=False, single_asr="nope")
    assert settings.load(root).polish_enabled


# --- the real converter (libopencc via ctypes; skipped where the library is missing) -------------


def test_real_converter_turns_traditional_into_simplified(monkeypatch):
    monkeypatch.undo()
    if not chinese.available():
        pytest.skip("libopencc is not installed here (the sandbox); verified on the host")
    assert chinese.to_simplified("這個軟體們說") == "这个软体们说"


def test_real_converter_keeps_english_letter_case(monkeypatch):
    """Old test_firered_punc.py TestCasePreservation (2026-03): English terms keep their case (Git,
    GitHub, API, gpt-5.6) through every step that rewrites text; with Polish off that is the converter.
    Never skipped: the sandbox image installs libopencc, as the .deb depends on it."""
    monkeypatch.undo()
    assert (chinese.to_simplified("我們用 GitHub Actions 跑 API 測試，模型是 gpt-5.6-terra，iPhone 和 macOS 也行。")
            == "我们用 GitHub Actions 跑 API 测试，模型是 gpt-5.6-terra，iPhone 和 macOS 也行。")


def test_real_converter_without_the_library_raises_conversion_unavailable(monkeypatch):
    monkeypatch.undo()
    monkeypatch.setattr(chinese, "LIBRARY_NAMES", ("libdoes-not-exist.so.9",))
    monkeypatch.setattr(chinese, "_converter", None)

    with pytest.raises(chinese.ConversionUnavailable):
        chinese.to_simplified("這")


def test_dialog_texts_name_the_asr_and_the_polish_mode(root):
    choice = settings.AsrChoice(settings.SECONDARY_ASR, "http://h:1/v1", "http://h:1/v1", error="refused")
    off = settings.Settings("a", "b", "c", "gpt-x", polish="off", single_asr=settings.SECONDARY_ASR)

    assert model_picker.asr_choice_text(choice) == "http://h:1/v1 (secondary-asr) - unreachable"
    assert "only secondary-asr" in model_picker.saved_message(off)
    assert "gpt-x" in model_picker.saved_message(settings.Settings("a", "b", "c", "gpt-x"))


def test_polish_off_joins_segment_lines_so_no_enter_is_typed(root, fake_service, recording, api_key_file, capsys):
    """whisper.cpp returns one line per segment; typed as is, each newline would press Enter."""
    secondary = fake_service(asr_service("這個軟體\n我們說\n"))
    settings.set_url(root, settings.SECONDARY_ASR, secondary.base_url)
    settings.set_polish(root, False)
    settings.set_single_asr(root, settings.SECONDARY_ASR)

    assert transcribe(root, recording, api_key_file) == 0

    assert capsys.readouterr().out == "这个软体 我们说\n"
    assert read_records(root)[0]["secondary_asr"] == "這個軟體\n我們說"
