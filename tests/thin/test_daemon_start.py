"""The hotkey when no daemon answers (user decision 2026-10-05, 4b; the old version's toggle_recording).

`votype toggle` with no daemon running: notify "Starting service...", start the daemon (the systemd user
unit when the root is the default root and votype.service is installed, `votype daemon` otherwise), wait
until it answers, then notify
"Service started!" (or "Service failed to start" with the reason). A daemon that runs but does not answer
within 5 s is broken: kill it, start a new one and say why (errors.log).

Black-box: `votype toggle` runs as a process in a RealSession (tests/real_session.py) and starts the real
daemon with its tray; notifications are read back from the session bus. strace (-b execve) records each
program toggle runs, so a test counts the daemon starts and sees their exact argv (tests/exec_trace.py
ExecTrace). Only the HTTP services are fakes.

Two tests are left as they were (bottom of the file): they need a daemon in a real votype.service cgroup or
an installed unit, and wait for the systemd test environment (bd voice_input-64w).
"""

import json
import os
import re
import signal
import subprocess
import time
from pathlib import Path

import pytest

from tests import daemon_protocol, settings_db, votype_cmd
from tests.blackbox_daemon import status_of
from tests.exec_trace import ExecCall, ExecTrace
from tests.fake_http import asr_reply, polish_reply
from tests.real_session import RealSession, wait_for
from tests.session_daemon import path_of_tools, systemctl_calls
from votype import daemon
from votype.config import DEFAULT_CONFIG_ROOT, ConfigRoot

REPO_ROOT = votype_cmd.REPO_ROOT
FAKE_BIN = Path(__file__).resolve().parent / "fake_bin"
SYSTEM_PYTHON = "/usr/bin/python3"
LONG_PRIMARY = "这是一句足够长需要润色的主识别文本"
STARTING = "Starting service, please wait...\nRecording unavailable until startup completes"
STARTED = "Service started!\nPress the hotkey again to start recording"
DAEMON_START_TIMEOUT_S = 30.0  # toggle waits this long for the daemon it started
SETTLE_S = 0.5  # a late notification would arrive within this
LISTEN_DELAY_US = 500_000


@pytest.fixture
def kill_on_root():
    """kill_on_root(root): afterwards SIGKILL every process whose command line names the root (the daemon
    toggle starts is detached from the test: a new session, not one of the session's processes)."""
    roots = []
    yield roots.append
    for root in roots:
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit() or int(entry.name) == os.getpid():
                continue
            try:
                cmdline = (entry / "cmdline").read_bytes().decode("utf-8", "replace").split("\0")
            except OSError:
                continue
            if any(str(root) in arg for arg in cmdline):
                try:
                    os.kill(int(entry.name), signal.SIGKILL)
                except ProcessLookupError:
                    pass


@pytest.fixture
def dictation_root(fake_service, tmp_path, kill_on_root):
    """Factory: dictation_root(root) -> root with fake ASR services and a fake Polishing endpoint in settings.db."""
    def make(root: Path) -> Path:
        key_file = tmp_path / "client_api_key"
        key_file.write_text("test-key\n")
        settings_db.write_rows(root, settings_db.all_on_rows(
            fake_service(asr_reply(LONG_PRIMARY)).base_url, fake_service(asr_reply("secondary")).base_url,
            fake_service(polish_reply("打好的字。")).base_url, key_file))
        kill_on_root(root)
        return root

    return make


def daemon_starts(trace: ExecTrace, root: Path) -> list[ExecCall]:
    """The successful execve calls that started a daemon on this root: argv holds "daemon" and "--root", root."""
    def on_root(argv) -> bool:
        return any(argv[i:i + 2] == ("--root", str(root)) for i in range(len(argv) - 1))

    return [call for call in trace.started() if call.result == "detached" and "daemon" in call.argv
            and on_root(call.argv)]


def notifications_settled(session: RealSession, count: int):
    """The session's notifications once there are `count`, SETTLE_S later (a late extra one is seen too), read
    after a barrier (every Notify call on the bus parsed)."""
    wait_for(lambda: len(session.notifications()) >= count, timeout_s=10)
    time.sleep(SETTLE_S)
    return session.notifications_before_barrier()


