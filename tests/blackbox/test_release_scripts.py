"""The parts of the release scripts that can run in the sandbox: the desktop gate's private microphone,
process and D-Bus probes (tests/gate/desktop_gate.py), the Candidate E2E's Production snapshot
(tests/e2e/candidate_e2e.py), and the shell functions of scripts/pre-release-check.

The scripts themselves need the gate container, sudo, the host's audio and the real services; they run
only in scripts/pre-release-check. Here their pure logic runs with real tools (PipeWire, pw-record,
dbus-daemon, dpkg-query) wherever the sandbox has them.
"""

import json
import os
import subprocess
import tempfile
import time
import wave
from pathlib import Path

import pytest

from tests import daemon_protocol, settings_db, votype_cmd
from tests.e2e import candidate_e2e
from tests.gate import desktop_gate
from tests.real import services

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_candidate_argv_runs_the_extracted_package():
    assert votype_cmd.candidate_argv("/tmp/c/root", "--root", Path("/r"), "status") == [
        "/tmp/c/root/usr/bin/votype", "--root", "/r", "status"]
    assert votype_cmd.candidate_argv(Path("/"), "toggle") == ["/usr/bin/votype", "toggle"]


# --- the gate's private microphone (a real PipeWire, as in the gate container) -----------------------------

@pytest.fixture
def private_dir(monkeypatch):
    """A short socket directory of this test's own (the gate's is /tmp/gate-mic)."""
    directory = Path(tempfile.mkdtemp(prefix="gm", dir="/tmp"))
    monkeypatch.setattr(desktop_gate, "PRIVATE_AUDIO", directory / "pw")
    monkeypatch.setattr(desktop_gate, "PRIVATE_REMOTE", directory / "pw" / "pipewire-0")
    return directory


def record(audio: desktop_gate.PrivateAudio, out: Path) -> subprocess.Popen:
    """pw-record as votype starts it, connected to the private server through PIPEWIRE_REMOTE (as the drop-in does)."""
    env = {**os.environ, "PIPEWIRE_REMOTE": str(desktop_gate.PRIVATE_REMOTE)}
    env.pop("PIPEWIRE_RUNTIME_DIR", None)
    return subprocess.Popen(["pw-record", "--format=s16", "--rate=16000", "--channels=1", str(out)], env=env,
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)


def stop(recorder: subprocess.Popen) -> tuple[int, str]:
    recorder.terminate()
    _out, err = recorder.communicate(timeout=10)
    return recorder.returncode, err


def samples(path: Path) -> bytes:
    with wave.open(str(path)) as wav:
        return wav.readframes(wav.getnframes())


def test_the_private_microphone_is_the_default_source_and_records_digital_zero(private_dir):
    with desktop_gate.private_pipewire() as audio:
        assert audio.default_source() == desktop_gate.MIC_SOURCE
        assert desktop_gate.PRIVATE_REMOTE.is_socket()
        recorder = record(audio, private_dir / "dead.wav")
        time.sleep(1.5)
        assert desktop_gate.recorder_children(os.getpid()) == [recorder.pid]
        assert desktop_gate.process_env(recorder.pid, "PIPEWIRE_REMOTE") == str(desktop_gate.PRIVATE_REMOTE)
        code, _err = stop(recorder)
    pcm = samples(private_dir / "dead.wav")
    assert code == 1  # votype's normal stop: pw-record exits 1 after SIGTERM
    assert len(pcm) >= 16000 and not any(pcm)  # what the dead-microphone step records
    assert not any(process.poll() is None for process in audio.processes)  # everything stopped


def test_the_fixture_played_into_the_private_microphone_is_recorded(private_dir):
    fixture = services.write_tone_wav(private_dir / "fixture.wav", 1.0, amplitude=8000)
    with desktop_gate.private_pipewire() as audio:
        recorder = record(audio, private_dir / "heard.wav")
        time.sleep(0.5)
        audio.play(fixture)
        time.sleep(0.3)
        stop(recorder)
    assert desktop_gate.pcm_rms(samples(private_dir / "heard.wav")) > 1000


