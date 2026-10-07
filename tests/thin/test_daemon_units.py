"""The daemon's building blocks, seen from outside: socket naming, single instance, retention, the recorder.

The real `votype daemon` runs as a process; a test that records runs it in a RealSession with the real
pw-record (or arecord) and PipeWire (tests/session_daemon.py).

Four tests below still call votype's code in-process and stay as they are for now (2026-10-07):
test_a_daemon_on_any_root_is_named_plain_votype, test_status_reply_says_whether_systemd_runs_the_daemon and
test_systemd_runs_the_process_in_the_units_cgroup have no approved black-box form yet (they came after the
mapping), and test_status_reply_rejects_other_users needs a client of another user (the systemd test
environment that is being built).
"""

import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from tests import daemon_protocol, votype_cmd
from tests.blackbox_daemon import daemons  # noqa: F401 - fixture
from tests.session_daemon import (  # noqa: F401 - dictation and fixture_wav are fixtures
    CAP_BYTES,
    GIB,
    POLISHED,
    STATUS_LINE,
    dictation,
    fail_recorder_as_it_is_stopped,
    fixture_wav,
    path_without,
    proc_stat,
    read_jsonl,
    recording_path,
    sparse_recording,
    wait_gone,
)
from tests.real_session import wait_for
from tests.transcribe_run import csv_records
from tests.votype_cmd import ExitTrace, Fault
from votype import daemon, desktop

FAKE_BIN = Path(__file__).resolve().parent / "fake_bin"
WAV_HEADER_BYTES = 44


# --- socket name ------------------------------------------------------------------

def test_socket_name_is_abstract_and_hashed(daemons, tmp_path):  # noqa: F811 - pytest fixture
    root = tmp_path / "root"
    daemons(root)
    name = daemon_protocol.socket_name(root)  # "\0votype-" + sha256(realpath(root))[:16]

    assert name.startswith("\0votype-")
    suffix = name.removeprefix("\0votype-")
    assert len(suffix) == 16
    int(suffix, 16)
    assert daemon_protocol.send(root, "status")["root"] == str(root)  # the daemon listens on exactly this name
    status = votype_cmd.run("--root", root, "status")
    assert status.stdout.splitlines()[0] == f"root={root} socket=@votype-{suffix}"


def test_socket_name_follows_realpath(daemons, tmp_path):  # noqa: F811 - pytest fixture
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    daemons(real)

    through_link = votype_cmd.run("--root", link, "status")
    second = votype_cmd.run("--root", link, "daemon", "--no-tray")
    other = votype_cmd.run("--root", tmp_path / "other", "status")

    assert through_link.returncode == 0 and "Daemon: idle" in through_link.stdout, through_link
    assert second.returncode == 1 and "already running" in second.stderr, second
    assert other.returncode == 1 and "Daemon: not running" in other.stdout, other


def test_production_and_test_roots_never_share_a_socket(daemons, tmp_path):  # noqa: F811 - pytest fixture
    """A Production daemon holds the default root's socket; a daemon on a test root starts beside it and the
    CLI on the test root reaches the test daemon."""
    home = tmp_path / "home"
    home.mkdir()
    env = {**os.environ, "HOME": str(home)}
    root = tmp_path / "dev-root"
    production = home / ".config" / "voice-input"
    with daemon_protocol.bind_fake_daemon(production, {"ok": True, "status": "idle", "root": "FAKE-PRODUCTION"},
                                          tmp_path / "production-requests.log") as fake_production:
        dev = daemons(root, env=env)  # "already running" would fail its start

        assert daemon_protocol.send(root, "status")["root"] == str(root)
        assert votype_cmd.run("--root", root, "status", env=env).returncode == 0
        assert daemon_protocol.socket_in_use(production)  # both sockets exist at once
        assert dev.running()
        assert fake_production.requests() == []  # nothing on the test root reached Production


