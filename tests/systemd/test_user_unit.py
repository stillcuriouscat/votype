"""votype and the real systemd user unit (packaging/votype.service): which daemon is systemd's, and how
`votype kill` and the hotkey (`votype toggle`) treat it.

The daemon is systemd's when its process is in votype.service's cgroup. Then `votype kill` stops the unit
first (or systemd may start the daemon again), a hung daemon is killed and restarted through the unit, and
with no daemon running on the default root the hotkey starts the unit. A daemon started any other way is
not systemd's, and votype never touches the unit for it.
"""

import os
import signal
import subprocess
from pathlib import Path

from tests import daemon_protocol, votype_cmd
from tests.systemd.conftest import (DEFAULT_ROOT, UNIT, UNIT_GROUP, answers, daemon_argv, journal_cursor, journal_since,
                                    systemctl, votype_default_env, votype_default_root, wait_gone, wait_until)

pytestmark = UNIT_GROUP
# What the user manager logs when a stop job for the unit finishes (`systemctl stop`), also for a unit that
# waits to restart; a daemon that exits by itself only deactivates the unit ("Deactivated successfully").
STOP_JOB = f"Stopped {UNIT}"
RESTART_SEC = 3  # packaging/votype.service: Restart=on-failure, RestartSec=3


def status_reply(root=DEFAULT_ROOT) -> dict:
    return daemon_protocol.send(root, "status")


def test_the_daemon_the_unit_runs_says_systemd_manages_it(user_unit):
    pid = user_unit.start()

    reply = status_reply()

    assert reply["ok"] and reply["status"] == "idle"
    assert reply["systemd_managed"] is True
    assert reply["root"] == str(DEFAULT_ROOT)
    assert open(f"/proc/{pid}/cgroup").read().rstrip().endswith(f"/{UNIT}")  # where systemd keeps it


def test_a_daemon_started_by_hand_says_systemd_does_not_manage_it(user_unit, daemons):
    """On the default root, with the unit installed: started from a shell (this test's own service), not
    by the unit."""
    daemon = daemons(DEFAULT_ROOT)

    reply = status_reply()

    assert reply["systemd_managed"] is False
    assert "channel" not in reply  # the daemon has no channel any more
    assert user_unit.active_state() == "inactive" and not user_unit.ever_started()
    assert daemon.stop() == 0


def test_a_daemon_started_in_another_unit_of_the_user_manager_is_not_systemds(user_unit, tmp_path):
    """A terminal of a desktop session runs in a scope of the user manager (app-…-kitty-….scope): its
    processes are the manager's too, but not votype.service's."""
    scope = f"app-votype-test-terminal-{os.getpid()}.scope"
    with open(tmp_path / "daemon.stderr", "wb") as stderr:
        process = subprocess.Popen(["systemd-run", "--user", "--scope", "--quiet", f"--unit={scope}",
                                    *votype_cmd.votype_argv("daemon", "--no-tray")],
                                   cwd=votype_cmd.REPO_ROOT, env=votype_default_env(), stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL, stderr=stderr, start_new_session=True)
    try:
        wait_until(lambda: answers(DEFAULT_ROOT), 30, "the daemon in the scope answers")
        assert daemon_protocol.peer_pid(DEFAULT_ROOT) == process.pid  # systemd-run --scope execs votype
        assert open(f"/proc/{process.pid}/cgroup").read().rstrip().endswith(f"/{scope}")

        assert status_reply()["systemd_managed"] is False
    finally:
        process.terminate()
        assert process.wait(timeout=10) == 0, (tmp_path / "daemon.stderr").read_text()
    assert not user_unit.ever_started()


def test_a_daemon_in_a_unit_with_a_similar_name_is_not_systemds(user_unit):
    """Only votype.service itself counts, not a unit whose name merely starts with it."""
    other = "votype-old.service"
    subprocess.run(["systemd-run", "--user", "--quiet", f"--unit={other}", f"--working-directory={votype_cmd.REPO_ROOT}",
                    "--", *votype_cmd.votype_argv("daemon", "--no-tray")], check=True, timeout=30)
    try:
        wait_until(lambda: answers(DEFAULT_ROOT), 30, f"the daemon of {other} answers")
        pid = daemon_protocol.peer_pid(DEFAULT_ROOT)
        assert open(f"/proc/{pid}/cgroup").read().rstrip().endswith(f"/{other}")

        assert status_reply()["systemd_managed"] is False
    finally:
        systemctl("stop", other, check=False)
        systemctl("reset-failed", other, check=False)  # a daemon that failed must not leave the manager degraded
    assert not user_unit.ever_started()


def test_kill_of_the_units_daemon_stops_the_unit(user_unit):
    pid = user_unit.start()
    cursor = journal_cursor()

    result = votype_default_root("kill")

    assert result.returncode == 0 and result.stdout == "Daemon stopped\n", result
    assert STOP_JOB in journal_since(cursor)  # through systemd, not a signal of votype's own
    assert user_unit.active_state() == "inactive"
    wait_gone(pid)
    daemon_protocol.wait_socket_free(DEFAULT_ROOT)


