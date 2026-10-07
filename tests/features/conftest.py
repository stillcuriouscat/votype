"""Step code for the Chinese scenarios in tests/features/*.feature.

Everything runs in a private world per scenario: a temporary HOME and config root, fake
HTTP services (on the suggested ports 8040/8050/8317/8060 where a scenario says so; the
sandbox has its own network namespace), the real `votype setup` driven through a pty
(tests/drivers/setup_driver.py), the real `votype daemon` (tests/blackbox_daemon.py) and a real
headless Chromium driven by Playwright.

Black-box: votype runs only as a process (tests/votype_cmd.py); settings.db is read and written with
plain sqlite3 (tests/settings_db.py). The steps only daemon.feature uses are in test_daemon.py.
"""

import io
import json
import os
import re
import shutil
import socket
import threading
import time
import wave
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright
from pytest_bdd import given, parsers, step, then, when

from tests import settings_db, votype_cmd
from tests.blackbox_daemon import kill_process_group, start_daemon
from tests.drivers.setup_driver import CLEAR, CTRL_C, ENTER, drive, votype_command
from tests.fake_http import RecordedRequest
from tests.settings_page_client import page_url

CHROMIUM = shutil.which("chromium") or "/usr/bin/chromium"
SUGGESTED_PORTS = {settings_db.PRIMARY_ASR: 8040, settings_db.SECONDARY_ASR: 8050,
                   settings_db.POLISHING_ENDPOINT: 8317, settings_db.PHONEME_SERVICE: 8060}
SUGGESTED_MODELS = ["gpt-5.6-terra", "gpt-5.6-luna", "gpt-5.5"]
KEY_FILE = ".config/cli-proxy-api/client_api_key"
API_KEY = "feature-test-key"
UI_TIMEOUT_MS = 15_000
CLI_TIMEOUT_S = 60.0
NO_SESSION_BUS = "unix:path=/nonexistent/votype-test-no-session-bus"

# The words the scenarios use -> the prompt ids of the setup driver.
QUESTIONS = {
    "主语音识别服务地址": "primary-asr",
    "副语音识别服务地址": "secondary-asr",
    "润色服务地址": "polishing-endpoint",
    "密钥文件": "api-key-file",
    "润色模型": "polishing-model",
    "音素服务地址": "phoneme-service",
    "只用哪个语音识别": "single-asr",
    "重试还是放弃": "retry-or-abort",
    "是否关闭副语音识别服务": "turn-off-secondary-asr",
    "是否关闭润色服务": "turn-off-polishing-endpoint",
    "是否关闭音素服务": "turn-off-phoneme-service",
}
ANSWERS = {"按回车": ENTER, "清空后回车": CLEAR, "按 Ctrl-C": CTRL_C}
SETTINGS = {
    "主语音识别服务": settings_db.PRIMARY_ASR,
    "副语音识别服务": settings_db.SECONDARY_ASR,
    "副语音识别服务开关": settings_db.SECONDARY_ASR_STATE,
    "润色服务": settings_db.POLISHING_ENDPOINT,
    "润色服务开关": settings_db.POLISH,
    "润色模型": settings_db.POLISHING_MODEL,
    "密钥文件": settings_db.API_KEY_FILE,
    "音素服务": settings_db.PHONEME_SERVICE,
    "音素服务开关": settings_db.PHONEME_SERVICE_STATE,
    "不润色时用的语音识别": settings_db.SINGLE_ASR,
}
VALUES = {"开": settings_db.ON, "关": settings_db.OFF,
          "主语音识别服务": settings_db.PRIMARY_ASR, "副语音识别服务": settings_db.SECONDARY_ASR}
SWITCHES = {"副语音识别服务": "secondary-asr-state", "润色服务": "polish", "音素服务": "phoneme-service-state"}
SERVICE_WORDS = {"主语音识别服务": settings_db.PRIMARY_ASR, "副语音识别服务": settings_db.SECONDARY_ASR,
                 "润色服务": settings_db.POLISHING_ENDPOINT, "音素服务": settings_db.PHONEME_SERVICE}


# --- fake services ------------------------------------------------------------------------