def toggle(root: Path, env: dict, trace: ExecTrace | None = None,
           fault=None, **run_args) -> tuple[subprocess.CompletedProcess, float]:
    """`votype --root R toggle` (under strace when traced or faulted): (result, seconds it took)."""
    started = time.monotonic()
    result = votype_cmd.run("--root", root, "toggle", env=env, fault=trace or fault, timeout=60, **run_args)
    return result, time.monotonic() - started


def test_hotkey_without_daemon_starts_it_and_says_so(real_desktop, dictation_root, tmp_path):
    root = dictation_root(tmp_path / "root")
    trace = ExecTrace(tmp_path / "exec.log", detach=True)

    result, took = toggle(root, real_desktop.env, trace)

    trace.assert_traced_process_execs_once()
    assert result.returncode == 0, (result.stdout, result.stderr)
    notified = notifications_settled(real_desktop, 2)
    assert [n.body for n in notified] == [STARTING, STARTED]
    assert [n.urgency for n in notified] == ["normal", "normal"]
    assert all((n.app_name, n.summary) == ("Votype", "Votype") for n in notified), notified  # one name
    assert len(daemon_starts(trace, root)) == 1, trace.calls()
    assert status_of(root, real_desktop.env) == "idle"  # started, not recording yet
    assert took < DAEMON_START_TIMEOUT_S
    assert toggle(root, real_desktop.env)[0].returncode == 0  # the next press records
    assert status_of(root, real_desktop.env) == "recording"


def last_line(output: str) -> str:
    return [line for line in output.splitlines() if line.strip()][-1]


def as_pattern(line: str, reference_root: Path, root: Path) -> re.Pattern:
    """The line with the reference run's root replaced by `root`, and any number (PIDs, times) by \\d+."""
    return re.compile(re.sub(r"\d+", r"\\d+", re.escape(line.replace(str(reference_root), str(root)))))


@pytest.mark.parametrize("case", ["no-display", "no-display-listen-delayed", "bind-killed"])
def test_daemon_that_fails_to_start_is_reported_with_its_output(real_desktop, dictation_root, tmp_path, case):
    """Two real reasons. No display: the tray daemon binds its socket, then GTK aborts (strace delays the
    daemon's listen() by 0.5 s in the second case, so toggle's polls connect before it dies: they once got
    "Connection reset by peer" and nothing was reported). bind-killed: strace kills the daemon as it binds."""
    root = dictation_root(tmp_path / "root")
    trace_file = tmp_path / "strace.txt"
    if case == "bind-killed":
        env, fault = real_desktop.env, votype_cmd.SignalFault("bind", "SIGKILL", trace_file)
        code, last_output = -signal.SIGKILL, None
    else:
        env = {key: value for key, value in real_desktop.env.items() if key not in ("DISPLAY", "WAYLAND_DISPLAY")}
        reference_root = dictation_root(tmp_path / "reference")
        reference = subprocess.run(votype_cmd.votype_argv("--root", reference_root, "daemon"), cwd=REPO_ROOT,
                                   env=votype_cmd.child_env(env), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, text=True, errors="replace", timeout=5)
        code, last_output = reference.returncode, last_line(reference.stdout)
        assert code not in (0, 1), reference.stdout  # so "code {code}" proves the daemon's own code is reported
        fault = (votype_cmd.Fault("listen", None, trace_file, delay_exit_us=LISTEN_DELAY_US)
                 if case == "no-display-listen-delayed" else None)

    result, took = toggle(root, env, fault=fault)

    assert result.returncode == 1, (result.stdout, result.stderr)
    notified = notifications_settled(real_desktop, 2)
    assert len(notified) == 2, notified
    assert notified[0].body.startswith("Starting service, please wait...")
    failure = notified[1]
    assert failure.urgency == "critical", failure
    assert failure.body.startswith("Service failed to start"), failure.body
    assert re.search(rf"\bcode {code}\b", failure.body), failure.body
    assert str(root / "daemon.log") in failure.body
    assert failure.body in (root / "errors.log").read_text(encoding="utf-8")
    assert took < 5, f"waited {took:.1f}s for a daemon that had already exited"
    assert "failed to start" in result.stderr
    if case == "bind-killed":
        lines = fault.lines()
        bound = [line.split()[0] for line in lines if " bind(" in line and '@"votype-' in line]
        killed = [line.split()[0] for line in lines if "+++ killed by SIGKILL +++" in line]
        assert len(bound) == 1 and bound[0] in killed, lines
    else:
        daemon_log = (root / "daemon.log").read_text(encoding="utf-8", errors="replace")
        assert as_pattern(last_output, reference_root, root).search(daemon_log), (last_output, daemon_log)
        if fault is not None:
            assert fault.injected() == 1, trace_file.read_text()


