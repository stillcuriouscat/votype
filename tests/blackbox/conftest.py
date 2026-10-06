"""Fixtures for the black-box tests: votype runs only as a process (tests/votype_cmd.py); nothing here
imports votype (tests/blackbox/test_no_votype_import.py)."""

import pytest

from tests.fake_http import closed_port_url, fake_service, held_service  # noqa: F401 - fixtures


@pytest.fixture(autouse=True)
def no_session_bus(monkeypatch):
    """A session bus address nobody listens on, so a real notify-send outside a RealSession fails at once
    instead of autolaunching a bus (as in tests/thin/conftest.py)."""
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/nonexistent/votype-test-no-session-bus")
