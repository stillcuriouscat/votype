"""Config root: every path comes from one root, and Development never defaults to Production."""

import os
import subprocess
import sys
from pathlib import Path

from votype.config import ConfigRoot, resolve_config_root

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


def test_training_csv_lives_under_root(tmp_path):
    assert ConfigRoot(tmp_path).training_csv == tmp_path / "transcriptions.csv"


def _snapshot(directory: Path) -> dict:
    if not directory.exists():
        return {}
    return {
        str(p.relative_to(directory)): (p.stat().st_size, p.stat().st_mtime_ns)
        for p in directory.rglob("*")
    }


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
        [sys.executable, "-m", "pytest", "tests/thin", "--confcutdir=tests/thin", "-q",
         "-p", "no:cacheprovider", "-k", "not test_suite_leaves_production_config_untouched"],
        cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=300,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert _snapshot(home) == before
