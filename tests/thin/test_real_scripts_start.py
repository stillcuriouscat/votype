"""The host-side real-service checks (tests/real/) start: the pre-release check runs them only on the host.

Regression (2026-10-05, pre-release check of dcc6a5c): a merge left tests/real/long_recordings.py
shadowing its `services` module with a local list, so the script died with UnboundLocalError before
checking anything and the pre-release check stopped at step 4. The sandbox never ran the script.
"""

import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = sorted(path.stem for path in (REPO_ROOT / "tests" / "real").glob("*.py")
                 if path.stem not in ("__init__", "services"))


def test_every_real_service_script_is_listed():
    assert SCRIPTS == ["asr_contract", "long_recordings", "phoneme_polish", "polish_contract"]


@pytest.mark.parametrize("script", SCRIPTS)
def test_real_service_script_builds_its_arguments(script):
    result = subprocess.run([sys.executable, "-m", f"tests.real.{script}", "--help"], cwd=REPO_ROOT,
                            capture_output=True, text=True, timeout=60)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "usage:" in result.stdout
