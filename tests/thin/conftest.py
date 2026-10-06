"""Shared fixtures for the votype package tests.

Run them in the Docker sandbox:

    docker-sandbox/run-tests.sh
"""

import array
import email
import email.policy
import json
import math
import os
import socket
import subprocess
import sys
import threading
import time
import wave
from dataclasses import dataclass, field, replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable

import pytest

from tests.real_session import real_desktop  # noqa: F401 - fixture: a RealSession
from votype import daemon, settings
from votype.config import ConfigRoot

SAMPLE_RATE = 16000
LONG_PRIMARY = "这是一句足够长需要润色的主识别文本"  # 17 characters: polished, not a Short Transcript


@dataclass
class RecordedRequest:
    path: str
    headers: dict
    body: bytes
    method: str = "POST"

    def json(self) -> dict:
        return json.loads(self.body)

    def multipart_fields(self) -> dict:
        """Parse a multipart/form-data body into {name: bytes}."""
        content_type = self.headers["Content-Type"]
        raw = f"Content-Type: {content_type}\r\n\r\n".encode() + self.body
        message = email.message_from_bytes(raw, policy=email.policy.HTTP)
        return {
            part.get_param("name", header="content-disposition"): part.get_payload(decode=True)
            for part in message.iter_parts()
        }


@dataclass
class FakeService:
    """A fake HTTP service on a random local port that records every request."""

    respond: Callable[[RecordedRequest], tuple]
    delay_s: float = 0.0
    requests: list = field(default_factory=list)
    server: ThreadingHTTPServer | None = None

    @property
    def base_url(self) -> str:
        host, port = self.server.server_address
        return f"http://{host}:{port}/v1"


def _make_handler(service: FakeService):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - http.server naming
            self._handle("GET")

        def do_POST(self):  # noqa: N802 - http.server naming
            self._handle("POST")

        def _handle(self, method):
            length = int(self.headers.get("Content-Length", 0))
            request = RecordedRequest(self.path, dict(self.headers), self.rfile.read(length), method)
            service.requests.append(request)
            time.sleep(service.delay_s)
            status, payload = service.respond(request)
            body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    return Handler


@pytest.fixture
def fake_service():
    """Factory: fake_service(respond, delay_s=0) -> running FakeService."""
    started = []

    def start(respond, delay_s=0.0):
        service = FakeService(respond=respond, delay_s=delay_s)
        service.server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(service))
        threading.Thread(target=service.server.serve_forever, args=(0.05,), daemon=True).start()
        started.append(service)
        return service

    yield start
    for service in started:
        service.server.shutdown()
        service.server.server_close()


def asr_reply(text):
    return lambda _request: (200, {"text": text})


def polish_reply(text, finish_reason="stop"):
    choice = {"message": {"role": "assistant", "content": text}, "finish_reason": finish_reason}
    return lambda _request: (200, {"choices": [choice]})


def models_reply(model_ids):
    return lambda _request: (200, {"object": "list", "data": [{"id": m, "object": "model"} for m in model_ids]})


def openai_endpoint(polished_text, model_ids):
    """One fake Polishing endpoint serving both GET /v1/models and POST /v1/chat/completions."""
    models, chat = models_reply(model_ids), polish_reply(polished_text)
    return lambda request: models(request) if request.method == "GET" else chat(request)


def write_wav(path: Path, samples: list[int]) -> Path:
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(SAMPLE_RATE)
        wav.writeframes(array.array("h", samples).tobytes())
    return path


def tone(seconds: float, amplitude: int) -> list[int]:
    count = int(seconds * SAMPLE_RATE)
    return [int(amplitude * math.sin(2 * math.pi * 440 * i / SAMPLE_RATE)) for i in range(count)]