def test_bind_twice_raises_already_running(daemons, tmp_path):  # noqa: F811 - pytest fixture
    root = tmp_path / "root"
    first = daemons(root)

    second = votype_cmd.run("--root", root, "daemon", "--no-tray")

    assert second.returncode == 1 and "already running" in second.stderr, second
    assert first.stop() == 0
    assert daemons(root).running()  # released when the first one exited


def test_send_command_without_daemon_raises(tmp_path):
    result = votype_cmd.run("--root", tmp_path / "root", "stop")  # stop never starts a daemon

    assert result.returncode == 1
    assert "not running" in result.stderr


@pytest.fixture
def source_daemon():
    """Factory: source_daemon(root) -> `python -m votype --root ROOT daemon --no-tray` run from this checkout
    with the test's environment, once it answers. The real CLI daemon, not the test harness."""
    processes = []

    def start(root: Path) -> subprocess.Popen:
        process = subprocess.Popen([sys.executable, "-m", "votype", "--root", str(root), "daemon", "--no-tray"],
                                   cwd=votype_cmd.REPO_ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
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


# --- one way to run (user decision 2026-10-06) ---------------------------------------

def test_a_daemon_on_any_root_is_named_plain_votype(source_daemon, path_with, tmp_path, monkeypatch):
    """One name everywhere: a daemon run from the source checkout on a root of its own names itself "Votype"
    in its notifications, exactly as the installed package on its default root always did."""
    log = tmp_path / "notify.jsonl"
    monkeypatch.setenv("VOTYPE_FAKE_NOTIFY_LOG", str(log))
    path_with(FAKE_BIN / "notify")
    root = tmp_path / "any-root"
    source_daemon(root)

    reply = daemon.send_command(root, "toggle")  # not set up: one notification, no Recording

    assert not reply["ok"]
    assert [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] == [
        ["-a", "Votype", "-u", "critical", "-t", str(desktop.NOTIFY_EXPIRE_MS), "Votype", reply["message"]]]


def test_status_reply_says_whether_systemd_runs_the_daemon(source_daemon, tmp_path):
    """The daemon reports whether it runs as the systemd user unit; it has no channel any more."""
    root = tmp_path / "by-hand"
    source_daemon(root)

    reply = daemon.send_command(root, "status")

    assert reply["systemd_managed"] is False  # started by hand, not by systemd
    assert "channel" not in reply


@pytest.mark.parametrize("cgroup, managed", [
    ("0::/user.slice/user-1003.slice/user@1003.service/app.slice/votype.service\n", True),
    ("0::/user.slice/user-1003.slice/user@1003.service/app.slice/kitty-8887-0.scope\n", False),
    ("0::/user.slice/user-1003.slice/user@1003.service/app.slice/votype-old.service\n", False),
    ("12:pids:/user.slice\n1:name=systemd:/user.slice/user-1000.slice/user@1000.service/votype.service\n"
     "0::/user.slice/user-1000.slice/user@1000.service/votype.service\n", True),
    ("0::/\n", False),
], ids=["v2-unit", "v2-terminal-scope", "v2-other-unit", "v1-hybrid-unit", "container-root"])
def test_systemd_runs_the_process_in_the_units_cgroup(tmp_path, monkeypatch, cgroup, managed):
    """The cgroup is where systemd keeps a unit's processes (`systemctl status PID` reads it too); an
    environment variable such as INVOCATION_ID is inherited by anything started from the unit's children."""
    monkeypatch.setattr(daemon, "PROC_DIR", tmp_path)
    (tmp_path / "4242").mkdir()
    (tmp_path / "4242" / "cgroup").write_text(cgroup)

    assert daemon.managed_by_systemd(4242) is managed
    assert daemon.managed_by_systemd(4243) is False  # no such process


# --- recordings -------------------------------------------------------------------

def test_new_recording_path_is_timestamped_and_unique(dictation):
    """Recordings are named recording_<time>.wav in the config root; a name already taken (a Recording of the
    same second) is never overwritten. Here every name of the next seconds is taken before the hotkey."""
    app = dictation()
    now = datetime.now()
    taken = {}
    for second in range(6):
        path = app.root / f"recording_{now + timedelta(seconds=second):%Y%m%d_%H%M%S}.wav"
        path.write_bytes(f"prebuilt {second}".encode())
        taken[path] = path.read_bytes()

    app.toggle_round()
    [first] = set(app.recordings()) - set(taken)
    app.toggle_round()
    [second] = set(app.recordings()) - set(taken) - {first}

    for new in (first, second):
        assert new.parent == app.root and new.name.startswith("recording_") and new.suffix == ".wav"
    assert first != second
    assert re.fullmatch(r"recording_\d{8}_\d{6}_\d+\.wav", first.name), first.name  # the same-second path
    assert first.with_name(first.name.rsplit("_", 1)[0] + ".wav") in taken
    assert {path: path.read_bytes() for path in taken} == taken  # none overwritten
    assert [Path(row["audio_path"]) for row in csv_records(app.root)] == [first.resolve(), second.resolve()]


def hold_until_resized(app, resize) -> Path:
    """One Recording whose primary ASR request is held: once the recorder has stopped (the new Recording file
    is complete), resize(new) adjusts the old Recordings; then the request is answered and retention runs
    when the daemon turns idle. Returns the new Recording."""
    before = set(app.recordings())
    app.primary.gate.clear()  # hold this Recording's request
    assert app.send("toggle")["ok"]
    app.play()
    assert app.send("toggle")["ok"]
    assert app.status() == "processing"
    [new] = set(app.recordings()) - before
    resize(new)
    app.primary.release()
    app.wait_idle()
    return new


def resize(path: Path, size: int, mtime: int) -> None:
    os.truncate(path, size)
    os.utime(path, (mtime, mtime))


def test_retention_keeps_everything_under_cap(dictation, tmp_path):
    """Up to the cap nothing is deleted: after the first Recording the total is exactly 10 GiB and all stay;
    the second goes over by one oldest Recording, and only that one goes."""
    root = tmp_path / "root"
    root.mkdir()
    oldest = root / "recording_20200101_000000.wav"
    oldest.write_bytes(b"\1" * 16044)
    os.utime(oldest, (1000, 1000))
    big = sparse_recording(root / "recording_20200102_000000.wav", 0, 2000)
    app = dictation(root=root, held_primary=True)
    sizes = {}

    def at_cap(new: Path) -> None:  # oldest + big + new == the cap
        sizes[new] = new.stat().st_size
        resize(big, CAP_BYTES - oldest.stat().st_size - sizes[new], 2000)

    def one_recording_over(new: Path) -> None:  # big + both new == the cap; with oldest one Recording over
        sizes[new] = new.stat().st_size
        resize(big, CAP_BYTES - sum(sizes.values()), 2000)

    first = hold_until_resized(app, at_cap)
    second = hold_until_resized(app, one_recording_over)

    wait_for(lambda: not oldest.exists())
    time.sleep(1)
    assert big.exists() and first.exists() and second.exists()
    assert not oldest.exists()
    assert {path: path.stat().st_size for path in (first, second)} == sizes


def test_retention_deletes_oldest_first_until_under_cap(dictation, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    oldest = sparse_recording(root / "recording_b.wav", 4 * GIB, 1000)
    middle = sparse_recording(root / "recording_a.wav", 4 * GIB, 2000)
    newest = sparse_recording(root / "recording_c.wav", 4 * GIB, 3000)
    other = sparse_recording(root / "other.bin", 20 * GIB, 500)  # the oldest file of all, not a Recording
    app = dictation(root=root)

    app.toggle_round()

    wait_for(lambda: not oldest.exists())
    time.sleep(1)
    assert middle.exists() and newest.exists() and other.exists()
    assert (root / "transcriptions.csv").exists()


def test_default_cap_is_ten_gib(dictation, tmp_path):
    """The cap is exactly 10 GiB: at 10 GiB + 1 byte the oldest Recording (1 byte) goes, and at 10 GiB the
    rest stays."""
    root = tmp_path / "root"
    root.mkdir()
    oldest = root / "recording_20200101_000000.wav"
    oldest.write_bytes(b"\1")
    os.utime(oldest, (1000, 1000))
    big = sparse_recording(root / "recording_20200102_000000.wav", 0, 2000)
    app = dictation(root=root, held_primary=True)
    sizes = {}

    def one_byte_over(new: Path) -> None:  # 1 + big + new == 10 GiB + 1
        sizes[new] = new.stat().st_size
        resize(big, 10 * 1024 ** 3 - sizes[new], 2000)

    new = hold_until_resized(app, one_byte_over)

    wait_for(lambda: not oldest.exists())
    time.sleep(1)
    assert big.exists() and new.exists()
    assert new.stat().st_size == sizes[new]


# --- status sequence (the tray icon) -----------------------------------------------

@pytest.mark.parametrize("polish_enabled, expected", [
    (True, ["idle", "recording", "processing", "polishing", "idle"]),
    (False, ["idle", "recording", "processing", "idle"]),
])
def test_status_sequence_of_one_recording(dictation, polish_enabled, expected):
    """Regression (bd 183, 2026-04-04): the tray icon flickered polishing -> processing -> idle and
    switched to processing repeatedly. Each status appears once, in order, and idle comes after typing.
    The daemon logs every status change ("votype.daemon: status: <name>"); the paste target notes the ones
    logged when the text arrives."""
    rows = {} if polish_enabled else {"polish": "off", "single-asr": "primary-asr"}
    app = dictation(settings=rows, snapshots=True)
    assert "Daemon: idle" in votype_cmd.run("--root", app.root, "status", env=app.env).stdout  # the initial status

    app.toggle_round()

    seen = ["idle"] + STATUS_LINE.findall(app.daemon.stderr())
    seen_when_typing = [["idle"] + snapshot for snapshot in read_jsonl(app.snapshot_log)]
    assert seen == expected
    assert seen_when_typing == [expected[:-1]]


# --- recorder -----------------------------------------------------------------------

def test_recorder_writes_file_and_stops(dictation):
    app = dictation()

    output = recording_path(app.send("toggle"))
    pid = app.recorder_pid()
    assert proc_stat(pid)[0] == "pw-record"
    app.play()
    assert app.send("toggle")["ok"]
    app.wait_idle()

    assert output.stat().st_size > WAV_HEADER_BYTES
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)  # stopped and reaped


def test_recorder_start_failure_raises_with_reason(dictation):
    app = dictation()
    app.session.unplug_microphone()

    reply = app.send("toggle")

    assert reply["ok"] is False
    assert re.search("no target node available", reply["message"]), reply


def test_recorder_that_exited_while_recording_raises_on_stop(dictation):
    app = dictation()
    assert app.send("toggle")["ok"]
    pid = app.recorder_pid()
    app.play()
    app.session.signal_audio_server(signal.SIGKILL)
    wait_gone(pid)

    app.send("toggle")
    app.wait_idle()

    [notification] = app.notified()
    assert re.search("stopped while recording.*code 1.*Broken pipe", notification.body), notification.body


def test_recorder_stopped_normally_does_not_raise(dictation, tmp_path):
    """The real pw-record answers SIGTERM with exit code 1: a normal stop, typed and not reported."""
    exits = ExitTrace(tmp_path / "exits.strace")
    app = dictation(fault=exits)  # strace notes each process's exit

    assert app.send("toggle")["ok"]
    pid = app.recorder_pid()
    app.play()
    assert app.send("toggle")["ok"]
    app.wait_idle()

    assert re.search(rf"^{pid} +\+\+\+ exited with 1 \+\+\+$", exits.text(), re.MULTILINE), exits.text()
    app.nothing_reported()
    assert app.wait_typed([POLISHED])
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_recorder_failing_as_it_is_stopped_raises(dictation, tmp_path):
    """Regression (2026-10-05, bd voice_input-yoh): the recorder exited with an error just as it was
    stopped; stop() sent SIGTERM, never looked at the exit code, and the Recording was processed silently.
    The real arecord freezes, the stop's SIGTERM stays pending, and it is killed."""
    app = dictation(extra_env={"PATH": path_without(os.environ, tmp_path / "bin", "pw-record")["PATH"]})

    _stopping, line = fail_recorder_as_it_is_stopped(app)

    [notification] = app.notified()
    assert re.search("stopped while recording.*code -9", notification.body), notification.body
    assert line in notification.body  # ALSA warnings may come before it: a line of its own


def test_recorder_stderr_cannot_block_the_recorder(dictation, tmp_path):
    """Nobody reads the recorder's stderr while it records: a chatty recorder must not stall on a full pipe.
    PIPEWIRE_DEBUG=D makes the real pw-record write its debug log there."""
    app = dictation(extra_env={"PIPEWIRE_DEBUG": "D"})
    # Control: with its stderr on a pipe nobody reads, this pw-record stalls and records nothing.
    stalled = tmp_path / "stalled.wav"
    control = subprocess.Popen(["pw-record", "--format=s16", "--rate=16000", "--channels=1", str(stalled)],
                               env={**app.session.env, "PIPEWIRE_DEBUG": "D"}, stdout=subprocess.DEVNULL,
                               stderr=subprocess.PIPE)
    try:
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            assert not stalled.exists() or stalled.stat().st_size <= WAV_HEADER_BYTES
            time.sleep(0.1)
    finally:
        control.kill()
        control.wait(timeout=10)
        control.stderr.close()

    output = recording_path(app.send("toggle"))
    pid = app.recorder_pid()
    assert b"PIPEWIRE_DEBUG=D" in Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
    app.play()
    try:
        assert wait_for(lambda: output.exists() and output.stat().st_size > WAV_HEADER_BYTES, timeout_s=10)
    finally:
        app.send("toggle")
        app.wait_idle()


def test_missing_recorder_binary_raises(dictation, tmp_path):
    """pw-record is on PATH, but running it fails with ENOENT (strace makes the exec fail): the daemon says the
    recorder was not found."""
    trace = tmp_path / "execve.strace"
    app = dictation(extra_env={"PATH": "/usr/bin"},  # one directory: no second pw-record to fall back to
                    fault=Fault("execve", "ENOENT", trace, when="1+", path="/usr/bin/pw-record", seccomp_bpf=True))

    reply = app.send("toggle")

    assert reply["ok"] is False
    assert re.search("not found", reply["message"]), reply
    assert any("not found" in n.body and n.urgency == "critical" for n in app.notified())  # notify-send ran
    assert re.search(r'execve\("/usr/bin/pw-record", .*\) = -1 ENOENT .*\(INJECTED\)', trace.read_text())


def test_recorder_ignoring_sigterm_is_killed(dictation):
    """A recorder stuck so that SIGTERM never takes effect (the real pw-record, stopped with SIGSTOP) is killed
    after the product's 3 s stop timeout; its WAV was never finished: not a normal stop."""
    app = dictation()
    assert app.send("toggle")["ok"]
    pid = app.recorder_pid()
    app.play()
    os.kill(pid, signal.SIGSTOP)

    app.send("toggle")  # waits the 3 s stop timeout; the client's is 5 s
    app.wait_idle()

    assert any("killed" in n.body for n in app.notified())
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_status_reply_rejects_other_users(tmp_path, monkeypatch):
    """Abstract sockets have no file permissions, so the daemon checks the peer uid itself."""
    listener = daemon.bind_socket(tmp_path)
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        client.connect(daemon.socket_name(tmp_path))
        connection, _ = listener.accept()
        monkeypatch.setattr(os, "getuid", lambda: os.geteuid() + 1)
        assert daemon.peer_is_same_user(connection) is False
        connection.close()
    finally:
        client.close()
        listener.close()
