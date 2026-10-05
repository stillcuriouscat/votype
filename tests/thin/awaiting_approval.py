"""Old tests the Settings change of 2026-10-05 would retire, kept unchanged until the user approves each one.

The user decided (2026-10-05): Settings live only in settings.db (no default service addresses
in the code), every change is checked before it is saved, and a settings web page replaces the
GTK settings dialog. The old tests below check exactly what that removes, so they cannot pass
any more. Deleting or replacing a test needs the user's approval, so each one stays in its file
as it was and is skipped with the reason below; `new` is the test that now checks the same
concern. When the user approves a line, delete the old test and its entry here.

tests/thin/test_awaiting_approval.py checks that every `new` test exists.
"""

from dataclasses import dataclass

NO_DEFAULTS = "no default service settings any more (decision 1: everything lives in settings.db)"
CHECKED = "every change is checked against the real service before it is saved (decision 3)"
NO_SETTERS = "the one-setting setters are gone: Settings are saved all at once, after the checks"
NO_DIALOG = "the GTK settings dialog and its logic (votype/model_picker.py) are replaced by the web page (decision 4)"
SETUP = "tests/features/test_setup.py::"
PAGE = "tests/features/test_settings_page.py::"


@dataclass(frozen=True)
class Retiring:
    old: str  # node id (without parameters) of the old test
    protects: str
    why: str
    new: str  # node id of the test that checks the same concern now


