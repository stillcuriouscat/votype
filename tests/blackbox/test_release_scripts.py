"""The parts of the release scripts that can run in the sandbox: the desktop gate's private microphone,
recorder-failure message, tray, process and D-Bus probes (tests/gate/desktop_gate.py), the Candidate E2E's
Production snapshot (tests/e2e/candidate_e2e.py), and the shell functions of scripts/pre-release-check.

The scripts themselves need the gate container, sudo, the host's audio and the real services; they run
only in scripts/pre-release-check. Here their logic runs with real tools wherever the sandbox has them:
PipeWire, pw-record, the real votype daemon (with its libayatana tray), dbus-daemon, gdbus, dpkg-deb and
dpkg-query. The gate image has PipeWire 1.0.5, the sandbox 1.4.2: the recorder-failure text is checked
here for the sandbox's version (desktop_gate.SERVER_GONE holds both).
"""

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import wave
from pathlib import Path

import pytest

from tests import blackbox_daemon, daemon_protocol, settings_db, votype_cmd
from tests.e2e import candidate_e2e
from tests.fake_http import asr_reply
from tests.gate import desktop_gate
from tests.real import services
from tests.virtual_microphone import recorded_samples

REPO_ROOT = Path(__file__).resolve().parents[2]
PRE_RELEASE_CHECK = REPO_ROOT / "scripts" / "pre-release-check"
LIFECYCLE = REPO_ROOT / "scripts" / "verify-deb-lifecycle.sh"
SYSTEM_PYTHON = "/usr/bin/python3"  # what the host and the gate container run the scripts with: no pytest
MIC_DELAY_S = 1.5  # a slow microphone delivers the sound this late: longer than the tone, as under heavy load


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
    yield directory
    shutil.rmtree(directory, ignore_errors=True)


def record(out: Path) -> subprocess.Popen:
    """pw-record with votype's argv, connected to the private server through PIPEWIRE_REMOTE (as the drop-in does)."""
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


def wait_until_it_records(path: Path) -> None:
    """Until the recorder writing `path` streams from the microphone (before anything is played into it)."""
    blackbox_daemon.wait_until(lambda: recorded_samples(path)[0], 10, f"{path.name} gets samples")


def test_the_private_microphone_is_the_default_source_and_records_digital_zero(private_dir):
    with desktop_gate.private_pipewire() as audio:
        assert audio.default_source() == desktop_gate.MIC_SOURCE
        assert desktop_gate.PRIVATE_REMOTE.is_socket()
        recorder = record(private_dir / "dead.wav")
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
        recorder = record(private_dir / "heard.wav")
        wait_until_it_records(private_dir / "heard.wav")
        audio.play(fixture, into=private_dir / "heard.wav")
        stop(recorder)
    assert desktop_gate.pcm_rms(samples(private_dir / "heard.wav")) > 1000


def test_a_recorder_whose_server_stops_prints_the_measured_text(private_dir):
    """The fault of the gate's recorder_died step, as it does it: a tone, then the server stops."""
    tone = desktop_gate.write_tone(private_dir / "tone.wav")
    with desktop_gate.private_pipewire() as audio:
        recorder = record(private_dir / "died.wav")
        wait_until_it_records(private_dir / "died.wav")
        audio.play(tone, into=private_dir / "died.wav")
        audio.stop_server()
        code = recorder.wait(timeout=10)  # it ends by itself, before any SIGTERM
        err = recorder.stderr.read()
    version = desktop_gate.pipewire_version()

    assert code == 1
    assert version in desktop_gate.SERVER_GONE, f"pw-record links libpipewire {version!r}: measure SERVER_GONE"
    assert re.fullmatch(desktop_gate.SERVER_GONE[version], err.strip()), err
    assert any(samples(private_dir / "died.wav"))  # the Recording holds the tone