def test_hung_daemon_is_replaced_and_says_so(real_desktop, dictation_root, tmp_path):
    """4b also for a daemon that does not answer within 5 s (user, 2026-10-05: it is broken anyway): it is
    killed and a new one started; the first notification says why, as a failure (errors.log). The hung
    daemon is a separate test process holding the protocol's socket name (cgroup "0::/", not systemd's)."""
    root = dictation_root(tmp_path / "root")
    trace = ExecTrace(tmp_path / "exec.log", detach=True)
    with daemon_protocol.hold_socket(root) as hung:
        result, _took = toggle(root, real_desktop.env, trace)

        assert result.returncode == 0, (result.stdout, result.stderr)
        assert hung.process.wait(timeout=5) == -signal.SIGKILL
    trace.assert_traced_process_execs_once()
    notified = notifications_settled(real_desktop, 2)
    assert len(notified) == 2, notified
    first, second = notified
    assert first.urgency == "critical" and "not responding" in first.body and "restarting" in first.body, first
    assert first.body in (root / "errors.log").read_text(encoding="utf-8")
    assert second.body == STARTED
    assert len(daemon_starts(trace, root)) == 1, trace.calls()
    assert status_of(root, real_desktop.env) == "idle"


@pytest.mark.parametrize("case", ["other-root", "default-root-unit-not-installed", "default-root-no-systemctl"])
def test_any_other_case_runs_votype_daemon_on_the_root(real_desktop, dictation_root, tmp_path, case):
    """Not systemd's case: toggle runs this build's own command (VOTYPE_DAEMON_ARGV) with `--root R daemon`."""
    home = tmp_path / "home"
    systemctl_log = tmp_path / "systemctl.jsonl"
    env = {key: value for key, value in real_desktop.env.items() if key != "VOTYPE_ROOT"}
    env.update(HOME=str(home), VOTYPE_FAKE_SYSTEMCTL_LOG=str(systemctl_log))
    if case == "default-root-no-systemctl":
        env["PATH"] = str(path_of_tools(tmp_path / "bin", "notify-send", "xdotool", "xclip", "xprop",
                                             "pw-record"))
    else:  # the systemctl stand-in (in the repository: /tmp is noexec)
        env["PATH"] = f"{FAKE_BIN / 'systemd'}{os.pathsep}{env['PATH']}"
    if case == "default-root-unit-not-installed":
        env["VOTYPE_FAKE_SYSTEMCTL_NO_UNIT"] = "1"  # the stand-in's own switch, not votype's
    root = dictation_root(tmp_path / "elsewhere" if case == "other-root" else home / ".config" / "voice-input")
    trace = ExecTrace(tmp_path / "exec.log", detach=True)

    result, _took = toggle(root, env, trace)

    assert result.returncode == 0, (result.stdout, result.stderr)
    trace.assert_traced_process_execs_once()
    [started] = daemon_starts(trace, root)
    assert list(started.argv) == [*votype_cmd.DAEMON_ARGV, "--root", str(root), "daemon"]
    systemctl_ran = [call for call in trace.started() if call.program == "systemctl"]
    if case == "default-root-unit-not-installed":
        assert systemctl_calls(systemctl_log) == [["--user", "cat", "votype.service"]]
    else:
        assert systemctl_ran == [] and systemctl_calls(systemctl_log) == [], trace.calls()
    assert status_of(root, env) == "idle"  # it really started with that argv


