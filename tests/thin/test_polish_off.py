"""Polish off: each Recording goes to one chosen ASR service and its text is typed without Polish.

Covers the settings (CLI and settings page share one store), the runtime ASR list built from
GET /v1/models, the pipeline (only the chosen service is called, never the Polishing endpoint),
Traditional -> Simplified conversion, failure semantics and the Training data row.

Black-box: votype runs as a process (tests/votype_cmd.py); settings.db is prepared and read with plain
sqlite3 (tests/settings_db.py). The converter is the real libopencc (the sandbox image has it), except
where a test chooses the stand-in library /opt/votype-test/fake-opencc (docker-sandbox/fake-opencc.c),
which logs every text votype hands it. Failures are reported through the real notify-send to dunst in
a RealSession (tests/real_session.py).
"""

import csv
import json
import re
import subprocess
import uuid
from pathlib import Path

import pytest

from tests import settings_db, votype_cmd
from tests.blackbox_daemon import daemons  # noqa: F401 - fixture
from tests.fake_http import start_service, stop_service
from tests.real_session import RealSession, wait_for
from tests.thin.conftest import LONG_PRIMARY, asr_reply, models_reply, openai_endpoint, tone, write_wav

POLISH_OFF_COLUMNS = ["polish", "asr_service", "asr_model"]
CSV_HEADER = ["timestamp", "audio_path", "primary_asr", "secondary_asr", "polished", "post_processor",
              "failed_step", "polish", "asr_service", "asr_model",
              "primary_asr_s", "secondary_asr_s", "polish_s", "typing_s"]
FAKE_OPENCC_DIR = "/opt/votype-test/fake-opencc"
OPENCC_SONAME = "libopencc.so.1.1"
# OpenCC builds its data paths as <data dir> + "/" + file, and its data dir ends with "/".
TS_PHRASES = "/usr/share/opencc//TSPhrases.ocd2"
SYSTEM_PYTHON = "/usr/bin/python3"  # has PyGObject; the test runner's Python does not
TARGET_SCRIPT = Path(__file__).with_name("paste_target.py")
TARGET_TITLE = "votype-paste-target"
STATUS_LINE = re.compile(r"votype\.daemon: status: (\w+)$", re.MULTILINE)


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
def root(config_root) -> Path:
    return config_root


@pytest.fixture
def services(fake_service, root, api_key_file):
    """Factory: primary (reports sensevoice-small), secondary (404 on /models, answers `secondary_text`) and
    Polishing endpoint (offers gpt-x and gpt-y), all on and stored with gpt-x."""

    def start(secondary_text="這個軟體", **rows):
        primary = fake_service(asr_service(LONG_PRIMARY, ["sensevoice-small"]))
        secondary = fake_service(asr_service(secondary_text))
        polishing = fake_service(openai_endpoint("润色。", ["gpt-x", "gpt-y"]))
        settings_db.write_rows(root, settings_db.all_on_rows(primary.base_url, secondary.base_url,
                                                             polishing.base_url, api_key_file, "gpt-x", **rows))
        return primary, secondary, polishing

    return start


def change(root, **rows):
    """Change stored rows directly (preparing a state; the CLI's own changes are tested above)."""
    settings_db.update_rows(root, {key.replace("_", "-"): value for key, value in rows.items()})


def votype(root, *args, **run_args):
    return votype_cmd.run("--root", root, *args, **run_args)


def transcribe(root, recording, api_key_file, **run_args):
    return votype(root, "transcribe", recording, "--api-key-file", api_key_file, **run_args)


def fake_opencc_env(log: Path) -> dict:
    """The environment choosing the stand-in libopencc, which logs every input to `log`."""
    return votype_cmd.child_env() | {"LD_LIBRARY_PATH": FAKE_OPENCC_DIR, "VOTYPE_FAKE_OPENCC_LOG": str(log)}


def converted(log: Path) -> list[str]:
    """The texts votype handed the stand-in converter."""
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]