@dataclass
class Fake:
    """A fake ASR / Phoneme service or Polishing endpoint that records every request."""

    kind: str  # "asr" or "polishing"
    models: list = field(default_factory=list)  # GET /models ids; an ASR service with none answers 404
    delay_s: float = 0.0
    requests: list = field(default_factory=list)
    server: ThreadingHTTPServer | None = None

    address: tuple = ("127.0.0.1", 0)  # kept after stop(), so a stopped service still has its URL

    @property
    def url(self) -> str:
        host, port = self.address
        return f"http://{host}:{port}/v1"

    def respond(self, request: RecordedRequest) -> tuple[int, dict]:
        if request.method == "GET":
            if self.kind == "asr" and not self.models:
                return 404, {"error": "not found"}
            return 200, {"object": "list", "data": [{"id": m, "object": "model"} for m in self.models]}
        if self.kind == "asr":
            return 200, {"text": ""}
        return 200, {"choices": [{"message": {"role": "assistant", "content": "好。"}}]}

    def stop(self) -> None:
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.server = None

    def posts(self) -> list:
        return [r for r in self.requests if r.method == "POST"]


def _handler(fake: Fake):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - http.server naming
            self._handle("GET")

        def do_POST(self):  # noqa: N802 - http.server naming
            self._handle("POST")

        def _handle(self, method):
            length = int(self.headers.get("Content-Length", 0))
            request = RecordedRequest(self.path, dict(self.headers), self.rfile.read(length), method)
            fake.requests.append(request)
            time.sleep(fake.delay_s)
            status, payload = fake.respond(request)
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    return Handler


def start_fake(kind: str, port: int = 0, models=()) -> Fake:
    fake = Fake(kind=kind, models=list(models))
    ThreadingHTTPServer.allow_reuse_address = True
    fake.server = ThreadingHTTPServer(("127.0.0.1", port), _handler(fake))
    fake.address = fake.server.server_address
    threading.Thread(target=fake.server.serve_forever, args=(0.05,), daemon=True).start()
    return fake


def unused_port_url() -> str:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{sock.getsockname()[1]}/v1"


# --- the world of one scenario ----------------------------------------------------------------


class Chromium:
    """One headless Chromium for the whole test run, started on first use (it is heavy on threads,
    and the sandbox caps processes plus threads); each scenario gets its own fresh context."""

    ARGS = ["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu", "--no-first-run", "--no-zygote",
            "--renderer-process-limit=1", "--disable-extensions", "--disable-background-networking",
            "--disable-component-update", "--disable-features=Translate,MediaRouter,OptimizationHints"]

    def __init__(self, home: Path) -> None:
        self._home = home
        self._playwright = None
        self._browser = None

    def new_context(self):
        if self._browser is None:
            self._playwright = sync_playwright().start()
            self._browser = self._playwright.chromium.launch(
                executable_path=CHROMIUM, headless=True, env={"HOME": str(self._home)}, args=self.ARGS)
        return self._browser.new_context()

    def close(self) -> None:
        if self._browser is not None:
            self._browser.close()
            self._playwright.stop()


@pytest.fixture(scope="session")
def chromium(tmp_path_factory):
    browser = Chromium(tmp_path_factory.mktemp("chromium-home"))
    yield browser
    browser.close()


@pytest.fixture(autouse=True)
def no_session_bus(monkeypatch):
    """A session bus address nobody listens on, so a real notify-send outside a RealSession fails at once
    instead of autolaunching a bus (as in tests/blackbox/conftest.py)."""
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", NO_SESSION_BUS)


@pytest.fixture
def world(tmp_path, chromium):
    home = tmp_path / "home"
    home.mkdir()
    state = SimpleNamespace(
        home=home, root=tmp_path / "root", out_dir=tmp_path / "daemon", fakes={},
        other=None, result=None, before=None, command=None, daemon=None, page_url=None,
        chromium=chromium, context=None, page=None, pending_routes=[],
    )
    yield state
    for fake in list(state.fakes.values()) + ([state.other] if state.other else []):
        fake.stop()
    if state.context is not None:
        state.context.close()
    if state.daemon is not None:
        state.daemon.stop()
        kill_process_group(state.daemon.process)
        state.daemon.assert_no_crash()


def child_env(world) -> dict:
    """What a votype process of this world gets on top of the test's environment: the world's HOME."""
    return {"HOME": str(world.home), "PYTHONDONTWRITEBYTECODE": "1"}


def votype_env(world) -> dict:
    return {**_base_env(), **child_env(world)}


def votype_cli(world, *args):
    """Run `votype --root R ARGS...` (the votype under test, tests/votype_cmd.py) to its end."""
    return votype_cmd.run("--root", world.root, *args, env=votype_env(world), timeout=CLI_TIMEOUT_S)


def _base_env() -> dict:
    return {k: v for k, v in os.environ.items() if k != "VOTYPE_ROOT"}