def test_play_returns_once_the_recording_holds_all_of_the_tone(private_dir):
    """Regression (bd voice_input-0vp, 2026-10-08): PrivateAudio.play() returned when pw-play ended. A microphone
    that delivers late, as under load, had not delivered the tone then, so a recorder stopped at once held none
    of it (the race RealSession.play() had: flaky test_kitty_chunks, 2026-10-07)."""
    tone = desktop_gate.write_tone(private_dir / "tone.wav", 0.5)
    with desktop_gate.private_pipewire(mic_delay_s=MIC_DELAY_S) as audio:
        recorder = record(private_dir / "heard.wav")
        wait_until_it_records(private_dir / "heard.wav")
        audio.play(tone, into=private_dir / "heard.wav")
        stop(recorder)
    recorded, _rate = recorded_samples(private_dir / "heard.wav")

    loud = [i for i, sample in enumerate(recorded) if abs(sample) >= 750]  # a quarter of write_tone's amplitude
    assert loud, "the recording holds none of the tone"
    assert loud[-1] - loud[0] >= 0.5 * desktop_gate.CAPTURE_RATE - 40, (loud[0], loud[-1], len(recorded))  # all of it


def daemon_whose_recorder_dies(real_desktop, daemons, root: Path, tone: Path, mic_delay_s: float = 0.0):
    """The gate's recorder_died step on the real daemon, pointed at the private PipeWire like the gate's drop-in
    does: a Recording, the tone into the microphone, the server stops, `votype stop`; returns the daemon (idle)."""
    with desktop_gate.private_pipewire(mic_delay_s=mic_delay_s) as audio:
        daemon = daemons(root, env={**real_desktop.env, "PIPEWIRE_REMOTE": str(desktop_gate.PRIVATE_REMOTE)})
        assert daemon.votype("start").returncode == 0
        [recorder] = daemon.recorder_pids()
        assert desktop_gate.process_env(recorder, "PIPEWIRE_REMOTE") == str(desktop_gate.PRIVATE_REMOTE)
        audio.play_to_recorder(tone, recorder)  # as the gate's step does
        audio.stop_server()
        blackbox_daemon.wait_until(lambda: not desktop_gate.running(recorder), 10, "the recorder exits")
        daemon.votype("stop")
        daemon.wait_status("idle", timeout_s=30)
    return daemon


def test_the_daemon_reports_its_recorder_dying_with_the_gate_message(private_dir, real_desktop, daemons,
                                                                     fake_service, tmp_path):
    """The gate's recorder_died step end to end: the real daemon, pointed at the private PipeWire like the
    gate's drop-in does, reports exactly interrupted_message(SERVER_GONE[version]) and processes the
    Recording (decision 8a)."""
    root = tmp_path / "root"
    settings_db.write_rows(root, primary_asr=fake_service(asr_reply("录到的内容")).base_url, polish=settings_db.OFF)
    tone = desktop_gate.write_tone(private_dir / "tone.wav")
    reason = desktop_gate.SERVER_GONE[desktop_gate.pipewire_version()]
    daemon = daemon_whose_recorder_dies(real_desktop, daemons, root, tone)
    rows = services.csv_rows(root)

    assert desktop_gate.interrupted_message(reason).search(daemon.errors_log()), daemon.errors_log()
    assert len(rows) == 1 and rows[0]["failed_step"] != "no_signal"
    assert [n.app_name for n in real_desktop.notifications() if re.search(reason, n.body)] == ["Votype"]


def test_the_recorder_died_step_records_the_tone_when_the_microphone_is_slow(private_dir, real_desktop, daemons,
                                                                            fake_service, tmp_path):
    """Regression (bd voice_input-0vp): the same with a microphone that delivers late. PrivateAudio.play()
    returned before the tone was in the Recording and the server stopped then, so the Recording held no sound
    ("no_signal") instead of the tone that the step plays."""
    root = tmp_path / "root"
    settings_db.write_rows(root, primary_asr=fake_service(asr_reply("录到的内容")).base_url, polish=settings_db.OFF)
    tone = desktop_gate.write_tone(private_dir / "tone.wav")
    daemon = daemon_whose_recorder_dies(real_desktop, daemons, root, tone, mic_delay_s=MIC_DELAY_S)
    rows = services.csv_rows(root)

    assert "Recording interrupted" in daemon.errors_log(), daemon.errors_log()
    assert len(rows) == 1 and rows[0]["failed_step"] != "no_signal", rows


def test_the_interrupted_message_matches_only_the_whole_measured_text():
    message = desktop_gate.interrupted_message(desktop_gate.SERVER_GONE["1.0.5"])
    measured = "remote error: id=0 seq:42 res:-32 (Broken pipe): connection error"

    assert message.search(f"10:00 Recording interrupted: pw-record stopped while recording (exit code 1): {measured}. "
                          "Typing what was recorded.\n")
    for other in (measured.replace("seq:42", "seq:37"), "fake recorder: device disappeared"):
        assert not message.search(f"Recording interrupted: pw-record stopped while recording (exit code 1): {other}. "
                                  "Typing what was recorded.")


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


