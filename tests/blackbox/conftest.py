"""Fixtures for the black-box tests: votype runs only as a process (tests/votype_cmd.py); nothing here
imports votype (tests/blackbox/test_no_votype_import.py)."""

import pytest

from tests import votype_cmd
from tests.blackbox_daemon import daemons  # noqa: F401 - fixture
from tests.fake_http import closed_port_url, fake_service, held_service  # noqa: F401 - fixtures
from tests.real_session import real_desktop  # noqa: F401 - fixture


@pytest.fixture(scope="session", autouse=True)
def votype_starts():
    """The votype under test runs at all: `votype --version` exits 0."""
    result = votype_cmd.run("--version")
    assert result.returncode == 0 and result.stdout.startswith("votype "), (result.stdout, result.stderr)


@pytest.fixture(autouse=True)
def no_session_bus(monkeypatch):
    """A session bus address nobody listens on, so a real notify-send outside a RealSession fails at once
    instead of autolaunching a bus (as in tests/thin/conftest.py)."""
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/nonexistent/votype-test-no-session-bus")