def key_file(world) -> Path:
    return world.home / KEY_FILE


def write_key_file(world) -> Path:
    path = key_file(world)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{API_KEY}\n")
    return path


def expand(world, text: str) -> str:
    return str(world.home / text[2:]) if text.startswith("~/") else text


def settings_file(world) -> Path:
    return settings_db.db_path(world.root)


def stored_rows(world) -> dict | None:
    """The raw rows of settings.db ({key: value}), None when there is no settings.db."""
    return settings_db.read_rows(world.root)


def remember_settings(world) -> None:
    """Remember the raw rows, with the time each was written, to compare with later."""
    world.before = settings_db.read_rows_with_times(world.root)


def store(world, rows: dict) -> None:
    """Store these settings as votype's save does (missing switches off, single-asr primary-asr)."""
    settings_db.write_rows(world.root, rows)
    remember_settings(world)


def change_stored(world, changes: dict) -> None:
    """Change only these rows of the stored settings."""
    settings_db.update_rows(world.root, changes)
    remember_settings(world)


def table_rows(datatable) -> list[list[str]]:
    return [[cell.strip() for cell in row] for row in datatable[1:]]


def is_silent_second(request: RecordedRequest) -> bool:
    audio = request.multipart_fields()["file"]
    with wave.open(io.BytesIO(audio)) as wav:
        shape = (wav.getnchannels(), wav.getsampwidth(), wav.getframerate(), wav.getnframes())
        return shape == (1, 2, 16000, 16000) and set(wav.readframes(16000)) == {0}


# --- Given: settings and services -----------------------------------------------------------


@given("这个配置目录里还没有任何设置")
def no_settings(world):
    settings_file(world).unlink(missing_ok=True)
    remember_settings(world)


@given("建议的地址上都有正常工作的服务")
def suggested_services(world):
    for key, port in SUGGESTED_PORTS.items():
        kind = "polishing" if key == settings_db.POLISHING_ENDPOINT else "asr"
        world.fakes[key] = start_fake(kind, port, SUGGESTED_MODELS if kind == "polishing" else ())
    write_key_file(world)


@given(parsers.parse("{service}没有运行"))
def service_not_running(world, service):
    fake = world.fakes.pop(SERVICE_WORDS[service], None)
    if fake is not None:
        fake.stop()


@given(parsers.parse("另一个地址 {url} 上有正常工作的语音识别服务"))
def other_service_at(world, url):
    world.other = start_fake("asr", urlsplit(url).port)


@given("另一个地址上有正常工作的语音识别服务")
def other_service(world):
    world.other = start_fake("asr")


@given("密钥文件不存在")
def no_key_file(world):
    key_file(world).unlink(missing_ok=True)


DAMAGED_BYTES = b"this is not an SQLite database, it was damaged" * 100


@given("设置库文件坏了，不是一个能读的数据库")
def damaged_settings(world):
    world.root.mkdir(parents=True, exist_ok=True)
    settings_file(world).write_bytes(DAMAGED_BYTES)


@then("坏掉的设置库文件原样留在旁边")
def damaged_file_kept(world):
    kept = list(world.root.glob("settings.db.damaged-*"))
    assert len(kept) == 1 and kept[0].read_bytes() == DAMAGED_BYTES


@given("已经保存过这样的设置:")
def stored_settings(world, datatable):
    rows = {SETTINGS[name]: VALUES.get(value, expand(world, value)) for name, value in table_rows(datatable)}
    store(world, rows)


@given(parsers.parse("主、副语音识别服务和润色服务都在正常工作，润色服务提供模型 {models}"))
def running_services(world, models):
    world.fakes[settings_db.PRIMARY_ASR] = start_fake("asr")
    world.fakes[settings_db.SECONDARY_ASR] = start_fake("asr")
    world.fakes[settings_db.POLISHING_ENDPOINT] = start_fake("polishing", models=models.split("、"))
    write_key_file(world)


@given(parsers.parse("设置里三个服务都打开，润色模型是 {model}"))
def three_services_on(world, model):
    store(world, settings_db.all_on_rows(
        world.fakes[settings_db.PRIMARY_ASR].url, world.fakes[settings_db.SECONDARY_ASR].url,
        world.fakes[settings_db.POLISHING_ENDPOINT].url, key_file(world), model))


@given(parsers.parse("{service}停了"))
def service_stopped(world, service):
    world.fakes[SERVICE_WORDS[service]].stop()