def posts(service):
    return [r for r in service.requests if r.method == "POST"]


def read_records(root) -> list[dict]:
    with open(root / "transcriptions.csv", newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def notifications_until_now(session: RealSession) -> list:
    """The Notify calls on the session bus so far: a sentinel notification sent now marks the end (dbus-monitor
    writes the calls in order), so a notification still on its way cannot be missed."""
    sentinel = f"sentinel-{uuid.uuid4()}"
    subprocess.run(["notify-send", "-a", "sentinel", "sentinel", sentinel], env=session.env, check=True, timeout=10)
    found = wait_for(lambda: next((i for i, n in enumerate(session.notifications()) if n.body == sentinel), None)
                     is not None and session.notifications())
    return found[:[n.body for n in found].index(sentinel)]


# --- settings -----------------------------------------------------------------------------


def test_cli_sets_polish_off_and_the_single_asr(root, services):
    services()

    assert votype(root, "settings", "set", "polish", "off").returncode == 0
    assert votype(root, "settings", "set", "single-asr", "secondary-asr").returncode == 0

    stored = settings_db.read_rows(root)
    assert stored["polish"] == "off"
    assert stored["single-asr"] == "secondary-asr"
    shown = votype(root, "settings", "show").stdout.splitlines()
    assert "polish = off" in shown and "single-asr = secondary-asr" in shown


@pytest.mark.parametrize("key,value", [("polish", "maybe"), ("single-asr", "polishing-endpoint"),
                                       ("single-asr", "http://127.0.0.1:1/v1")])
def test_invalid_values_are_rejected_and_nothing_stored(root, key, value):
    result = votype(root, "settings", "set", key, value)

    assert result.returncode == 1
    assert "votype:" in result.stderr
    assert not (root / "settings.db").exists()


def test_polish_off_keeps_the_stored_polishing_model(root, services):
    services()
    change(root, polishing_model="gpt-y")

    assert votype(root, "settings", "set", "polish", "off").returncode == 0
    assert votype(root, "settings", "set", "polish", "on").returncode == 0

    assert settings_db.read_rows(root)["polishing-model"] == "gpt-y"


# --- the ASR list, built at runtime from GET /v1/models ------------------------------------


def test_asr_choices_come_from_the_services_models(root, services):
    primary, secondary, _polishing = services()

    result = votype(root, "settings", "asr")

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [  # no "[unreachable: ...]": both answered
        f"* primary-asr    sensevoice-small  ({primary.base_url})",
        f"  secondary-asr  {secondary.base_url}",  # 404: shown by address
    ]
    assert [(r.method, r.path) for r in primary.requests] == [("GET", "/v1/models")]


def test_unreachable_asr_service_is_listed_by_address_with_the_error(root, services, closed_port_url):
    services()
    change(root, secondary_asr=closed_port_url)

    result = votype(root, "settings", "asr")

    assert result.returncode == 0, result.stderr
    secondary = result.stdout.splitlines()[1]
    prefix = f"  secondary-asr  {closed_port_url}  [unreachable: "
    assert secondary.startswith(prefix), secondary  # labelled by its address
    assert closed_port_url in secondary.removeprefix(prefix)  # the error names it


def test_cli_lists_asr_choices_with_the_selected_one_marked(root, services):
    primary, secondary, _polishing = services()
    assert votype(root, "settings", "set", "single-asr", "secondary-asr").returncode == 0

    result = votype(root, "settings", "asr")

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        f"  primary-asr    sensevoice-small  ({primary.base_url})",
        f"* secondary-asr  {secondary.base_url}",
    ]


# --- the pipeline with Polish off ------------------------------------------------------------


def test_polish_off_sends_only_to_the_chosen_asr_and_never_polishes(root, services, recording, api_key_file):
    primary, secondary, polishing = services()
    change(root, polish="off")

    result = transcribe(root, recording, api_key_file)  # the real converter: LONG_PRIMARY is Simplified already

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == LONG_PRIMARY
    assert len(posts(primary)) == 1
    assert secondary.requests == [] and polishing.requests == []


