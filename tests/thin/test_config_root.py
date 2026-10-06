"""Config root: every path comes from one root; `--root`, else $VOTYPE_ROOT, else ~/.config/voice-input."""

import re
import subprocess
import sys
from pathlib import Path

import pytest

import votype
from votype import cli, daemon
from votype.config import ConfigRoot, resolve_config_root

REPO_ROOT = Path(__file__).resolve().parents[2]
PRODUCTION_DIR_NAME = Path(".config") / "voice-input"


def test_explicit_root_wins(tmp_path, monkeypatch):
    monkeypatch.setenv("VOTYPE_ROOT", str(tmp_path / "from-env"))

    assert resolve_config_root(tmp_path / "explicit") == tmp_path / "explicit"


def test_env_root_used_when_no_explicit(tmp_path, monkeypatch):
    monkeypatch.setenv("VOTYPE_ROOT", str(tmp_path / "from-env"))

    assert resolve_config_root(None) == tmp_path / "from-env"


def test_default_root_is_the_production_root(tmp_path, monkeypatch):
    """One way to run (user decision 2026-10-06): wherever the code lives, the default root is Production's."""
    monkeypatch.delenv("VOTYPE_ROOT", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))

    assert resolve_config_root(None) == tmp_path / PRODUCTION_DIR_NAME


@pytest.fixture
def home(tmp_path, monkeypatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("VOTYPE_ROOT", raising=False)
    return tmp_path


def test_source_run_uses_the_production_root_by_default(home, capsys):
    """The source checkout runs exactly as the installed package: same default root, no refusal."""
    exit_code = cli.main(["status"])

    first_line = capsys.readouterr().out.splitlines()[0]
    assert exit_code == 1  # no daemon runs on that root
    assert re.fullmatch(rf"root={re.escape(str(home / PRODUCTION_DIR_NAME))} socket=@votype-[0-9a-f]{{16}}",
                        first_line), first_line


def test_status_first_line_shows_root_and_socket(home, capsys):
    root = home / "dev-root"

    cli.main(["--root", str(root), "status"])

    first_line = capsys.readouterr().out.splitlines()[0]
    assert first_line == f"root={root} socket={daemon.printable_socket_name(root)}"


def test_version_comes_from_the_package(home):
    result = subprocess.run([sys.executable, "-m", "votype", "--version"],
                            cwd=REPO_ROOT, capture_output=True, text=True, timeout=30)

    assert result.returncode == 0
    assert result.stdout.strip() == f"votype {votype.__version__}"


def test_training_csv_lives_under_root(tmp_path):
    assert ConfigRoot(tmp_path).training_csv == tmp_path / "transcriptions.csv"