def test_kill_of_a_daemon_started_by_hand_on_the_default_root_leaves_the_unit_alone(user_unit, daemons):
    daemon = daemons(DEFAULT_ROOT)
    cursor = journal_cursor()

    result = votype_default_root("kill")

    assert result.returncode == 0 and result.stdout == "Daemon stopped\n", result
    assert daemon.process.wait(timeout=10) == 0  # votype's own SIGTERM
    assert STOP_JOB not in journal_since(cursor)
    assert not user_unit.ever_started()


def test_kill_with_no_daemon_stops_the_unit_that_would_restart_a_crashed_daemon(user_unit):
    """The unit's daemon just crashed: systemd starts it again RestartSec later (Restart=on-failure). `votype
    kill` in between finds no daemon, and stops the unit then too."""
    pid = user_unit.start()
    os.kill(pid, signal.SIGKILL)
    wait_until(lambda: user_unit.active_state() == "activating", 5, "the unit waits to restart the daemon")
    cursor = journal_cursor()

    result = votype_default_root("kill")

    assert result.returncode == 0 and result.stdout == "Daemon is not running\n", result
    assert STOP_JOB in journal_since(cursor)
    assert user_unit.active_state() in ("inactive", "failed")
    with_margin = RESTART_SEC + 1.5
    try:
        wait_until(lambda: answers(DEFAULT_ROOT), with_margin, "a daemon on the default root")
    except AssertionError:
        pass  # nobody started it again
    else:
        raise AssertionError("systemd restarted the daemon after `votype kill`")
    assert user_unit.active_state() in ("inactive", "failed")


def test_kill_on_another_root_never_touches_the_unit(user_unit, daemons, tmp_path):
    """systemd never runs a daemon on another root: `votype kill` there stops only that root's daemon, and
    with none running it does nothing."""
    root = tmp_path / "other-root"
    daemon = daemons(root)
    cursor = journal_cursor()

    stopped = votype_cmd.run("--root", root, "kill")
    nothing_left = votype_cmd.run("--root", root, "kill")

    assert stopped.returncode == 0 and stopped.stdout == "Daemon stopped\n", stopped
    assert daemon.process.wait(timeout=10) == 0
    assert nothing_left.returncode == 0 and nothing_left.stdout == "Daemon is not running\n", nothing_left
    assert STOP_JOB not in journal_since(cursor)
    assert not user_unit.ever_started()


def test_a_hung_daemon_of_the_unit_is_killed_and_the_unit_restarted(user_unit):
    """A daemon that does not answer within 5 s is broken: the hotkey replaces it. systemd's daemon is killed
    and restarted through the unit (a hung daemon may never finish a SIGTERM stop)."""
    hung = user_unit.start()
    os.kill(hung, signal.SIGSTOP)  # holds its socket, never accepts again

    result = votype_default_root("toggle")

    assert result.returncode == 0, result
    assert "not responding" in result.stderr
    wait_gone(hung)
    new = user_unit.wait_answering()
    assert new != hung
    assert user_unit.active_state() == "active"
    assert status_reply()["systemd_managed"] is True


def test_toggle_with_no_daemon_on_the_default_root_starts_the_unit(user_unit):
    result = votype_default_root("toggle")

    assert result.returncode == 0, result
    assert user_unit.active_state() == "active"
    pid = user_unit.main_pid()
    assert daemon_protocol.peer_pid(DEFAULT_ROOT) == pid
    assert status_reply()["systemd_managed"] is True


def test_toggle_with_no_daemon_and_no_unit_installed_starts_votype_daemon_itself(default_root, real_desktop):
    """The default root, a running user manager, but no votype.service (votype run from a checkout): the
    hotkey runs `votype daemon` itself. Its tray needs the RealSession's display and session bus; HOME and
    XDG_RUNTIME_DIR stay the test user's, so the default root and the user manager are the real ones."""
    env = {**real_desktop.env, "HOME": str(Path.home()), "XDG_RUNTIME_DIR": os.environ["XDG_RUNTIME_DIR"]}
    env.pop("VOTYPE_ROOT", None)
    assert systemctl("cat", UNIT, check=False).returncode != 0  # not installed

    result = votype_cmd.run("toggle", env=env)

    try:
        assert result.returncode == 0, (result, (default_root / "daemon.log").read_text(errors="replace"))
        assert daemon_argv(default_root) == [*votype_cmd.DAEMON_ARGV, "--root", str(default_root), "daemon"]
        assert status_reply()["systemd_managed"] is False
    finally:
        assert votype_cmd.run("kill", env=env).returncode == 0


def test_toggle_with_no_daemon_on_another_root_starts_votype_daemon_itself(user_unit, real_desktop, tmp_path):
    """The hotkey's `votype daemon` runs with its tray, so in a desktop session (RealSession)."""
    root = tmp_path / "other-root"

    result = votype_cmd.run("--root", root, "toggle", env=real_desktop.env)

    try:
        assert result.returncode == 0, (result, (root / "daemon.log").read_text(errors="replace"))
        assert daemon_argv(root) == [*votype_cmd.DAEMON_ARGV, "--root", str(root), "daemon"]
        assert status_reply(root)["systemd_managed"] is False
        assert not user_unit.ever_started()
    finally:
        assert votype_cmd.run("--root", root, "kill", env=real_desktop.env).returncode == 0
    daemon_protocol.wait_socket_free(root)
