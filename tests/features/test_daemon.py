"""The Chinese scenarios in daemon.feature (step code: here, and the shared steps in conftest.py).

The daemon runs in a RealSession (tests/real_session.py): its real notify-send reaches dunst on a private
session bus, where dbus-monitor records it. strace records every program the daemon executes, also the ones
it only tried (ENOENT), so "no recorder was started" is checked on what really ran (tests/exec_trace.py).
"""

from pathlib import Path

from pytest_bdd import given, parsers, scenarios, then, when

from tests import blackbox_daemon, votype_cmd
from tests.exec_trace import ExecTrace
from tests.real_session import real_desktop  # noqa: F401 - fixture

scenarios("daemon.feature")

RECORDERS = ("pw-record", "arecord")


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


@given("后台程序正在运行")
def daemon_running(world, real_desktop, request):  # noqa: F811 - fixture
    """The real `votype --root R daemon --no-tray` in the RealSession, under strace (execve only); stopped
    before the session, and the world fixture checks it did not crash."""
    world.session = real_desktop
    world.env = votype_cmd.child_env(real_desktop.env)
    world.trace = ExecTrace(world.out_dir / "execve.trace")
    world.daemon = blackbox_daemon.start_daemon(world.root, world.out_dir, env=world.env, fault=world.trace)
    request.addfinalizer(world.daemon.stop)
    world.daemon.wait_status("idle")


@when("用户按 Super+R")
def press_hotkey(world):
    world.trace_position = world.trace.position()
    world.command = votype_cmd.run("--root", world.root, "toggle", env=world.env)


@then(parsers.parse('用户收到一条通知 "{message}"'))
def one_notification(world, message):
    """Every notification sent before a barrier sent after toggle exited (the daemon notifies before it answers)."""
    before = world.session.notifications_before_barrier()

    assert [n.body for n in before] == [message], before
    assert all(n.app_name == "Votype" and n.summary == "Votype" and n.urgency == "critical" for n in before), before


@then("没有开始录音，也没有留下录音文件")
def nothing_recorded(world):
    assert world.command.returncode == 1, world.command.stderr
    assert recorders_under(world.daemon.process.pid) == []
    assert not world.root.exists() or list(world.root.rglob("*.wav")) == []
    assert list(Path(world.session.env["XDG_RUNTIME_DIR"]).glob("votype-recording-*.wav")) == []
    programs = [call.program for call in world.trace.calls()]  # successful or not
    assert not set(programs) & set(RECORDERS), programs
    # strace followed the daemon's children: it saw the daemon run notify-send for this toggle
    assert "notify-send" in [call.program for call in world.trace.calls() if call.offset >= world.trace_position], (
        programs)


@then("后台程序的状态仍然是空闲")
def still_idle(world):
    result = votype_cmd.run("--root", world.root, "status", env=world.env)
    assert result.returncode == 0 and "Daemon: idle" in result.stdout.splitlines(), result.stdout + result.stderr