def test_polish_off_with_secondary_converts_to_simplified(root, services, recording, api_key_file, tmp_path):
    primary, secondary, polishing = services()
    change(root, polish="off", single_asr="secondary-asr")
    log = tmp_path / "opencc.jsonl"

    result = transcribe(root, recording, api_key_file, env=fake_opencc_env(log))

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "这个软体"
    assert converted(log) == ["這個軟體"]
    assert primary.requests == [] and polishing.requests == []
    fields = posts(secondary)[0].multipart_fields()
    assert fields["model"] == b"small" and fields["file"][:4] == b"RIFF"


def test_polish_off_needs_no_api_key(root, services, recording, tmp_path):
    services()
    change(root, polish="off")

    result = transcribe(root, recording, tmp_path / "no-such-key")

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == LONG_PRIMARY


def test_chosen_asr_failure_reports_and_types_nothing(root, fake_service, recording, api_key_file,
                                                      closed_port_url, real_desktop):
    secondary = fake_service(asr_service("這個軟體"))
    polishing = fake_service(openai_endpoint("润色。", ["gpt-x"]))
    settings_db.write_rows(root, settings_db.all_on_rows(closed_port_url, secondary.base_url, polishing.base_url,
                                                         api_key_file, "gpt-x", polish="off",
                                                         single_asr="primary-asr"))

    result = transcribe(root, recording, api_key_file, env=real_desktop.env)

    assert result.returncode == 1
    assert result.stdout == ""
    assert "primary ASR service failed" in result.stderr and "Nothing was typed." in result.stderr
    assert secondary.requests == [] and polishing.requests == []
    assert read_records(root)[0]["failed_step"] == "single_asr"
    [notification] = notifications_until_now(real_desktop)  # notify-send ran to its end before votype exited
    assert (notification.app_name, notification.summary, notification.urgency) == ("Votype", "Votype error", "normal")
    assert notification.body in (root / "errors.log").read_text(encoding="utf-8")


def test_unavailable_converter_reports_and_types_the_asr_text(root, services, recording, api_key_file,
                                                              real_desktop, tmp_path):
    """The real libopencc cannot open its dictionary (strace makes the open fail with ENOENT)."""
    services()
    change(root, polish="off", single_asr="secondary-asr")
    fault = votype_cmd.Fault("open,openat", "ENOENT", tmp_path / "strace.log", when="1+", path=TS_PHRASES)

    result = transcribe(root, recording, api_key_file, env=real_desktop.env, fault=fault)

    assert fault.injected() >= 1
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "這個軟體"
    assert "OpenCC cannot open t2s.json" in result.stderr  # strace writes to stderr too: only "in"
    [notification] = notifications_until_now(real_desktop)
    assert (notification.app_name, notification.summary) == ("Votype", "Votype error")
    assert "Traditional-to-Simplified conversion failed" in notification.body


def test_polish_off_csv_row_records_the_service_model_and_polish_off(root, services, recording, api_key_file):
    _primary, secondary, _polishing = services()
    change(root, polish="off", single_asr="secondary-asr")

    transcribe(root, recording, api_key_file)

    record = read_records(root)[0]
    assert list(record)[7:10] == POLISH_OFF_COLUMNS  # then the step times (tests/thin/test_step_times.py)
    assert record["primary_asr"] == "" and record["secondary_asr"] == "這個軟體"
    assert record["polished"] == "这个软体" and record["post_processor"] == ""
    assert (record["polish"], record["asr_service"], record["asr_model"]) == ("off", secondary.base_url, "small")
    assert record["failed_step"] == ""