# --- the gate's tray, D-Bus and settings probes ------------------------------------------------------------

def session_process(session, argv: list[str]) -> subprocess.Popen:
    [process] = [p for p in session.processes if p.args == argv]
    return process


def test_bus_name_pid_names_the_owning_process(real_desktop, monkeypatch):
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", real_desktop.env["DBUS_SESSION_BUS_ADDRESS"])

    pid = desktop_gate.bus_name_pid("org.freedesktop.Notifications")

    assert pid == str(session_process(real_desktop, ["dunst"]).pid)
    assert desktop_gate.bus_name_pid(":1.99999") == ""


@pytest.fixture
def tray_session(real_desktop, monkeypatch):
    """The RealSession with a StatusNotifierWatcher (tests/sni_watcher.py), as GNOME Shell serves it."""
    watcher = real_desktop.start([SYSTEM_PYTHON, "-s", "-m", "tests.sni_watcher"], cwd=REPO_ROOT,
                                 stdout=subprocess.PIPE, text=True)
    assert watcher.stdout.readline().strip() == "ready"
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", real_desktop.env["DBUS_SESSION_BUS_ADDRESS"])
    return real_desktop


def test_the_tray_check_finds_exactly_the_running_daemons_item(tray_session, daemons, tmp_path):
    first = daemons(tmp_path / "first", env=tray_session.env, tray=True)

    blackbox_daemon.wait_until(lambda: len(desktop_gate.votype_tray_items()) == 1, 15, "one Votype item")
    [(item, texts)] = desktop_gate.votype_tray_items().items()
    assert texts["Title"] == desktop_gate.TRAY_TITLE and texts["IconName"] in desktop_gate.TRAY_ICONS
    assert desktop_gate.bus_name_pid(desktop_gate.tray_item_address(item)[0]) == str(first.pid)
    assert desktop_gate.tray_items() == [item]

    second = daemons(tmp_path / "second", env=tray_session.env, tray=True)  # a second item fails the check
    blackbox_daemon.wait_until(lambda: len(desktop_gate.votype_tray_items()) == 2, 15, "two Votype items")
    assert second.stop() == 0
    blackbox_daemon.wait_until(lambda: len(desktop_gate.votype_tray_items()) == 1, 15, "the stopped one gone")
    assert list(desktop_gate.votype_tray_items()) == [item]


def test_an_item_counts_as_votype_by_its_title_or_icon_or_when_it_does_not_answer():
    assert desktop_gate.is_votype_item({"Title": "Votype", "IconName": "mic-idle"})
    assert desktop_gate.is_votype_item({"Title": "", "IconName": "mic-recording"})  # another build's title
    assert desktop_gate.is_votype_item({})  # gone, or left behind: it may be ours
    assert not desktop_gate.is_votype_item({"Title": "Other", "IconName": "other-app"})
    assert desktop_gate.tray_item_address(":1.52/org/ayatana/NotificationItem/votype_production") == (
        ":1.52", "/org/ayatana/NotificationItem/votype_production")
    assert desktop_gate.tray_item_address("org.kde.StatusNotifierItem-7-1") == (
        "org.kde.StatusNotifierItem-7-1", "/StatusNotifierItem")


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
    ({"main_pid": "absent"}, "systemd runs no votype daemon"),
    ({"cgroup": "session-2.scope"}, "not votype.service"),
])
def test_a_production_that_is_not_running_as_installed_stops_the_e2e(change, problem):
    problems = candidate_e2e.production_problems(good_snapshot() | change)

    assert len(problems) == 1 and problem in problems[0]


@pytest.mark.alone  # daemon_pids is a pgrep over every process: another test's pgrep for it would count
def test_the_snapshot_records_what_is_missing_instead_of_failing(tmp_path, monkeypatch):
    tools = tmp_path / "bin"  # pgrep only: no systemctl, no votype
    tools.mkdir()
    (tools / "pgrep").symlink_to(shutil.which("pgrep"))
    monkeypatch.setenv("PATH", str(tools))
    monkeypatch.setattr(candidate_e2e, "PRODUCTION_ROOT", tmp_path / "voice-input")
    monkeypatch.setattr(candidate_e2e, "LEGACY_LAUNCHER", tmp_path / "no-such-launcher")
    monkeypatch.setattr(candidate_e2e, "INSTALLED_ROOT", tmp_path / "not-installed")

    snapshot = candidate_e2e.production_snapshot()

    assert snapshot == {"daemon_pids": [], "status": "absent", "deb_status": "absent", "main_pid": "absent",
                        "cgroup": "absent", "settings_sha256": "absent", "csv_lines": "absent"}
    assert len(candidate_e2e.production_problems(snapshot)) == 3