def test_started_daemon_finds_the_votype_package_from_any_directory(real_desktop, dictation_root, tmp_path):
    """`votype daemon` started by the hotkey runs from wherever the hotkey runs, here an empty directory with a
    decoy `votype` package first on PYTHONPATH; it must still run the real votype."""
    root = dictation_root(tmp_path / "root")
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    decoy, decoy_ran = tmp_path / "decoy", tmp_path / "decoy-ran"
    (decoy / "votype").mkdir(parents=True)
    for name in ("__init__.py", "__main__.py"):
        (decoy / "votype" / name).write_text(f"open({str(decoy_ran)!r}, 'w').write('ran')\nraise SystemExit(4)\n")
    python_build = votype_cmd.VOTYPE[1:] == ("-m", "votype")
    python = votype_cmd.VOTYPE[0] if python_build else SYSTEM_PYTHON
    # Control 1: nothing else in the sandbox holds a votype package (only the checkout and the decoy).
    only = subprocess.run([python, "-P", "-c", "import votype"], cwd="/", env=votype_cmd.child_env(),
                          capture_output=True, text=True, timeout=30)
    assert only.returncode != 0 and "ModuleNotFoundError" in only.stderr, only.stderr
    # Control 2: the decoy wins when it is first on the path.
    decoy_env = votype_cmd.child_env({**real_desktop.env, "PYTHONPATH": str(decoy)}, keep_pythonpath=True)
    won = subprocess.run([python, "-m", "votype", "--version"], cwd=cwd, env=decoy_env, capture_output=True,
                         timeout=30)
    assert won.returncode == 4 and decoy_ran.exists(), won
    decoy_ran.unlink()
    # The command does not depend on the current directory (-P), so the CLI itself never imports the decoy.
    argv = ([python, "-P", "-c", f"import sys; sys.path.insert(0, {str(REPO_ROOT)!r}); import runpy; "
             "runpy.run_module('votype', run_name='__main__', alter_sys=True)", "--root", str(root), "toggle"]
            if python_build else votype_cmd.votype_argv("--root", root, "toggle"))

    result = subprocess.run(argv, cwd=cwd, env=decoy_env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                            timeout=60)

    votype_cmd.assert_no_crash(result.returncode, result.stderr, "votype toggle")
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert not decoy_ran.exists()
    status = votype_cmd.run("--root", root, "status", env=real_desktop.env)
    version = votype_cmd.run("--version").stdout.strip().removeprefix("votype ")
    assert "Daemon: idle" in status.stdout.splitlines(), status.stdout
    assert f"Daemon version: {version}" in status.stdout.splitlines(), status.stdout
    assert "restart the daemon" not in status.stdout


# --- left as they were: need a daemon in a real votype.service cgroup or an installed unit ---------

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


def test_hung_daemon_systemd_runs_is_killed_then_its_unit_restarted(systemd_runs):
    """A hung daemon may never finish a SIGTERM shutdown (systemd would wait TimeoutStopSec, 90 s): kill
    the unit's processes first, then restart it. Only when systemd runs the hung process."""
    systemd_runs(4242)

    assert daemon.restart_commands(4242) == [
        ["systemctl", "--user", "kill", "--signal=SIGKILL", "votype"],
        ["systemctl", "--user", "restart", "votype"],
    ]
    assert daemon.restart_commands(4243) is None  # started by hand: kill that process, then start_command
    assert daemon.restart_commands(None) is None


def test_default_root_with_the_unit_installed_starts_the_unit(tmp_path, monkeypatch, systemctl_log):
    """The installed package's case: the unit runs `votype daemon` on the default root, so systemd starts it."""
    monkeypatch.setenv("HOME", str(tmp_path))

    assert daemon.start_command(ConfigRoot(DEFAULT_CONFIG_ROOT.expanduser())) == [
        "systemctl", "--user", "start", "votype"]
    assert ["--user", "cat", "votype.service"] in [json.loads(line) for line in systemctl_log.read_text().splitlines()]