@given(parsers.parse("设置里的润色模型是 {model}"))
def stored_model(world, model):
    change_stored(world, {settings_db.POLISHING_MODEL: model})


@given("设置里润色是关的，不润色时只用副语音识别服务")
def polish_off_secondary(world):
    change_stored(world, {settings_db.POLISH: settings_db.OFF, settings_db.SINGLE_ASR: settings_db.SECONDARY_ASR})


@given(parsers.parse("设置里润色是关的，润色模型是 {model}"))
def polish_off_with_model(world, model):
    change_stored(world, {settings_db.POLISH: settings_db.OFF, settings_db.POLISHING_MODEL: model})


@given(parsers.parse("主语音识别服务报告的模型名是 {model}"))
def primary_reports(world, model):
    world.fakes[settings_db.PRIMARY_ASR].models = [model]


@given(parsers.parse("浏览器读取设置时会慢 {seconds:d} 秒"))
def slow_settings_read(world, seconds):
    world.hold_settings_read = True


@given(parsers.parse("润色服务列出模型要 {seconds:d} 秒"))
def slow_models(world, seconds):
    world.fakes[settings_db.POLISHING_ENDPOINT].delay_s = seconds


@given(parsers.parse("用户在命令行运行 votype settings set {key} {value}"))
def cli_set_before(world, key, value):
    result = votype_cli(world, "settings", "set", key, value)
    assert result.returncode == 0, result.stderr


@given("后台程序正在运行")
def daemon_running(world):
    """The real `votype --root R daemon --no-tray`; the page URL is what `votype settings page` prints."""
    world.daemon = start_daemon(world.root, world.out_dir, env=votype_cmd.child_env(votype_env(world)))
    world.page_url = page_url(world.root, env=votype_env(world))
    remember_settings(world)


# --- When ---------------------------------------------------------------------------------------


@when("用户运行 votype setup，并这样回答:")
def run_setup(world, datatable):
    answers = [(QUESTIONS[question], ANSWERS.get(answer, answer)) for question, answer in table_rows(datatable)]
    world.result = drive(votype_command(world.root), answers, env=child_env(world))


@when(parsers.parse("用户运行 votype settings set {key} {value}"))
def run_settings_set(world, key, value):
    value = value.replace("<另一个地址>", world.other.url if world.other else "")
    value = value.replace("<没有服务的地址>", unused_port_url())
    world.command = votype_cli(world, "settings", "set", key, value)


def _browser(world):
    if world.context is None:
        world.context = world.chromium.new_context()
    return world.context


def _open_page(world, wait: bool):
    page = _browser(world).new_page()
    page.set_default_timeout(UI_TIMEOUT_MS)
    if getattr(world, "hold_settings_read", False):
        page.route("**/api/settings", lambda route: world.pending_routes.append(route))
    page.goto(world.page_url, wait_until="domcontentloaded")
    if wait:
        page.wait_for_selector("body[data-ready='true']")
    world.page = page


@when("用户用浏览器打开设置网页")
def open_page(world):
    _open_page(world, wait=True)


@when("用户用浏览器打开设置网页，不等它读完")
def open_page_no_wait(world):
    _open_page(world, wait=False)


@when("有人打开设置网页的地址，但去掉了口令")
def open_without_token(world):
    page = _browser(world).new_page()
    world.response = page.goto(world.page_url.split("?", 1)[0])
    world.page = page


@when(parsers.parse("用户在润色模型下拉框里选 {model}"))
def choose_model(world, model):
    world.page.select_option("#polishing-model", model)


@when('用户点 "Save"')
def click_save(world):
    world.page.click("#save")
    world.page.wait_for_function(
        "() => ['ok', 'error'].includes(document.getElementById('message').className)")


@when(parsers.parse('用户关掉 "{service}" 的开关'))
def switch_off(world, service):
    world.page.uncheck(f"#{SWITCHES[service]}")


@when(parsers.parse('用户打开 "{service}" 的开关'))
def switch_on(world, service):
    world.page.check(f"#{SWITCHES[service]}")


@when(parsers.parse('用户打开 "音素服务" 的开关，地址填一个没有服务的端口'))
def phoneme_on_dead(world):
    world.page.check("#phoneme-service-state")
    world.page.fill("#phoneme-service", unused_port_url())


@when('用户把 "润色服务" 的地址改成一个没有服务的端口，并点 "Load models"')
def endpoint_to_dead_port(world):
    world.page.fill("#polishing-endpoint", unused_port_url())
    world.page.click("#reload-models")