@pytest.mark.alone  # as above: the snapshots must differ only by what the test changes
def test_the_snapshot_sees_a_changed_setting_and_a_new_training_row(tmp_path, monkeypatch):
    root = tmp_path / "voice-input"
    monkeypatch.setattr(candidate_e2e, "PRODUCTION_ROOT", root)
    settings_db.write_rows(root, primary_asr="http://127.0.0.1:8040/v1")
    (root / "transcriptions.csv").write_text("header\nrow\n")
    before = candidate_e2e.production_snapshot()

    settings_db.update_rows(root, {"polish": "on"})
    after_setting = candidate_e2e.production_snapshot()
    (root / "transcriptions.csv").write_text("header\nrow\nrow\n")
    after_row = candidate_e2e.production_snapshot()

    assert before["csv_lines"] == 2 and after_row["csv_lines"] == 3
    assert after_setting["settings_sha256"] != before["settings_sha256"]
    assert before != after_setting != after_row  # production_untouched compares whole snapshots


def test_cgroup_leaf_reads_the_last_path_segment():
    own = Path(f"/proc/{os.getpid()}/cgroup").read_text().splitlines()[-1].rsplit("/", 1)[-1]

    assert candidate_e2e.cgroup_leaf(str(os.getpid())) == own
    assert candidate_e2e.cgroup_leaf("0") == candidate_e2e.cgroup_leaf("") == "absent"


# --- scripts/pre-release-check and scripts/verify-deb-lifecycle.sh --------------------------------------

def pre_release(script: str, env: dict | None = None, *args: str) -> subprocess.CompletedProcess:
    """SCRIPT (with ARGS as $1...) run in bash after sourcing scripts/pre-release-check, which then only
    defines its functions."""
    return subprocess.run(["bash", "-c", f'source "$PRE_RELEASE_CHECK"; {script}', "bash", *args],
                          capture_output=True, text=True, timeout=60,
                          env={**os.environ, "PRE_RELEASE_CHECK": str(PRE_RELEASE_CHECK), **(env or {})})


def build_deb(directory: Path, version: str, arch: str) -> Path:
    """A tiny .deb named votype with an executable /usr/bin/votype (dpkg-deb --build)."""
    tree = directory / f"tree-{arch}"
    (tree / "DEBIAN").mkdir(parents=True)
    (tree / "DEBIAN" / "control").write_text(
        f"Package: votype\nVersion: {version}\nArchitecture: {arch}\nMaintainer: Test <t@example.org>\n"
        "Description: test package\n")
    launcher = tree / "usr" / "bin" / "votype"
    launcher.parent.mkdir(parents=True)
    launcher.write_text("#!/bin/sh\necho votype\n")
    launcher.chmod(0o755)
    deb = directory / f"votype_{version}_{arch}.deb"
    subprocess.run(["dpkg-deb", "--build", "--root-owner-group", str(tree), str(deb)], check=True,
                   capture_output=True)
    return deb


def test_run_as_a_command_the_check_still_runs_main():
    helped = subprocess.run(["bash", str(PRE_RELEASE_CHECK), "--help"], capture_output=True, text=True, timeout=30)
    bare = subprocess.run(["bash", str(PRE_RELEASE_CHECK)], capture_output=True, text=True, timeout=30)

    assert helped.returncode == 0 and "Usage: scripts/pre-release-check DEB" in helped.stdout
    assert bare.returncode == 1 and "usage: scripts/pre-release-check DEB" in bare.stderr


def test_the_release_scripts_are_valid_bash():
    assert subprocess.run(["bash", "-n", str(PRE_RELEASE_CHECK)], capture_output=True).returncode == 0
    text = LIFECYCLE.read_text(encoding="utf-8")
    container_script = text[text.index("bash -euo pipefail -c '") + len("bash -euo pipefail -c '"):text.rindex("'")]
    assert "'" not in container_script  # it is one single-quoted argument
    for script in (text, container_script):
        assert subprocess.run(["bash", "-n"], input=script, capture_output=True, text=True).returncode == 0


