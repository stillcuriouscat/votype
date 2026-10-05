"""The hotkey when no daemon answers (user decision 2026-10-05, 4b; the old version's toggle_recording).

`votype toggle` with no daemon running: notify "Starting service...", start the daemon (the systemd user
unit for the installed Production root, `votype daemon` otherwise), wait until it answers, then notify
"Service started!" (or "Service failed to start" with the reason). A daemon that runs but does not answer
within 5 s is broken: kill it, start a new one and say why (errors.log).

The daemon really is started (a detached process through `daemon.start_in_background`); only the command
is the test harness's (fake recorder, typer and services) and notifications are recorded instead of shown.
"""

import json
import os
import signal
import sys
import time
from pathlib import Path

import pytest

from tests.thin.conftest import asr_reply, polish_reply
from votype import cli, daemon
from votype.config import PRODUCTION_CONFIG_ROOT, ConfigRoot

REPO_ROOT = Path(__file__).resolve().parents[2]


class RecordingNotifier:
    sent: list = []

    def __init__(self, title: str) -> None:
        self.title = title

    def notify(self, message: str, urgent: bool = False) -> None:
        RecordingNotifier.sent.append({"title": self.title, "message": message, "urgent": urgent})


@pytest.fixture
def notified(monkeypatch) -> list:
    RecordingNotifier.sent = []
    monkeypatch.setattr(cli, "NotifySendNotifier", RecordingNotifier)
    return RecordingNotifier.sent


def processes_using(root: Path) -> list[int]:
    pids = []
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit() and int(entry.name) != os.getpid():
            try:
                cmdline = (entry / "cmdline").read_bytes().decode("utf-8", "replace")
            except OSError:
                continue
            if str(root) in cmdline:
                pids.append(int(entry.name))
    return pids


@pytest.fixture
def root(tmp_path):
    path = tmp_path / "root"
    yield path
    for pid in processes_using(path):  # the started daemon is detached from the test
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


@pytest.fixture
def harness_command(fake_service, tmp_path, monkeypatch):
    """Make `start_command` start the test harness daemon for the root it is given."""
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    services = [fake_service(asr_reply("这是一句足够长需要润色的主识别文本")), fake_service(asr_reply("secondary")),
                fake_service(polish_reply("打好的字。"))]
    commands = []

    def command(config_root: ConfigRoot) -> list[str]:
        argv = [sys.executable, "-m", "tests.thin.daemon_harness", "--root", str(config_root.path),
                "--primary-asr", services[0].base_url, "--secondary-asr", services[1].base_url,
                "--polishing-endpoint", services[2].base_url, "--out-dir", str(out_dir)]
        commands.append(argv)
        return argv

    monkeypatch.setattr(daemon, "start_command", command)
    monkeypatch.chdir(REPO_ROOT)  # the harness is a module of the test tree
    return commands


def test_hotkey_without_daemon_starts_it_and_says_so(root, notified, harness_command, capsys):
    started = time.monotonic()
    exit_code = cli.main(["--root", str(root), "toggle"])
    took = time.monotonic() - started

    assert exit_code == 0, capsys.readouterr()
    assert [n["message"] for n in notified] == [
        "Starting service, please wait...\nRecording unavailable until startup completes",
        "Service started!\nPress the hotkey again to start recording",
    ]
    assert not any(n["urgent"] for n in notified)
    assert notified[0]["title"] == "Votype (dev)"
    assert len(harness_command) == 1
    assert daemon.send_command(root, "status")["status"] == "idle"  # started, not recording yet
    assert took < daemon.DAEMON_START_TIMEOUT_S
    assert cli.main(["--root", str(root), "toggle"]) == 0  # the next press records
    assert daemon.send_command(root, "status")["status"] == "recording"