@when('用户在 "ASR when Polish is off" 下拉框里选副语音识别服务')
def choose_secondary(world):
    world.page.select_option("#single-asr", settings_db.SECONDARY_ASR)


@when(parsers.parse('用户在 "{field}" 一栏填 {value}'))
def fill_field(world, field, value):
    world.page.fill(f"#{field}", value)


@when('用户在 "主语音识别服务" 一栏填上正常工作的主语音识别服务地址')
def fill_primary(world):
    world.page.fill("#primary-asr", world.fakes[settings_db.PRIMARY_ASR].url)
    world.page.press("#primary-asr", "Tab")
    expect(world.page.locator("#save")).to_be_enabled()


# --- Then: setup --------------------------------------------------------------------------------


@then("设置成功保存")
def setup_saved(world):
    assert world.result.exit_code == 0, world.result.transcript
    assert settings_db.configured(world.root), stored_rows(world)


@then("保存的设置是:")
def saved_settings_are(world, datatable):
    rows = stored_rows(world)
    expected = {SETTINGS[name]: VALUES.get(value, expand(world, value)) for name, value in table_rows(datatable)}
    assert rows is not None, world.result and world.result.transcript
    assert {key: rows.get(key, "") for key in expected} == expected, world.result and world.result.transcript


@then("问题预先填好的值是:")
def prefilled_values(world, datatable):
    for question, value in table_rows(datatable):
        shown = re.sub(r"[\x00-\x1f]|\x1b\[[0-9;?]*[A-Za-z]", "", world.result.prefilled[QUESTIONS[question]][0])
        assert shown.strip() == value, (question, shown, world.result.transcript)


@then(parsers.parse('屏幕上提示过 "{text}"'))
def screen_showed(world, text):
    assert text in world.result.transcript, world.result.transcript


@then(parsers.parse('设置失败，屏幕上写着 "{text}"'))
def setup_failed(world, text):
    assert world.result.exit_code not in (0, None), world.result.transcript
    assert text in world.result.transcript, world.result.transcript


@then("什么设置都没有保存")
def nothing_saved(world):
    assert not settings_file(world).exists()


@then("保存的设置和运行前一样")
def settings_unchanged_by_setup(world):
    """The same rows and values (Setup saved them again, so the times are newer)."""
    assert world.before is not None
    assert stored_rows(world) == {key: value for key, (value, _written) in world.before.items()}


@then("主语音识别服务收到了一段 1 秒、16 kHz 的静音录音")
def primary_got_silence(world):
    posts = world.fakes[settings_db.PRIMARY_ASR].posts()
    assert [r.path for r in posts] == ["/v1/audio/transcriptions"] and is_silent_second(posts[0])


@then("另一个地址上的服务收到了一段 1 秒、16 kHz 的静音录音")
def other_got_silence(world):
    posts = world.other.posts()
    assert [r.path for r in posts] == ["/v1/audio/transcriptions"] and is_silent_second(posts[0])


@then("润色服务没有收到任何生成文字的请求")
def no_generation(world):
    assert world.fakes[settings_db.POLISHING_ENDPOINT].posts() == []


# --- Then: CLI and daemon -------------------------------------------------------------------------


@then("命令成功")
def command_ok(world):
    assert world.command.returncode == 0, world.command.stderr


@then(parsers.parse('命令失败，并提示 "{text}"'))
def command_failed(world, text):
    assert world.command.returncode != 0
    assert text in world.command.stderr, world.command.stderr


@then("设置库没有变化")
def settings_unchanged(world):
    """Not one row added, removed, changed or written again."""
    assert world.before is not None
    assert settings_db.read_rows_with_times(world.root) == world.before


@step(parsers.parse('命令 votype settings show 显示 "{line}"'))
def settings_show_shows(world, line):
    line = line.replace("<另一个地址>", world.other.url if world.other else "")
    result = votype_cli(world, "settings", "show")
    assert line in result.stdout.splitlines(), result.stdout + result.stderr


@then(parsers.parse('命令 votype status 显示 "{line}"'))
def status_shows(world, line):
    result = votype_cli(world, "status")
    assert line in result.stdout.splitlines(), result.stdout + result.stderr


# --- Then: the settings page ----------------------------------------------------------------------


