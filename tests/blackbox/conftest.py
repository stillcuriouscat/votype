"""Fixtures for the black-box tests: votype runs only as a process (tests/votype_cmd.py); nothing here
imports votype (tests/blackbox/test_no_votype_import.py). The rules for every run are in tests/conftest.py."""

from tests.blackbox_daemon import daemons  # noqa: F401 - fixture
from tests.fake_http import closed_port_url, fake_service, held_service  # noqa: F401 - fixtures
from tests.real_session import real_desktop  # noqa: F401 - fixture