@pytest.fixture(scope="module")
def fake_opencc_is_the_converter(tmp_path_factory):
    """Module guard: with the stand-in library chosen, votype's conversions do reach it (its log is written),
    so an empty log means no conversion, not a converter loaded from somewhere else."""
    tmp = tmp_path_factory.mktemp("fake-opencc-guard")
    secondary = start_service(asr_service("這個軟體"))
    try:
        root = tmp / "root"
        settings_db.write_rows(root, primary_asr="http://127.0.0.1:1/v1", secondary_asr=secondary.base_url,
                               secondary_asr_state="on", polish="off", single_asr="secondary-asr")
        log = tmp / "opencc.jsonl"
        recording = write_wav(tmp / "recording.wav", tone(0.5, 3000))
        result = votype(root, "transcribe", recording, env=fake_opencc_env(log))
        assert result.returncode == 0, result.stderr
        assert converted(log) == ["這個軟體"], "the stand-in libopencc is not the converter votype uses"
    finally:
        stop_service(secondary)


def test_polish_on_behaves_as_before(root, services, recording, api_key_file, tmp_path, fake_opencc_is_the_converter):
    primary, secondary, polishing = services(polish="on")
    log = tmp_path / "opencc.jsonl"

    result = transcribe(root, recording, api_key_file, env=fake_opencc_env(log))

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "润色。"
    assert len(posts(primary)) == 1 and len(posts(secondary)) == 1
    assert [r.path for r in polishing.requests] == ["/v1/chat/completions"]
    assert converted(log) == []
    record = read_records(root)[0]
    assert (record["polish"], record["asr_service"], record["asr_model"]) == ("on", "", "")


def statuses(daemon_log: str) -> list[str]:
    """The daemon's status changes, in order, from its log lines `votype.daemon: status: <status>`."""
    return STATUS_LINE.findall(daemon_log)


def test_daemon_transcriber_reads_polish_off_per_recording(root, services, real_desktop, daemons, tmp_path):
    """A running daemon reads Polish on/off from settings.db for each Recording, without a restart."""
    _primary, _secondary, polishing = services(polish="off")
    typed_file = tmp_path / "typed.txt"
    real_desktop.open_focused([SYSTEM_PYTHON, str(TARGET_SCRIPT), TARGET_TITLE, str(typed_file)], TARGET_TITLE)
    sound = write_wav(tmp_path / "tone.wav", tone(1.0, 8000))
    daemon = daemons(root, env=real_desktop.env)

    def typed() -> str:
        return typed_file.read_text(encoding="utf-8") if typed_file.exists() else ""

    def dictate(expected: str) -> list[str]:
        """One Recording through the hotkey command; the status changes it caused."""
        start = len(daemon.stderr())
        assert daemon.votype("toggle").returncode == 0
        real_desktop.play(sound)
        assert daemon.votype("toggle").returncode == 0
        daemon.wait_status("idle")
        wait_for(lambda: typed() == expected, timeout_s=10.0)
        return statuses(daemon.stderr()[start:])

    first = dictate(LONG_PRIMARY)
    polished_after_first = len(polishing.requests)
    change(root, polish="on")
    second = dictate(LONG_PRIMARY + "润色。")

    assert first == ["recording", "processing", "idle"]
    assert second == ["recording", "processing", "polishing", "idle"]
    assert polished_after_first == 0
    assert [r.path for r in polishing.requests] == ["/v1/chat/completions"]
    assert notifications_until_now(real_desktop) == []
    assert not (root / "errors.log").exists()


# --- Training data header upgrade ------------------------------------------------------------


