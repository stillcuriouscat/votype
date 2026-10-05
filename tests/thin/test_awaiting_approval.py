"""The list of old tests awaiting the user's approval to retire stays honest."""

import re
import subprocess
import sys
from pathlib import Path

from tests.thin.awaiting_approval import RETIRING

REPO_ROOT = Path(__file__).resolve().parents[2]


def collected_ids() -> list[str]:
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-o", "addopts=", "-p", "no:cacheprovider",
         "tests/thin", "tests/features"],
        cwd=REPO_ROOT, capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return [line.split("[", 1)[0] for line in result.stdout.splitlines() if "::" in line]


def test_every_retiring_test_names_a_collected_replacement():
    collected = set(collected_ids())

    missing = [entry.new for entry in RETIRING if entry.new not in collected]

    assert missing == []


def test_every_retiring_test_still_exists_unchanged_in_its_file():
    for entry in RETIRING:
        path, name = entry.old.split("::")
        source = (REPO_ROOT / path).read_text(encoding="utf-8")
        assert re.search(rf"^def {re.escape(name)}\(", source, re.M), entry.old


def test_each_old_test_is_listed_once():
    olds = [entry.old for entry in RETIRING]
    assert len(olds) == len(set(olds))
