"""tests/real_session.py: what a RealSession records."""

import subprocess

from tests.real_session import RealSession, wait_for


def test_notifications_are_read_whole_even_when_the_body_spans_lines(real_desktop: RealSession):
    """votype's notifications have several lines ("Service failed to start\\n<why>"); a parser that skipped
    them would make every `notifications() == []` check pass for nothing."""
    for urgency, body in (("normal", "one line"), ("critical", "first line\nsecond line")):
        subprocess.run(["notify-send", "-a", "Votype", "-u", urgency, "Votype", body], env=real_desktop.env,
                       check=True, timeout=10)

    one, two = wait_for(lambda: len(real_desktop.notifications()) == 2 and real_desktop.notifications())
    assert (one.app_name, one.summary, one.body, one.urgency) == ("Votype", "Votype", "one line", "normal")
    assert (two.body, two.urgency) == ("first line\nsecond line", "critical")