def test_a_recorder_whose_server_stops_exits_with_a_connection_error(private_dir):
    """The fault of the gate's recorder_died step. The exact text there is SERVER_GONE, measured with
    the gate image's pw-record 1.0.5; the sandbox's PipeWire is another version, so only its stable part
    is checked here."""
    with desktop_gate.private_pipewire() as audio:
        recorder = record(audio, private_dir / "died.wav")
        time.sleep(1.0)
        audio.stop_server()
        code = recorder.wait(timeout=10)  # it ends by itself, before any SIGTERM
        err = recorder.stderr.read()
    assert code == 1
    assert "(Broken pipe): connection error" in err, err
    assert desktop_gate.SERVER_GONE.endswith("res:-32 (Broken pipe): connection error")


def test_children_of_lists_only_the_processes_a_parent_started():
    child = subprocess.Popen(["sleep", "30"])
    try:
        assert f"{child.pid} sleep" in desktop_gate.children_of(os.getpid())
        assert desktop_gate.recorder_children(os.getpid()) == []  # sleep is no recorder
        assert desktop_gate.children_of(child.pid) == []
        assert desktop_gate.children_of("") == desktop_gate.children_of("0") == []  # no MainPID
    finally:
        child.kill()
        child.wait()


# --- the gate's D-Bus and settings probes --------------------------------------------------------------

def test_bus_name_pid_names_the_owning_process(real_desktop, monkeypatch):
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", real_desktop.env["DBUS_SESSION_BUS_ADDRESS"])
    dunst = subprocess.run(["pgrep", "-x", "-n", "dunst"], capture_output=True, text=True).stdout.split()

    pid = desktop_gate.bus_name_pid("org.freedesktop.Notifications")

    assert pid in dunst and pid != ""
    assert desktop_gate.bus_name_pid(":1.99999") == ""


def test_tray_items_lists_every_item_whatever_its_path(monkeypatch, tmp_path):
    """gdbus prints the watcher's property as a GVariant: every quoted item counts, not only libayatana's."""
    gdbus = tmp_path / "gdbus-output"
    gdbus.write_text("(<[':1.52/org/ayatana/NotificationItem/votype', ':1.60/StatusNotifierItem']>,)\n")
    monkeypatch.setattr(desktop_gate, "run", lambda *_a, **_k: subprocess.CompletedProcess([], 0, gdbus.read_text(), ""))

    assert desktop_gate.tray_items() == [":1.52/org/ayatana/NotificationItem/votype", ":1.60/StatusNotifierItem"]


def test_the_status_reply_is_read_with_the_socket_protocol(tmp_path, monkeypatch):
    root = tmp_path / "voice-input"
    monkeypatch.setattr(desktop_gate, "PROD_ROOT", root)
    assert desktop_gate.daemon_status_reply() == {}  # no daemon

    reply = {"status": "idle", "systemd_managed": True, "version": "2.0.0"}
    with daemon_protocol.bind_fake_daemon(root, reply, tmp_path / "requests.log") as daemon:
        assert desktop_gate.daemon_status_reply() == reply
        assert [json.loads(line) for line in daemon.requests()] == [{"command": "status"}]


def test_the_primary_asr_service_is_stored_and_put_back(tmp_path, monkeypatch):
    monkeypatch.setattr(desktop_gate, "PROD_ROOT", tmp_path)
    settings_db.write_rows(tmp_path, primary_asr="http://127.0.0.1:8040/v1", polish="on")

    old = desktop_gate.store_primary_asr("http://127.0.0.1:1/v1")
    assert settings_db.read_rows(tmp_path)["primary-asr"] == "http://127.0.0.1:1/v1"
    desktop_gate.store_primary_asr(old)

    assert old == "http://127.0.0.1:8040/v1"
    assert settings_db.read_rows(tmp_path)["primary-asr"] == old
    assert settings_db.read_rows(tmp_path)["polish"] == "on"


def test_the_gate_runs_the_installed_votype():
    assert desktop_gate.candidate_argv(desktop_gate.INSTALLED_ROOT, "status") == ["/usr/bin/votype", "status"]
    assert desktop_gate.PRIVATE_DROPIN.name > "50-gate-host-pipewire.conf"  # sorts after the image's drop-in


# --- the Candidate E2E's Production snapshot ------------------------------------------------------------

