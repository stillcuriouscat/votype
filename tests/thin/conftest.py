"""Shared fixtures for the votype package tests.

Run them in the Docker sandbox:

    docker-sandbox/run-tests.sh
"""

import array
import math
import os
import subprocess
import sys
import time
import wave
from dataclasses import replace
from pathlib import Path

import pytest

from tests.fake_http import (  # noqa: F401 - re-exported: fixtures and helpers the tests import from here
    FakeService,
    RecordedRequest,
    asr_reply,
    closed_port_url,
    fake_service,
    held_service,
    models_reply,
    openai_endpoint,
    polish_reply,
)
from tests import votype_cmd
from tests.real_session import real_desktop  # noqa: F401 - fixture: a RealSession
from votype import daemon, settings
from votype.config import ConfigRoot

SAMPLE_RATE = 16000
LONG_PRIMARY = "这是一句足够长需要润色的主识别文本"  # 17 characters: polished, not a Short Transcript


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


@pytest.fixture(scope="session", autouse=True)
def votype_starts():
    """The votype under test runs at all: `votype --version` exits 0. Without this, a check that votype
    failed ("exit code != 0") would pass when it cannot even start."""
    result = votype_cmd.run("--version")
    assert result.returncode == 0 and result.stdout.startswith("votype "), (result.stdout, result.stderr)


@pytest.fixture(autouse=True)
def no_session_bus(monkeypatch):
    """A session bus address nobody listens on: a real notify-send (the CLI's own notifier) fails at once.

    With no address at all, libdbus autolaunches a bus (a dbus-daemon left running when DISPLAY is set)
    and GLib creates $HOME/.cache. Tests that want notifications start a real bus (real_session.py).
    """
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/nonexistent/votype-test-no-session-bus")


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
