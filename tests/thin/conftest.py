"""Shared fixtures for the tests in tests/thin. Nothing here imports votype: the tests run it as a process
(tests/votype_cmd.py).

Run them in the Docker sandbox:

    docker-sandbox/run-tests.sh
"""

import os
import sys
from pathlib import Path

import pytest

from tests.fake_http import closed_port_url, fake_service, held_service  # noqa: F401 - fixtures
from tests.real_session import real_desktop, tone, write_wav  # noqa: F401 - real_desktop: fixture (a RealSession)


@pytest.fixture
def recording(tmp_path) -> Path:
    return write_wav(tmp_path / "recording.wav", tone(0.5, 3000))


@pytest.fixture
def api_key_file(tmp_path) -> Path:
    path = tmp_path / "client_api_key"
    path.write_text("test-secret-key\n")
    return path


@pytest.fixture
def config_root(tmp_path) -> Path:
    return tmp_path / "config-root"


@pytest.fixture
def systemctl_log(tmp_path, monkeypatch, path_with) -> Path:
    """The fake systemctl first on PATH; returns the file its calls go to."""
    log = tmp_path / "systemctl.jsonl"
    monkeypatch.setenv("VOTYPE_FAKE_SYSTEMCTL_LOG", str(log))
    path_with(Path(__file__).resolve().parent / "fake_bin" / "systemd")
    return log


@pytest.fixture
def path_with(tmp_path, monkeypatch):
    """Factory: path_with(*dirs) sets PATH to exactly those dirs plus one holding only `python3`.

    The stand-in executables in tests/thin/fake_bin start with `#!/usr/bin/env python3`; putting the
    interpreter's own directory on PATH instead could bring in real tools (on a host /usr/bin also
    holds pw-record and systemctl).
    """
    python_bin = tmp_path / "python-bin"
    python_bin.mkdir()
    (python_bin / "python3").symlink_to(sys.executable)

    def use(*dirs):
        monkeypatch.setenv("PATH", os.pathsep.join(str(d) for d in (*dirs, python_bin)))

    return use
