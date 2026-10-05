"""Config root: every path comes from one root, and Development never touches Production."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

import votype
from votype import cli
from votype.config import (
    INSTALLED_PACKAGE_DIR,
    ConfigRoot,
    ProductionRootRefused,
    is_installed,
    resolve_config_root,
    select_config_root,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
PRODUCTION_DIR_NAME = Path(".config") / "voice-input"


def test_explicit_root_wins(tmp_path, monkeypatch):
    monkeypatch.setenv("VOTYPE_ROOT", str(tmp_path / "from-env"))

    assert resolve_config_root(tmp_path / "explicit") == tmp_path / "explicit"


def test_env_root_used_when_no_explicit(tmp_path, monkeypatch):
    monkeypatch.setenv("VOTYPE_ROOT", str(tmp_path / "from-env"))

    assert resolve_config_root(None) == tmp_path / "from-env"


def test_development_default_is_not_production(tmp_path, monkeypatch):
    monkeypatch.delenv("VOTYPE_ROOT", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))

    root = resolve_config_root(None)

    assert root != tmp_path / PRODUCTION_DIR_NAME
    assert tmp_path / PRODUCTION_DIR_NAME not in root.parents


def test_installed_default_is_production_root(tmp_path, monkeypatch):
    monkeypatch.delenv("VOTYPE_ROOT", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))

    assert resolve_config_root(None, installed=True) == tmp_path / PRODUCTION_DIR_NAME


# --- installed or not -------------------------------------------------------------

def test_package_under_usr_share_votype_is_installed():
    assert is_installed(INSTALLED_PACKAGE_DIR / "votype")


def test_source_checkout_is_not_installed():
    assert not is_installed(REPO_ROOT / "votype")


def test_extracted_candidate_is_not_installed(tmp_path):
    assert not is_installed(tmp_path / "root" / "usr" / "share" / "votype" / "votype")


def test_this_test_run_is_not_installed():
    assert not is_installed()


# --- channel and guard ------------------------------------------------------------

@pytest.fixture
def home(tmp_path, monkeypatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("VOTYPE_ROOT", raising=False)
    return tmp_path


def test_source_run_is_development_channel(home):
    root = select_config_root(None, installed=False)

    assert root.channel == "development"
    assert root.path == home / ".config" / "votype-dev"


def test_installed_run_is_production_channel(home):
    root = select_config_root(None, installed=True)

    assert root.channel == "production"
    assert root.path == home / PRODUCTION_DIR_NAME


def test_installed_run_may_use_production_root_explicitly(home):
    root = select_config_root(home / PRODUCTION_DIR_NAME, installed=True)

    assert root.path == home / PRODUCTION_DIR_NAME


def test_source_run_refuses_explicit_production_root(home):
    with pytest.raises(ProductionRootRefused):
        select_config_root(home / PRODUCTION_DIR_NAME, installed=False)


def test_source_run_refuses_production_root_from_env(home, monkeypatch):
    monkeypatch.setenv("VOTYPE_ROOT", str(home / PRODUCTION_DIR_NAME))

    with pytest.raises(ProductionRootRefused):
        select_config_root(None, installed=False)


def test_source_run_refuses_a_directory_inside_production_root(home):
    with pytest.raises(ProductionRootRefused):
        select_config_root(home / PRODUCTION_DIR_NAME / "sub", installed=False)


def test_source_run_refuses_a_symlink_to_production_root(home):
    (home / PRODUCTION_DIR_NAME).mkdir(parents=True)
    alias = home / "alias"
    alias.symlink_to(home / PRODUCTION_DIR_NAME)

    with pytest.raises(ProductionRootRefused):
        select_config_root(alias, installed=False)


def test_source_run_accepts_a_sibling_with_the_same_prefix(home):
    root = select_config_root(home / ".config" / "voice-input-old", installed=False)

    assert root.channel == "development"


def test_cli_refuses_production_root_and_creates_nothing(home, capsys):
    production = home / PRODUCTION_DIR_NAME

    exit_code = cli.main(["--root", str(production), "settings", "show"])

    assert exit_code == 1
    assert "Production" in capsys.readouterr().err
    assert not production.exists()


def test_cli_refuses_production_root_from_env_before_running_the_command(home, monkeypatch, capsys):
    monkeypatch.setenv("VOTYPE_ROOT", str(home / PRODUCTION_DIR_NAME))

    exit_code = cli.main(["transcribe", str(home / "missing.wav")])

    err = capsys.readouterr().err
    assert exit_code == 1
    assert "Production" in err and "missing.wav" not in err


def test_status_first_line_shows_root_channel_and_socket(home, capsys):
    root = home / "dev-root"

    cli.main(["--root", str(root), "status"])

    first_line = capsys.readouterr().out.splitlines()[0]
    assert first_line.startswith(f"root={root} channel=development socket=@votype-")


def test_version_comes_from_the_package(home):
    result = subprocess.run([sys.executable, "-m", "votype", "--version"],
                            cwd=REPO_ROOT, capture_output=True, text=True, timeout=30)

    assert result.returncode == 0
    assert result.stdout.strip() == f"votype {votype.__version__}"


def test_training_csv_lives_under_root(tmp_path):
    assert ConfigRoot(tmp_path).training_csv == tmp_path / "transcriptions.csv"


SUITE_TIMEOUT_S = 300


def _snapshot(directory: Path) -> dict:
    if not directory.exists():
        return {}
    return {
        str(p.relative_to(directory)): (p.stat().st_size, p.stat().st_mtime_ns)
        for p in directory.rglob("*")
    }


@pytest.mark.timeout(SUITE_TIMEOUT_S + 30)  # it runs the whole suite, so it outgrows the per-test limit
def test_suite_leaves_production_config_untouched(tmp_path):
    """Run the whole votype suite under a fake HOME holding a Production config dir.

    Afterwards no file under the Production config dir was created or changed,
    and nothing at all was written to the fake home outside it.
    """
    home = tmp_path / "home"
    production = home / PRODUCTION_DIR_NAME
    production.mkdir(parents=True)
    (production / "transcriptions.csv").write_text("timestamp,audio_path\n")
    before = _snapshot(home)
    env = {k: v for k, v in os.environ.items() if k != "VOTYPE_ROOT"}
    env["HOME"] = str(home)

    result = subprocess.run(
        [sys.executable, "-m", "pytest", "tests/thin", "-q",
         "-p", "no:cacheprovider", "-k", "not test_suite_leaves_production_config_untouched"],
        cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=SUITE_TIMEOUT_S,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert _snapshot(home) == before