def form_rows(page) -> dict:
    return page.evaluate("""() => {
        const rows = {};
        for (const id of ["primary-asr", "secondary-asr", "polishing-endpoint", "api-key-file", "phoneme-service"])
            rows[id] = document.getElementById(id).value;
        for (const id of ["secondary-asr-state", "polish", "phoneme-service-state"])
            rows[id] = document.getElementById(id).checked ? "on" : "off";
        rows["polishing-model"] = document.getElementById("polishing-model").value;
        rows["single-asr"] = document.getElementById("single-asr").value;
        for (const id of ["asr-timeout-s", "asr-timeout-s-per-audio-s", "polish-timeout-s", "long-polish-base-s",
                          "long-polish-s-per-char"])
            rows[id] = document.getElementById(id).value;
        return rows;
    }""")


@then("网页上显示的设置和设置库里的一模一样")
def page_matches_db(world):
    """Every setting (the timeouts too) shows its raw row; a setting with no row shows empty."""
    rows = stored_rows(world)
    assert rows is not None and set(rows) <= set(settings_db.KEYS), rows
    assert form_rows(world.page) == {key: rows.get(key, "") for key in settings_db.KEYS}


@then("超时的格子都是空的，灰字写着:")
def timeout_placeholders(world, datatable):
    for field, placeholder in table_rows(datatable):
        expect(world.page.locator(f"#{field}")).to_have_value("")
        expect(world.page.locator(f"#{field}")).to_have_attribute("placeholder", placeholder)


@then("网页上显示三个服务的地址，开关都是打开的")
def page_shows_urls(world):
    for key in (settings_db.PRIMARY_ASR, settings_db.SECONDARY_ASR, settings_db.POLISHING_ENDPOINT):
        expect(world.page.locator(f"#{key}")).to_have_value(world.fakes[key].url)
    expect(world.page.locator("#secondary-asr-state")).to_be_checked()
    expect(world.page.locator("#polish")).to_be_checked()


@then(parsers.parse('网页上的提示是 "{text}"'))
def page_message(world, text):
    expect(world.page.locator("#message")).to_have_text(text)


@then(parsers.parse('网页上的提示以 "Error:" 开头，并提到 "{text}"'))
def page_error(world, text):
    message = world.page.locator("#message")
    expect(message).to_have_text(re.compile(r"^Error: "))
    expect(message).to_contain_text(text)


@then(parsers.parse("润色模型下拉框里依次是 {models}"))
def model_options(world, models):
    options = world.page.locator("#polishing-model option").evaluate_all(
        "options => options.filter(o => o.value).map(o => o.value)")
    assert options == models.split("、")


@then(parsers.parse("润色模型下拉框选中的是 {model}"))
def model_selected(world, model):
    expect(world.page.locator("#polishing-model")).to_have_value(model)


@then("润色模型下拉框没有选中任何模型")
def no_model_selected(world):
    expect(world.page.locator("#polishing-model")).to_have_value("")


@then("浏览器里看到的是拒绝访问（403），看不到任何设置")
def refused(world):
    assert world.response.status == 403
    assert "Votype Settings" not in world.page.content()
    assert world.fakes[settings_db.PRIMARY_ASR].url not in world.page.content()


@then('"Save" 按钮是灰的，点不了')
def save_disabled(world):
    expect(world.page.locator("#save")).to_be_disabled()


@then('等模型加载完以后 "Save" 按钮可以点了')
def save_enabled_later(world):
    expect(world.page.locator("#save")).to_be_enabled(timeout=UI_TIMEOUT_MS)


@then(parsers.parse('网页上显示 "{text}"'))
def page_shows(world, text):
    expect(world.page.get_by_text(text)).to_be_visible()


@then(parsers.parse('"{service}" 的开关是关的'))
def switch_is_off(world, service):
    expect(world.page.locator(f"#{SWITCHES[service]}")).not_to_be_checked()


@then('"ASR when Polish is off" 下拉框选中的是副语音识别服务')
def secondary_selected(world):
    expect(world.page.locator("#single-asr")).to_have_value(settings_db.SECONDARY_ASR)


@then(parsers.parse("润色模型下拉框是灰的，里面仍然列着 {model}"))
def model_list_greyed(world, model):
    select = world.page.locator("#polishing-model")
    expect(select).to_be_disabled()
    expect(select.locator(f"option[value='{model}']")).to_have_count(1)


@then('"ASR when Polish is off" 下拉框里的选项是:')
def single_asr_options(world, datatable):
    secondary_url = world.fakes[settings_db.SECONDARY_ASR].url
    expected = [row[0].replace("<副语音识别服务地址>", secondary_url) for row in table_rows(datatable)]
    texts = world.page.locator("#single-asr option").all_inner_texts()
    assert texts == expected
