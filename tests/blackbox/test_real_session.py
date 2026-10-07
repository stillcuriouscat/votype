"""tests/real_session.py: what a RealSession records."""

import subprocess

from tests.real_session import BARRIER_APP, RealSession, wait_for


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
    """The barrier returns every notification sent before it, at once after the senders exited (none lost to
    dbus-monitor's output lag), in order, without the barriers themselves."""
    assert real_desktop.notifications_before_barrier() == []
    for body in ("first", "second\nline"):
        subprocess.run(["notify-send", "-a", "Votype", "Votype", body], env=real_desktop.env, check=True, timeout=10)

    assert [n.body for n in real_desktop.notifications_before_barrier()] == ["first", "second\nline"]
    assert [n.app_name for n in real_desktop.notifications()] == [BARRIER_APP, "Votype", "Votype", BARRIER_APP]
def test_the_barrier_returns_every_notification_sent_before_it_and_hides_its_own(real_desktop: RealSession):
    """notifications_after_barrier() is how a test reads what a votype that has exited reported: right after
    notify-send returns, dbus-monitor may not have written the call yet."""
    assert real_desktop.notifications_after_barrier() == []

    for body in ("first", "second\nline"):
        subprocess.run(["notify-send", "-a", "Votype", "Votype error", body], env=real_desktop.env, check=True,
                       timeout=10)
    seen = real_desktop.notifications_after_barrier()

    assert [(n.app_name, n.summary, n.body) for n in seen] == [
        ("Votype", "Votype error", "first"), ("Votype", "Votype error", "second\nline")]
    assert real_desktop.notifications_after_barrier() == seen  # the earlier barriers are not counted