def good_snapshot() -> dict:
    return {"daemon_pids": [], "status": "absent",
            "deb_status": [f"root={desktop_gate.PROD_ROOT} socket=@votype-0123456789abcdef", "Daemon: idle"],
            "main_pid": "4242", "cgroup": "votype.service", "settings_sha256": "x", "csv_lines": 10}


def test_a_running_production_passes_the_pre_check():
    assert candidate_e2e.production_problems(good_snapshot()) == []
    older = good_snapshot() | {"deb_status": [f"root={desktop_gate.PROD_ROOT} channel=production socket=@votype-ab"]}
    assert candidate_e2e.production_problems(older) == []  # releases before 2026-10-06


@pytest.mark.parametrize(("change", "problem"), [
    ({"deb_status": "absent"}, "not the Production root"),
    ({"deb_status": ["root=/tmp/x socket=@votype-ab"]}, "not the Production root"),
    ({"main_pid": "0"}, "systemd runs no votype daemon"),
    ({"cgroup": "session-2.scope"}, "not votype.service"),
])
def test_a_production_that_is_not_running_as_installed_stops_the_e2e(change, problem):
    problems = candidate_e2e.production_problems(good_snapshot() | change)

    assert len(problems) == 1 and problem in problems[0]


def test_the_snapshot_records_what_is_missing_instead_of_failing(tmp_path, monkeypatch):
    monkeypatch.setattr(candidate_e2e, "PRODUCTION_ROOT", tmp_path / "voice-input")
    monkeypatch.setattr(candidate_e2e, "LEGACY_LAUNCHER", tmp_path / "no-such-launcher")
    monkeypatch.setattr(candidate_e2e, "INSTALLED_ROOT", tmp_path / "not-installed")

    snapshot = candidate_e2e.production_snapshot()

    assert snapshot["status"] == snapshot["deb_status"] == "absent"
    assert snapshot["settings_sha256"] == snapshot["csv_lines"] == "absent"
    assert snapshot["cgroup"] == "absent" or snapshot["main_pid"] not in ("", "0", "absent")
    assert len(candidate_e2e.production_problems(snapshot)) >= 2


def test_the_snapshot_sees_a_changed_setting_and_a_new_training_row(tmp_path, monkeypatch):
    root = tmp_path / "voice-input"
    monkeypatch.setattr(candidate_e2e, "PRODUCTION_ROOT", root)
    settings_db.write_rows(root, primary_asr="http://127.0.0.1:8040/v1")
    (root / "transcriptions.csv").write_text("header\nrow\n")
    before = candidate_e2e.production_snapshot()

    settings_db.update_rows(root, {"polish": "on"})
    after_setting = candidate_e2e.production_snapshot()
    (root / "transcriptions.csv").write_text("header\nrow\nrow\n")

    assert before["csv_lines"] == 2
    assert after_setting["settings_sha256"] != before["settings_sha256"]
    assert candidate_e2e.production_snapshot()["csv_lines"] == 3


def test_cgroup_leaf_reads_the_last_path_segment():
    own = Path(f"/proc/{os.getpid()}/cgroup").read_text().splitlines()[-1].rsplit("/", 1)[-1]

    assert candidate_e2e.cgroup_leaf(str(os.getpid())) == own
    assert candidate_e2e.cgroup_leaf("0") == candidate_e2e.cgroup_leaf("") == "absent"


SYSTEM_PYTHON = "/usr/bin/python3"  # what the host and the gate container run the scripts with: no pytest


@pytest.mark.parametrize("module", ["tests.gate.desktop_gate", "tests.e2e.candidate_e2e", "tests.real.asr_contract",
                                    "tests.real.long_recordings", "tests.real.polish_contract",
                                    "tests.real.phoneme_polish"])
def test_the_release_scripts_need_only_the_standard_library(module):
    assert subprocess.run([SYSTEM_PYTHON, "-c", "import pytest"], capture_output=True).returncode != 0

    result = subprocess.run([SYSTEM_PYTHON, "-s", "-c", f"import {module}"], cwd=REPO_ROOT, capture_output=True,
                            text=True, timeout=60)

    assert result.returncode == 0, result.stderr