RETIRING = (
    # --- tests/thin/test_settings_store.py ---------------------------------------------------------
    Retiring("tests/thin/test_settings_store.py::test_defaults_match_ticket_01",
             "with nothing stored, the services are 8040 / 8050 / 8317 with gpt-5.6-terra",
             NO_DEFAULTS, SETUP + "test_全部按回车接受建议值保存的就是约定好的那几个地址"),
    Retiring("tests/thin/test_settings_store.py::test_set_url_returns_and_persists_new_settings",
             "a stored URL is returned and read back", NO_SETTERS,
             "tests/thin/test_settings_db.py::test_save_then_load_returns_exactly_what_was_saved"),
    Retiring("tests/thin/test_settings_store.py::test_set_url_rejects_non_url_keys",
             "a URL cannot be stored under a setting that is not a URL", NO_SETTERS,
             "tests/thin/test_settings_db.py::test_with_value_rejects_a_url_for_a_setting_that_is_not_a_url"),
    Retiring("tests/thin/test_settings_store.py::test_set_polishing_model_checks_available_list",
             "only a model the endpoint offers is stored; the error lists the offered ones", NO_SETTERS,
             "tests/thin/test_settings_checks.py::test_unknown_model_rejected_lists_the_offered_ones"),
    Retiring("tests/thin/test_settings_store.py::test_blank_model_rejected_even_if_listed",
             "an empty or blank model name is never stored, even if the endpoint lists it", NO_SETTERS,
             "tests/thin/test_settings_checks.py::test_blank_model_rejected_even_if_listed"),
    Retiring("tests/thin/test_settings_store.py::test_load_reads_fresh_after_another_process_writes",
             "the daemon sees a change made by another process on its next read", NO_DEFAULTS + "; " + CHECKED,
             "tests/thin/test_settings_db.py::test_load_reads_fresh_after_another_process_writes"),
    Retiring("tests/thin/test_settings_store.py::test_concurrent_writers_and_readers_do_not_fail",
             "six processes writing and reading at once: no 'database is locked'", NO_SETTERS,
             "tests/thin/test_settings_db.py::test_concurrent_writers_and_readers_do_not_fail"),
    Retiring("tests/thin/test_settings_store.py::test_newer_schema_with_extra_keys_and_columns_still_loads",
             "a database written by a newer version still loads and keeps the unknown rows", NO_SETTERS,
             "tests/thin/test_settings_db.py::test_newer_schema_with_extra_keys_and_columns_still_loads"),
    # --- tests/thin/test_settings_cli.py -----------------------------------------------------------
    Retiring("tests/thin/test_settings_cli.py::test_show_prints_ticket_01_defaults",
             "`votype settings show` prints every setting", NO_DEFAULTS,
             "tests/thin/test_settings_checks.py::test_show_prints_every_stored_row"),
    Retiring("tests/thin/test_settings_cli.py::test_set_url_is_stored_and_shown",
             "`votype settings set <service> URL` stores the URL and `show` prints it",
             CHECKED + " (the old test used an unreachable address)",
             "tests/thin/test_settings_checks.py::test_set_url_checks_the_new_service_and_stores_it"),
    Retiring("tests/thin/test_settings_cli.py::test_stored_setting_survives_a_new_process",
             "a stored setting is still there for the next process", CHECKED + " (asr.example.com)",
             "tests/thin/test_settings_checks.py::test_stored_setting_survives_a_new_process"),
    Retiring("tests/thin/test_settings_cli.py::test_malformed_url_is_rejected_and_setting_unchanged",
             "12 malformed URLs are rejected and the stored URL stays", CHECKED + " (setup step uses 10.0.0.5)",
             "tests/thin/test_settings_checks.py::test_malformed_url_is_rejected_and_nothing_changes"),
    Retiring("tests/thin/test_settings_cli.py::test_models_reports_endpoint_error_without_leaking_key",
             "`settings models` reports the endpoint's 401 and never prints the key",
             CHECKED + " (the old test first stores a failing endpoint)",
             "tests/thin/test_settings_checks.py::test_models_reports_endpoint_error_without_leaking_key"),
    Retiring("tests/thin/test_settings_cli.py::test_set_model_fails_when_endpoint_unreachable",
             "choosing a model fails when the endpoint is unreachable and nothing changes",
             CHECKED + " (the old test first stores a dead endpoint)",
             "tests/thin/test_settings_checks.py::test_set_model_fails_when_endpoint_unreachable"),
    Retiring("tests/thin/test_settings_cli.py::test_setting_change_applies_to_next_transcription",
             "a changed URL and model apply to the very next transcription",
             CHECKED + " (the checks add requests the old test counts as transcriptions)",
             "tests/thin/test_settings_checks.py::test_setting_change_applies_to_next_transcription"),
    Retiring("tests/thin/test_settings_cli.py::test_transcribe_uses_stored_urls_and_model",
             "`transcribe` sends to the stored URLs with the stored model",
             CHECKED + " (the checks add requests the old test counts as transcriptions)",
             "tests/thin/test_settings_checks.py::test_transcribe_uses_stored_urls_model_and_key_file"),
    # --- tests/thin/test_polish_off.py --------------------------------------------------------------
    Retiring("tests/thin/test_polish_off.py::test_polish_is_on_and_primary_is_the_single_asr_by_default",
             "a new user has Polish on and the primary ASR as the single ASR", NO_DEFAULTS,
             SETUP + "test_第一次设置完成后润色是开的以后关掉润色时默认只用主语音识别"),
    Retiring("tests/thin/test_polish_off.py::test_unknown_stored_values_fall_back_to_defaults",
             "a stored value this version does not know never breaks loading",
             "a save now writes every row, so the old test's INSERT of an existing row fails",
             "tests/thin/test_settings_db.py::test_unknown_stored_values_are_ignored"),
    Retiring("tests/thin/test_polish_off.py::test_dialog_state_shows_polish_flag_and_asr_choices", "the settings "
             "window shows Polish off, the single ASR and a greyed model list", NO_DIALOG,
             PAGE + "test_润色关着的时候网页显示润色关只用副语音识别模型下拉框变灰但还在"),
    Retiring("tests/thin/test_polish_off.py::test_dialog_save_polish_off_is_shown_by_the_cli",
             "turning Polish off in the window is seen by the CLI; the model is kept", NO_DIALOG,
             PAGE + "test_在网页上关掉润色改用副语音识别并保存命令行看得到润色模型保留"),
    Retiring("tests/thin/test_polish_off.py::test_dialog_can_turn_polish_off_while_the_endpoint_is_down",
             "Polish can be turned off while the endpoint is down", NO_DIALOG,
             PAGE + "test_润色服务连不上时关掉润色服务仍然可以保存"),
    Retiring("tests/thin/test_polish_off.py::test_dialog_turning_polish_on_still_checks_the_model",
             "turning Polish on again still needs an offered model", NO_DIALOG,
             PAGE + "test_重新打开润色时仍然要选一个润色服务提供的模型才能保存"),
    Retiring("tests/thin/test_polish_off.py::test_dialog_rejects_an_unknown_single_asr",
             "an unknown single ASR is never stored", NO_DIALOG,
             "tests/thin/test_settings_page.py::test_save_rejects_an_unknown_single_asr"),
    Retiring("tests/thin/test_polish_off.py::test_dialog_texts_name_the_asr_and_the_polish_mode",
             "the window names the ASR (or 'unreachable') and says which model or ASR the next Recording uses",
             NO_DIALOG, "tests/thin/test_settings_page.py::test_page_texts_name_the_asr_and_the_polish_mode"),
    # --- tests/thin/test_model_picker.py (the whole file imports the removed votype.model_picker) -----
    Retiring("tests/thin/test_model_picker.py::test_fetch_lists_endpoint_models_with_current_selected",
             "the model list comes from the endpoint, with the stored model selected", NO_DIALOG,
             PAGE + "test_润色模型下拉框列出润色服务提供的模型选中的是已保存的那个"),
    Retiring("tests/thin/test_model_picker.py::test_fetch_sends_key_from_file_and_asks_only_for_models",
             "the key comes from the key file and only GET /models is sent", NO_DIALOG,
             "tests/thin/test_settings_page.py::test_models_send_the_key_from_the_file_and_ask_only_for_models"),
    Retiring("tests/thin/test_model_picker.py::test_fetch_shows_the_three_service_urls",
             "the window shows the service URLs", NO_DIALOG, PAGE + "test_网页显示设置库里的全部内容"),
    Retiring("tests/thin/test_model_picker.py::test_unreachable_endpoint_gives_error_and_no_save",
             "an unreachable endpoint shows an error and Save is off", NO_DIALOG,
             PAGE + "test_润色服务连不上时网页显示错误save_按钮不能点"),
    Retiring("tests/thin/test_model_picker.py::test_http_error_gives_error_state",
             "an HTTP error from the endpoint is shown as an error", NO_DIALOG,
             "tests/thin/test_settings_page.py::test_models_http_error_gives_an_error"),
    Retiring("tests/thin/test_model_picker.py::test_error_never_contains_the_api_key",
             "an error never shows the API key", NO_DIALOG,
             "tests/thin/test_settings_page.py::test_models_error_never_contains_the_api_key"),
    Retiring("tests/thin/test_model_picker.py::test_missing_api_key_file_gives_error_state",
             "a missing key file is shown as an error", NO_DIALOG,
             "tests/thin/test_settings_page.py::test_models_missing_api_key_file_gives_an_error"),
    Retiring("tests/thin/test_model_picker.py::test_endpoint_offering_no_models_cannot_save",
             "an endpoint offering no models cannot be saved", NO_DIALOG,
             "tests/thin/test_settings_page.py::test_endpoint_offering_no_models_cannot_save"),
    Retiring("tests/thin/test_model_picker.py::test_current_model_not_offered_selects_nothing",
             "a stored model the endpoint no longer offers is not selected", NO_DIALOG,
             PAGE + "test_已保存的润色模型不在服务提供的列表里网页不替用户选也不能保存"),
    Retiring("tests/thin/test_model_picker.py::test_loading_state_cannot_save",
             "nothing can be saved while the window is still loading", NO_DIALOG,
             PAGE + "test_网页还在读取设置时save_按钮不能点"),
    Retiring("tests/thin/test_model_picker.py::test_fetch_in_background_delivers_on_another_thread",
             "fetching the model list never freezes the tray (another thread)", NO_DIALOG,
             "tests/thin/test_settings_page.py::test_slow_model_list_does_not_block_the_daemon"),
    Retiring("tests/thin/test_model_picker.py::test_fetch_in_background_delivers_error_state",
             "a failed background fetch arrives as an error state, not a crash", NO_DIALOG,
             "tests/thin/test_settings_page.py::test_models_unreachable_endpoint_gives_an_error"),
    Retiring("tests/thin/test_model_picker.py::test_save_stores_the_chosen_model",
             "Save stores the chosen model", NO_DIALOG,
             "tests/thin/test_settings_page.py::test_save_runs_the_checks_and_stores_all_rows"),
    Retiring("tests/thin/test_model_picker.py::test_save_rejects_model_not_offered",
             "a model the endpoint does not offer is never stored", NO_DIALOG,
             "tests/thin/test_settings_page.py::test_save_rejects_a_model_not_offered"),
    Retiring("tests/thin/test_model_picker.py::test_save_never_stores_an_empty_name",
             "no model, an empty or a blank name is never stored", NO_DIALOG,
             "tests/thin/test_settings_page.py::test_save_never_stores_an_empty_model_name"),
    Retiring("tests/thin/test_model_picker.py::test_save_refused_in_error_state",
             "nothing is saved while the endpoint is failing", NO_DIALOG,
             "tests/thin/test_settings_page.py::test_save_refused_when_the_endpoint_is_unreachable"),
    Retiring("tests/thin/test_model_picker.py::test_save_refused_while_loading",
             "Save is refused while the model list is loading", NO_DIALOG,
             PAGE + "test_润色模型列表还在加载时save_按钮不能点"),
    Retiring("tests/thin/test_model_picker.py::test_cli_change_is_shown_by_the_dialog",
             "a CLI change shows up in the window", NO_DIALOG, PAGE + "test_在命令行改了设置重新打开网页就能看到"),
    Retiring("tests/thin/test_model_picker.py::test_dialog_save_is_shown_by_the_cli",
             "a change saved in the window shows up in the CLI", NO_DIALOG,
             PAGE + "test_选另一个润色模型并保存设置库里就是新模型"),
    Retiring("tests/thin/test_model_picker.py::test_dialog_save_reaches_the_daemon_status_model",
             "a model saved in the window is what the daemon reports", NO_DIALOG,
             PAGE + "test_在网页上保存后后台程序的状态里就是新模型"),
    Retiring("tests/thin/test_model_picker.py::test_dialog_keeps_no_store_of_its_own",
             "the window writes only settings.db, no store of its own", NO_DIALOG,
             "tests/thin/test_settings_page.py::test_page_keeps_no_store_of_its_own"),
)

# Files that cannot even be imported any more; pytest does not collect them (see conftest.py).
UNIMPORTABLE_FILES = ("test_model_picker.py",)


def reason(entry: Retiring) -> str:
    return f"awaiting the user's approval to retire: {entry.why}; replaced by {entry.new}"


def find(nodeid: str) -> Retiring | None:
    """The entry for a collected test (parameters stripped), if it is retiring."""
    base = nodeid.split("[", 1)[0]
    return next((entry for entry in RETIRING if entry.old == base), None)