def square(seconds: float, amplitude: int) -> list[int]:
    count = int(seconds * SAMPLE_RATE)
    return [amplitude if (i // 8) % 2 == 0 else -amplitude for i in range(count)]


@pytest.fixture
def recording(tmp_path) -> Path:
    return write_wav(tmp_path / "recording.wav", tone(0.5, 3000))


@pytest.fixture
def api_key_file(tmp_path) -> Path:
    path = tmp_path / "client_api_key"
    path.write_text("test-secret-key\n")
    return path


@pytest.fixture
def config_root(tmp_path) -> Path:
    return tmp_path / "config-root"


@pytest.fixture(autouse=True)
def notifications(monkeypatch) -> list:
    """Replace desktop notifications with a recorder: a list of (summary, body)."""
    sent = []
    monkeypatch.setattr("votype.reporting.notify_send", lambda summary, body: sent.append((summary, body)))
    return sent


@pytest.fixture(autouse=True)
def no_session_bus(monkeypatch):
    """A session bus address nobody listens on: a real notify-send (the CLI's own notifier) fails at once.

    With no address at all, libdbus autolaunches a bus (a dbus-daemon left running when DISPLAY is set)
    and GLib creates $HOME/.cache. Tests that want notifications start a real bus (real_session.py).
    """
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/nonexistent/votype-test-no-session-bus")


@pytest.fixture
def closed_port_url() -> str:
    """Base URL of a local port nobody listens on (connection refused)."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    return f"http://127.0.0.1:{port}/v1"


HUNG_DAEMON_CODE = (
    "import pathlib, sys, time\n"
    "from votype import daemon\n"
    "listener = daemon.bind_socket(pathlib.Path(sys.argv[1]))  # queues connections, never accepts them\n"
    "print('ready', flush=True)\n"
    "time.sleep(300)\n"
)


@pytest.fixture
def hung_daemon():
    """Factory: hung_daemon(root) -> a separate process holding root's daemon socket, never answering.

    Separate on purpose: the hotkey kills a daemon that does not answer, and it must never be the test.
    """
    processes = []

    def start(root: Path) -> subprocess.Popen:
        process = subprocess.Popen([sys.executable, "-c", HUNG_DAEMON_CODE, str(root)],
                                   cwd=Path(__file__).resolve().parents[2], stdout=subprocess.PIPE, text=True)
        processes.append(process)
        assert process.stdout.readline().strip() == "ready"
        return process

    yield start
    for process in processes:
        if process.poll() is None:
            process.kill()
        process.communicate(timeout=10)


@pytest.fixture
def source_daemon():
    """Factory: source_daemon(root) -> `python -m votype --root ROOT daemon --no-tray` run from this checkout
    with the test's environment, once it answers. The real CLI daemon, not the test harness."""
    processes = []
    repo_root = Path(__file__).resolve().parents[2]

    def start(root: Path) -> subprocess.Popen:
        process = subprocess.Popen([sys.executable, "-m", "votype", "--root", str(root), "daemon", "--no-tray"],
                                   cwd=repo_root, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.PIPE, text=True)
        processes.append(process)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            try:
                daemon.send_command(root, "status")
                return process
            except (daemon.DaemonNotRunning, daemon.DaemonNotResponding):
                assert process.poll() is None, process.communicate(timeout=10)[1]
                time.sleep(0.05)
        raise AssertionError(f"the daemon on {root} did not answer within 20 s")

    yield start
    for process in processes:
        if process.poll() is None:
            process.terminate()
        try:
            process.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate(timeout=10)


@pytest.fixture
def systemctl_log(tmp_path, monkeypatch, path_with) -> Path:
    """The fake systemctl first on PATH; returns the file its calls go to."""
    log = tmp_path / "systemctl.jsonl"
    monkeypatch.setenv("VOTYPE_FAKE_SYSTEMCTL_LOG", str(log))
    path_with(Path(__file__).resolve().parent / "fake_bin" / "systemd")
    return log


SYSTEMD_CGROUP = "0::/user.slice/user-1000.slice/user@1000.service/app.slice/votype.service\n"


@pytest.fixture
def systemd_runs(tmp_path, monkeypatch):
    """systemd_runs(pid): from now on votype reads that process's cgroup as the one of votype.service, as
    /proc/<pid>/cgroup shows it for the daemon systemd started (Ubuntu 24.04, cgroup v2). Other processes
    then have no cgroup file, as if they had exited."""
    proc = tmp_path / "proc"
    monkeypatch.setattr(daemon, "PROC_DIR", proc)

    def mark(pid: int) -> None:
        (proc / str(pid)).mkdir(parents=True)
        (proc / str(pid) / "cgroup").write_text(SYSTEMD_CGROUP)

    return mark


@pytest.fixture
def path_with(tmp_path, monkeypatch):
    """Factory: path_with(*dirs) sets PATH to exactly those dirs plus one holding only `python3`.

    The stand-in executables in tests/thin/fake_bin start with `#!/usr/bin/env python3`; putting the
    interpreter's own directory on PATH instead could bring in real tools (on a host /usr/bin also
    holds pw-record and systemctl).
    """
    python_bin = tmp_path / "python-bin"
    python_bin.mkdir()
    (python_bin / "python3").symlink_to(sys.executable)

    def use(*dirs):
        monkeypatch.setenv("PATH", os.pathsep.join(str(d) for d in (*dirs, python_bin)))

    return use


def all_on(primary: str, secondary: str, polishing: str, api_key_file, model: str = "test-model",
           **fields) -> settings.Settings:
    """Settings with the primary, the secondary and the Polishing endpoint on (Phoneme service off)."""
    return replace(settings.Settings(
        primary_asr=primary, secondary_asr=secondary, secondary_asr_on=True,
        polishing_endpoint=polishing, polish_enabled=True, polishing_model=model,
        api_key_file=str(api_key_file),
    ), **fields)


def store(root, current: settings.Settings) -> settings.Settings:
    """Store Settings directly, skipping the service checks (tests set up their fakes this way)."""
    return settings.save(root if isinstance(root, ConfigRoot) else ConfigRoot(Path(root)), current)


def store_services(root, primary: str, secondary: str, polishing: str, api_key_file,
                   model: str = "test-model") -> settings.Settings:
    """Store the three services as on (what a test passes as flags), keeping a Polish switch and a single
    ASR the test stored before."""
    root = root if isinstance(root, ConfigRoot) else ConfigRoot(Path(root))
    before = settings.load(root)
    keep = {} if before is None else {"polish_enabled": before.polish_enabled, "single_asr": before.single_asr}
    return store(root, all_on(primary, secondary, polishing, api_key_file, model, **keep))