@pytest.mark.parametrize("old_header", [CSV_HEADER[:6], CSV_HEADER[:7]])
def test_older_csv_headers_get_the_new_columns_appended(root, services, recording, api_key_file, old_header):
    old_row = ["2026-01-01 00:00:00", "/old.wav", "旧", "old", "旧。", "gemini-merge", ""][:len(old_header)]
    services(polish="off")
    with open(root / "transcriptions.csv", "w", newline="", encoding="utf-8") as f:
        csv.writer(f).writerows([old_header, old_row])

    transcribe(root, recording, api_key_file)

    with open(root / "transcriptions.csv", newline="", encoding="utf-8") as f:
        rows = list(csv.reader(f))
    assert rows[0] == CSV_HEADER
    assert rows[0][7:10] == POLISH_OFF_COLUMNS
    assert rows[1] == old_row
    assert rows[2][7] == "off"


# --- the real converter (libopencc, as the .deb depends on it; the sandbox image installs it) -----


def typed_with_real_converter(root, services, recording, api_key_file, secondary_text) -> str:
    services(secondary_text, polish="off", single_asr="secondary-asr")
    result = transcribe(root, recording, api_key_file)
    assert result.returncode == 0, result.stderr
    return result.stdout.rstrip("\n")


def test_real_converter_turns_traditional_into_simplified(root, services, recording, api_key_file):
    assert typed_with_real_converter(root, services, recording, api_key_file, "這個軟體們說") == "这个软体们说"


def test_real_converter_keeps_english_letter_case(root, services, recording, api_key_file):
    """Old test_firered_punc.py TestCasePreservation (2026-03): English terms keep their case (Git,
    GitHub, API, gpt-5.6) through every step that rewrites text; with Polish off that is the converter."""
    typed = typed_with_real_converter(root, services, recording, api_key_file,
                                      "我們用 GitHub Actions 跑 API 測試，模型是 gpt-5.6-terra，iPhone 和 macOS 也行。")
    assert typed == "我们用 GitHub Actions 跑 API 测试，模型是 gpt-5.6-terra，iPhone 和 macOS 也行。"


def opencc_library_paths() -> list[str]:
    """Both spellings of the installed libopencc.so.1.1 (/lib is a link to usr/lib): the loader may use either."""
    listing = subprocess.run(["ldconfig", "-p"], capture_output=True, text=True, check=True).stdout
    [path] = {line.split(" => ")[1].strip() for line in listing.splitlines()
              if line.strip().startswith(OPENCC_SONAME + " ")}
    other = path.removeprefix("/usr") if path.startswith("/usr/") else "/usr" + path
    return [path, other]


def test_real_converter_without_the_library_raises_conversion_unavailable(root, services, recording, api_key_file,
                                                                         real_desktop, tmp_path):
    """The library cannot be opened (strace makes every open of it fail with ENOENT; libopencc.so, the
    -dev package's name, is not installed): reported once, the text typed unconverted."""
    services(polish="off", single_asr="secondary-asr")
    first, second = opencc_library_paths()
    fault = votype_cmd.Fault("open,openat", "ENOENT", tmp_path / "strace.log", when="1+", path=first,
                             more_paths=(second,))

    result = transcribe(root, recording, api_key_file, env=real_desktop.env, fault=fault)

    assert fault.injected() >= 1
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "這個軟體"
    assert "Traditional-to-Simplified conversion failed" in result.stderr  # strace writes here too: only "in"
    assert "OpenCC library not found" in result.stderr
    [notification] = notifications_until_now(real_desktop)
    assert (notification.app_name, notification.summary) == ("Votype", "Votype error")


def test_polish_off_joins_segment_lines_so_no_enter_is_typed(root, fake_service, recording, api_key_file):
    """whisper.cpp returns one line per segment; typed as is, each newline would press Enter."""
    secondary = fake_service(asr_service("這個軟體\n我們說\n"))
    settings_db.write_rows(root, primary_asr="http://127.0.0.1:1/v1", secondary_asr=secondary.base_url,
                           secondary_asr_state="on", polish="off", single_asr="secondary-asr")

    result = transcribe(root, recording, api_key_file)

    assert result.returncode == 0, result.stderr
    assert result.stdout == "这个软体 我们说\n"
    assert read_records(root)[0]["secondary_asr"] == "這個軟體\n我們說"
