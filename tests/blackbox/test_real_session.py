"""tests/real_session.py: what a RealSession records."""

import os
import subprocess

from tests.real_session import BARRIER_APP, RealSession, real_session, stop_process_group, wait_for, x, xvfb_argv


def test_notifications_are_read_whole_even_when_the_body_spans_lines(real_desktop: RealSession):
    """votype's notifications have several lines ("Service failed to start\\n<why>"); a parser that skipped
    them would make every `notifications() == []` check pass for nothing."""
    for urgency, body in (("normal", "one line"), ("critical", "first line\nsecond line")):
        subprocess.run(["notify-send", "-a", "Votype", "-u", urgency, "Votype", body], env=real_desktop.env,
                       check=True, timeout=10)

    one, two = wait_for(lambda: len(real_desktop.notifications()) == 2 and real_desktop.notifications())
    assert (one.app_name, one.summary, one.body, one.urgency) == ("Votype", "Votype", "one line", "normal")
    assert (two.body, two.urgency) == ("first line\nsecond line", "critical")


def test_notifications_before_barrier_are_the_ones_sent_before_it(real_desktop: RealSession):
    """The barrier is how a test reads what a votype that has exited reported: right after notify-send returns,
    dbus-monitor may not have written the call yet. It returns every notification sent before it, at once
    after the senders exited, in order, without the barriers themselves (earlier ones included)."""
    assert real_desktop.notifications_before_barrier() == []
    for body in ("first", "second\nline"):
        subprocess.run(["notify-send", "-a", "Votype", "Votype error", body], env=real_desktop.env, check=True,
                       timeout=10)

    seen = real_desktop.notifications_before_barrier()

    assert [(n.app_name, n.summary, n.body) for n in seen] == [
        ("Votype", "Votype error", "first"), ("Votype", "Votype error", "second\nline")]
    assert [n.app_name for n in real_desktop.notifications()] == [BARRIER_APP, "Votype", "Votype", BARRIER_APP]
    assert real_desktop.notifications_before_barrier() == seen  # the earlier barriers are not counted


def test_a_session_under_a_chinese_path_reads_bodies_byte_for_byte(tmp_path):
    """Regression (2026-10-07): a session under a Chinese-named directory (a pytest-bdd scenario's tmp_path)
    failed with UnicodeDecodeError reading dbus-monitor's log, and a body's "\r\n" came back as "\n"."""
    with real_session(tmp_path / "中文场景" / "session") as session:
        body = "第一行\r\n第二行 é"
        subprocess.run(["notify-send", "-a", "Votype", "Votype", body], env=session.env, check=True, timeout=10)

        assert [n.body for n in session.notifications_before_barrier()] == [body]
def test_the_x_server_keeps_its_state_when_its_last_client_leaves():
    """Regression (flaky full runs 2026-10-07): Xvfb reset when the xprop polling for the window manager,
    its only client, disconnected, and the reset dropped metacity's connection still in its setup ("Unable
    to open X display"). A server that resets also deletes the root window's properties."""
    read_fd, write_fd = os.pipe()
    xvfb = subprocess.Popen(xvfb_argv(write_fd), pass_fds=(write_fd,), stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, start_new_session=True)
    os.close(write_fd)
    try:
        with os.fdopen(read_fd) as displayfd:
            env = {**os.environ, "DISPLAY": f":{displayfd.readline().strip()}"}
        subprocess.run(["xprop", "-root", "-f", "VOTYPE_TEST", "8s", "-set", "VOTYPE_TEST", "kept"], env=env,
                       check=True, timeout=10)  # the only client, gone when it returns

        assert x("xprop", "-root", "VOTYPE_TEST", env=env) == 'VOTYPE_TEST(STRING) = "kept"'
    finally:
        stop_process_group(xvfb)