def test_daemon_that_fails_to_start_is_reported_with_its_output(root, notified, monkeypatch, capsys):
    monkeypatch.setattr(daemon, "start_command", lambda _root: [
        sys.executable, "-c", "import sys; print('votype: cannot open display'); sys.exit(3)"])

    started = time.monotonic()
    exit_code = cli.main(["--root", str(root), "toggle"])
    took = time.monotonic() - started

    assert exit_code == 1
    assert len(notified) == 2, notified
    assert notified[0]["message"].startswith("Starting service, please wait...")
    failure = notified[1]
    assert failure["urgent"]
    assert failure["message"].startswith("Service failed to start")
    assert "code 3" in failure["message"] and str(root / "daemon.log") in failure["message"]
    assert "cannot open display" in (root / "daemon.log").read_text(encoding="utf-8")
    assert failure["message"] in (root / "errors.log").read_text(encoding="utf-8")
    assert took < 5, f"waited {took:.1f}s for a daemon that had already exited"
    assert "failed to start" in capsys.readouterr().err


def test_hung_daemon_is_replaced_and_says_so(root, notified, harness_command, hung_daemon):
    """4b also for a daemon that does not answer within 5 s (user, 2026-10-05: it is broken anyway): it is
    killed and a new one started; the first notification says why, as a failure (errors.log)."""
    hung = hung_daemon(root)

    exit_code = cli.main(["--root", str(root), "toggle"])

    assert exit_code == 0
    assert hung.wait(timeout=5) == -signal.SIGKILL
    assert len(notified) == 2, notified
    first, second = notified
    assert first["urgent"] and "not responding" in first["message"] and "restarting" in first["message"]
    assert first["message"] in (root / "errors.log").read_text(encoding="utf-8")
    assert second["message"] == "Service started!\nPress the hotkey again to start recording"
    assert len(harness_command) == 1
    assert daemon.send_command(root, "status")["status"] == "idle"


def test_installed_production_root_kills_then_restarts_the_unit_of_a_hung_daemon(tmp_path, monkeypatch):
    """A hung daemon may never finish a SIGTERM shutdown (systemd would wait TimeoutStopSec, 90 s): kill
    the unit's processes first, then restart it."""
    monkeypatch.setenv("HOME", str(tmp_path))
    production = ConfigRoot(PRODUCTION_CONFIG_ROOT.expanduser(), installed=True)

    assert daemon.restart_commands(production) == [
        ["systemctl", "--user", "kill", "--signal=SIGKILL", "votype"],
        ["systemctl", "--user", "restart", "votype"],
    ]
    assert daemon.restart_commands(ConfigRoot(tmp_path / "elsewhere", installed=True)) is None


def test_installed_production_root_starts_the_systemd_user_unit(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    production = ConfigRoot(PRODUCTION_CONFIG_ROOT.expanduser(), installed=True)

    assert daemon.start_command(production) == ["systemctl", "--user", "start", "votype"]


@pytest.mark.parametrize("installed", [False, True])
def test_any_other_root_runs_votype_daemon_on_it(tmp_path, monkeypatch, installed):
    monkeypatch.setenv("HOME", str(tmp_path))
    other = ConfigRoot(tmp_path / "elsewhere", installed=installed)

    assert daemon.start_command(other) == [sys.executable, "-m", "votype", "--root", str(other.path), "daemon"]


def test_started_daemon_finds_the_votype_package_from_any_directory(root, tmp_path, monkeypatch):
    """`votype daemon` started by the hotkey runs from wherever the hotkey runs; it must still import votype."""
    monkeypatch.chdir(tmp_path)
    marker = tmp_path / "found.json"
    monkeypatch.setattr(daemon, "start_command", lambda config_root: [
        sys.executable, "-c",
        f"import json, votype; json.dump(votype.__file__, open({str(marker)!r}, 'w')); raise SystemExit(4)"])

    with pytest.raises(daemon.DaemonStartFailed):
        daemon.start_in_background(ConfigRoot(root))

    assert Path(json.loads(marker.read_text())).resolve().parent == (REPO_ROOT / "votype").resolve()
