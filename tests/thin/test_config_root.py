"""Config root: every path comes from one root; `--root`, else $VOTYPE_ROOT, else ~/.config/voice-input.

Black-box: votype runs only as a process (tests/votype_cmd.py); `votype status` prints the root it uses on
its first line ("root=R socket=@votype-<hash>", the socket name of tests/daemon_protocol.py).
"""

import csv
import re

import pytest

from tests import daemon_protocol, settings_db, votype_cmd
from tests.fake_http import asr_reply, polish_reply
from tests.thin.conftest import LONG_PRIMARY, tone, write_wav

PRODUCTION_DIR_NAME = ".config/voice-input"


def first_status_line(*args, env: dict) -> tuple[int, str]:
    """(exit code, first stdout line) of `votype [ARGS...] status` with this environment."""
    result = votype_cmd.run(*args, "status", env=env)
    return result.returncode, result.stdout.splitlines()[0]


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A private HOME with no $VOTYPE_ROOT: votype's default root is under it."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("VOTYPE_ROOT", raising=False)
    return home


def test_explicit_root_wins(tmp_path, monkeypatch):
    monkeypatch.setenv("VOTYPE_ROOT", str(tmp_path / "from-env"))

    _code, line = first_status_line("--root", tmp_path / "explicit", env=None)

    assert line.startswith(f"root={tmp_path / 'explicit'} "), line


def test_env_root_used_when_no_explicit(tmp_path, monkeypatch):
    monkeypatch.setenv("VOTYPE_ROOT", str(tmp_path / "from-env"))

    _code, line = first_status_line(env=None)

    assert line.startswith(f"root={tmp_path / 'from-env'} "), line


def test_default_root_is_the_production_root(home):
    """One way to run (user decision 2026-10-06): wherever the code lives, the default root is Production's."""
    _code, line = first_status_line(env=None)

    assert line.startswith(f"root={home / PRODUCTION_DIR_NAME} "), line


def test_source_run_uses_the_production_root_by_default(home):
    """The source checkout runs exactly as the installed package: same default root, no refusal."""
    exit_code, line = first_status_line(env=None)

    assert exit_code == 1  # no daemon runs on that root
    assert re.fullmatch(rf"root={re.escape(str(home / PRODUCTION_DIR_NAME))} socket=@votype-[0-9a-f]{{16}}",
                        line), line


def test_status_first_line_shows_root_and_socket(home):
    root = home / "dev-root"

    _code, line = first_status_line("--root", root, env=None)

    assert line == f"root={root} socket=@{daemon_protocol.socket_name(root)[1:]}"


def test_version_comes_from_the_package():
    """The version the build declares (docker-sandbox/run-tests.sh: VOTYPE_EXPECTED_VERSION, for this checkout
    __version__ in votype/__init__.py as scripts/build-deb.sh reads it), never asked of votype itself."""
    assert votype_cmd.EXPECTED_VERSION, (
        f"${votype_cmd.EXPECTED_VERSION_ENV} is not set: run the tests with docker-sandbox/run-tests.sh, and set "
        f"it with any other $VOTYPE_CMD")

    result = votype_cmd.run("--version")

    assert result.returncode == 0
    assert result.stdout.strip() == f"votype {votype_cmd.EXPECTED_VERSION}"


def test_training_csv_lives_under_root(home, tmp_path, fake_service, api_key_file):
    """The Training data row of a Recording goes to <root>/transcriptions.csv and nowhere else."""
    root = home / "root"
    primary = fake_service(asr_reply(LONG_PRIMARY))
    secondary = fake_service(asr_reply("secondary text"))
    polishing = fake_service(polish_reply("打好的字。"))
    settings_db.write_rows(root, settings_db.all_on_rows(primary.base_url, secondary.base_url, polishing.base_url,
                                                         api_key_file))
    recording = write_wav(tmp_path / "rec.wav", tone(0.5, 3000))

    result = votype_cmd.run("--root", root, "transcribe", recording, env=None)

    assert result.returncode == 0, result.stderr
    with open(root / "transcriptions.csv", encoding="utf-8", newline="") as f:
        header, *rows = list(csv.reader(f))
    assert header[0] == "timestamp" and len(rows) == 1, rows
    assert sorted(tmp_path.rglob("transcriptions.csv")) == [root / "transcriptions.csv"]