@pytest.mark.parametrize(("tracked", "paths"), [
    ("votype/cli.py\npackaging/control.in\ntests/test_x.py\n", []),  # the Python build: nothing added
    ("Cargo.toml\nCargo.lock\nsrc/main.rs\nsrc/tray/mod.rs\ncrates/core/src/lib.rs\nbuild.rs\ntests/cli.rs\n"
     "docs/x.md\n", ["Cargo.lock", "Cargo.toml", "build.rs", "crates", "src"]),
])
def test_a_rust_builds_sources_are_gated_and_packaged(tracked, paths):
    result = pre_release('printf "%s" "$1" | rust_source_paths', None, tracked)

    assert result.returncode == 0, result.stderr
    assert sorted(result.stdout.splitlines()) == paths


@pytest.mark.parametrize("arch", ["all", "amd64"])
def test_the_production_deb_is_named_with_the_installed_architecture(tmp_path, arch):
    admin = tmp_path / "dpkg"
    admin.mkdir()
    (admin / "status").write_text(
        "Package: votype\nStatus: install ok installed\nPriority: optional\nSection: sound\n"
        f"Maintainer: Test <t@example.org>\nArchitecture: {arch}\nVersion: 2.0.0~git20261006062204.35dcec7\n"
        "Description: test package\n\n")

    result = pre_release("production_deb", {"DPKG_ADMINDIR": str(admin), "VOTYPE_RELEASES_DIR": str(tmp_path)})

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == f"{tmp_path}/votype_2.0.0~git20261006062204.35dcec7_{arch}.deb"


def test_without_an_installed_votype_the_production_deb_must_be_given(tmp_path):
    admin = tmp_path / "dpkg"
    admin.mkdir()
    (admin / "status").write_text("")

    result = pre_release("production_deb", {"DPKG_ADMINDIR": str(admin)})

    assert result.returncode != 0 and "set VOTYPE_PRODUCTION_DEB" in result.stderr


@pytest.mark.parametrize(("arch", "sandbox_runs"), [("all", "the checkout"), ("amd64", "the candidate")])
def test_the_candidate_is_extracted_and_the_sandbox_runs_the_right_votype(tmp_path, arch, sandbox_runs):
    deb = build_deb(tmp_path, "2.0.0~git20261007120000.abcdef0", arch)
    out = tmp_path / "candidate"
    (out / "stale").mkdir(parents=True)  # an earlier extraction is replaced

    extracted = pre_release(f'extract_candidate "{deb}" "{out}"')
    votype = extracted.stdout.strip()
    chosen = pre_release(f'sandbox_votype_file "{deb}" "{votype}"').stdout.strip()

    assert extracted.returncode == 0, extracted.stderr
    assert votype == f"{out}/usr/bin/votype" and not (out / "stale").exists()
    assert Path(votype).read_text() == "#!/bin/sh\necho votype\n" and Path(votype).stat().st_mode & 0o777 == 0o755
    assert chosen == ("" if sandbox_runs == "the checkout" else votype)


@pytest.mark.parametrize(("arch", "options"), [("all", []), ("amd64", ["--rust-binary", "/c/usr/bin/votype"])])
def test_the_lifecycle_builds_its_debs_like_the_candidate(tmp_path, arch, options):
    """Step 8 builds two .debs of its own: Python ones for a Python Candidate, and for a compiled Candidate
    Rust ones around the Candidate's own binary (scripts/build-deb.sh --rust-binary)."""
    deb = build_deb(tmp_path, "2.0.0~git20261007120000.abcdef0", arch)

    result = pre_release(f'lifecycle_build_options "{deb}" /c/usr/bin/votype')

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == options


def test_the_release_scripts_need_only_the_standard_library():
    assert subprocess.run([SYSTEM_PYTHON, "-c", "import pytest"], capture_output=True).returncode != 0
    modules = ["tests.gate.desktop_gate", "tests.e2e.candidate_e2e", "tests.real.asr_contract",
               "tests.real.long_recordings", "tests.real.polish_contract", "tests.real.phoneme_polish"]

    for module in modules:
        result = subprocess.run([SYSTEM_PYTHON, "-s", "-c", f"import {module}"], cwd=REPO_ROOT, capture_output=True,
                                text=True, timeout=60)
        assert result.returncode == 0, f"{module}: {result.stderr}"
