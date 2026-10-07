"""The Chinese scenarios in daemon.feature (step code: here, and the shared steps in conftest.py).

The daemon runs in a RealSession (tests/real_session.py): its real notify-send reaches dunst on a private
session bus, where dbus-monitor records it. strace records every program the daemon executes, also the ones
it only tried (ENOENT), so "no recorder was started" is checked on what really ran.
"""

import os
import re
import shutil
import signal
from pathlib import Path

import pytest
from pytest_bdd import given, parsers, scenarios, then, when

from tests import blackbox_daemon, daemon_protocol, votype_cmd
from tests.real_session import real_session, wait_for

scenarios("daemon.feature")

RECORDERS = ("pw-record", "arecord")
SENTINEL = "votype-test-sentinel"  # the summary of a notification sent after the one under test
EXECVE = re.compile(r'^\d+\s+execve\("(?P<program>[^"]*)"', re.MULTILINE)
STOP_TIMEOUT_S = 10.0


def executed(trace: Path, from_line: int = 0) -> list[str]:
    """The program names in strace's execve lines (successful or not), from line `from_line` on."""
    lines = trace.read_text(encoding="utf-8", errors="replace").splitlines()[from_line:]
    return [Path(match["program"]).name for match in EXECVE.finditer("\n".join(lines))]


def comm(pid: int) -> str:
    try:
        return Path(f"/proc/{pid}/comm").read_text().strip()
    except OSError:
        return ""


def recorders_under(pid: int) -> list[int]:
    """Live recorder processes whose chain of parents reaches `pid` (only this test's process tree: the
    tests on the other xdist workers may run a recorder of their own)."""
    return [int(entry.name) for entry in Path("/proc").iterdir()
            if entry.name.isdigit() and comm(int(entry.name)) in RECORDERS
            and pid in blackbox_daemon.ancestors(int(entry.name))]


@pytest.fixture
def desktop(tmp_path_factory):
    """A RealSession under a plain ASCII directory: the scenario's own tmp_path holds its Chinese name, which
    dbus-monitor's output then carries too."""
    with real_session(tmp_path_factory.mktemp("daemon-feature") / "session") as session:
        yield session


@given("后台程序正在运行")
def daemon_running(world, desktop, request):
    """The real `votype --root R daemon --no-tray` in the RealSession, under strace (execve only)."""
    world.session = desktop
    world.env = votype_cmd.child_env(desktop.env)
    world.out_dir.mkdir(parents=True, exist_ok=True)
    world.trace = world.out_dir / "execve.trace"
    stderr_file = world.out_dir / "daemon.stderr"
    argv = [shutil.which("strace"), "-f", "-qq", "-e", "trace=execve", "-o", str(world.trace), "--",
            *votype_cmd.votype_argv("--root", world.root, "daemon", "--no-tray")]
    with open(stderr_file, "wb") as stderr:
        world.strace = desktop.start(argv, env=world.env, cwd=votype_cmd.REPO_ROOT, stderr=stderr)

    def idle() -> bool:
        assert world.strace.poll() is None, stderr_file.read_text(errors="replace")
        return blackbox_daemon.status_of(world.root, world.env) == "idle"

    blackbox_daemon.wait_until(idle, blackbox_daemon.READY_TIMEOUT_S, "daemon idle", interval_s=0.1)
    world.votype_pid = daemon_protocol.peer_pid(world.root)
    assert world.strace.pid in blackbox_daemon.ancestors(world.votype_pid)

    def stop() -> None:
        """SIGTERM votype (strace then exits with its exit code); it must end without a crash."""
        if world.strace.poll() is None:
            try:
                os.kill(world.votype_pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        returncode = world.strace.wait(STOP_TIMEOUT_S)
        votype_cmd.assert_no_crash(returncode, stderr_file.read_text(errors="replace"), "votype daemon")

    request.addfinalizer(stop)


@when("用户按 Super+R")
def press_hotkey(world):
    world.trace_lines_before = len(world.trace.read_text(errors="replace").splitlines())
    world.command = votype_cmd.run("--root", world.root, "toggle", env=world.env)


@then(parsers.parse('用户收到一条通知 "{message}"'))
def one_notification(world, message):
    """Every notification before a sentinel sent after toggle exited (the daemon notifies before it answers)."""
    world.session.run("notify-send", SENTINEL)
    shown = wait_for(lambda: [n.summary for n in world.session.notifications()].count(SENTINEL) == 1
                     and world.session.notifications())
    before = shown[:[n.summary for n in shown].index(SENTINEL)]

    assert [n.body for n in before] == [message], before
    assert all(n.app_name == "Votype" and n.summary == "Votype" and n.urgency == "critical" for n in before), before


@then("没有开始录音，也没有留下录音文件")
def nothing_recorded(world):
    assert world.command.returncode == 1, world.command.stderr
    assert recorders_under(world.strace.pid) == []
    assert not world.root.exists() or list(world.root.rglob("*.wav")) == []
    assert list(Path(world.session.env["XDG_RUNTIME_DIR"]).glob("votype-recording-*.wav")) == []
    programs = executed(world.trace)
    assert not set(programs) & set(RECORDERS), programs
    # strace followed the daemon's children: it saw the daemon run notify-send for this toggle
    assert "notify-send" in executed(world.trace, world.trace_lines_before), programs


@then("后台程序的状态仍然是空闲")
def still_idle(world):
    result = votype_cmd.run("--root", world.root, "status", env=world.env)
    assert result.returncode == 0 and "Daemon: idle" in result.stdout.splitlines(), result.stdout + result.stderr
