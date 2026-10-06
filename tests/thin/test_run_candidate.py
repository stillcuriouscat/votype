"""scripts/run-candidate.sh refuses a Candidate whose Depends the system does not satisfy, as dpkg -i would.

Depends is read the way dpkg reads it: comma-separated items, each satisfied when ANY of its "|"
alternatives is installed, and a version constraint in parentheses is honoured (the Candidate runs on the
system's python3 and tools, so it needs what `dpkg -i` would require). Bug voice_input-sb5: the script took
"pipewire-bin | alsa-utils" as one package name, so every .deb failed and tests/e2e/candidate_e2e.py
could not start.

The installed packages are a fake dpkg database ($DPKG_ADMINDIR/status), so no test depends on what the
sandbox image has installed. Nothing is installed: run-candidate.sh only extracts the .deb.
"""

import os
import re
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "run-candidate.sh"
VERSION = "2.0.0~test1"


def package_depends() -> str:
    """The Depends of the real Package, from packaging/control.in."""
    text = (REPO_ROOT / "packaging" / "control.in").read_text(encoding="utf-8")
    return re.search(r"^Depends: (.+)$", text, re.MULTILINE).group(1)


def build_deb(tmp_path: Path, depends: str) -> Path:
    tree = tmp_path / "tree"
    (tree / "DEBIAN").mkdir(parents=True)
    (tree / "DEBIAN" / "control").write_text(
        f"Package: votype\nVersion: {VERSION}\nArchitecture: all\nMaintainer: test <test@example.com>\n"
        f"Depends: {depends}\nDescription: run-candidate test package\n", encoding="utf-8")
    (tree / "usr" / "bin").mkdir(parents=True)
    (tree / "usr" / "bin" / "votype").write_text("#!/bin/sh\n", encoding="utf-8")
    deb = tmp_path / f"votype_{VERSION}_all.deb"
    subprocess.run(["dpkg-deb", "--root-owner-group", "--build", str(tree), str(deb)],
                   check=True, capture_output=True, timeout=60)
    return deb


def run_candidate(tmp_path: Path, depends: str, installed: dict[str, str]) -> subprocess.CompletedProcess:
    """Run run-candidate.sh (extract only) on a .deb with `depends`, with `installed` {package: version}."""
    admindir = tmp_path / "dpkg"
    admindir.mkdir()
    (admindir / "status").write_text("".join(
        f"Package: {name}\nStatus: install ok installed\nArchitecture: all\nVersion: {version}\n\n"
        for name, version in installed.items()), encoding="utf-8")
    env = {**os.environ, "DPKG_ADMINDIR": str(admindir), "VOTYPE_CANDIDATE_DIR": str(tmp_path / "candidates")}
    return subprocess.run(["bash", str(SCRIPT), str(build_deb(tmp_path, depends))],
                          env=env, capture_output=True, text=True, timeout=60)


def extracted(tmp_path: Path) -> bool:
    return (tmp_path / "candidates" / VERSION / "root" / "usr" / "bin" / "votype").is_file()


def test_real_depends_satisfied_by_second_alternative(tmp_path):
    """The bug as found: the Package's own Depends, with alsa-utils installed instead of pipewire-bin."""
    depends = package_depends()
    assert "pipewire-bin | alsa-utils" in depends
    names = {name for item in depends.split(",") for name in re.findall(r"^\s*([\w.+-]+)", item)}
    installed = {name: "99.0" for name in names - {"pipewire-bin"}} | {"alsa-utils": "1.2.9-1"}
    result = run_candidate(tmp_path, depends, installed)
    assert result.returncode == 0, result.stderr
    assert extracted(tmp_path)


def test_no_alternative_installed_fails_naming_the_item(tmp_path):
    result = run_candidate(tmp_path, "pipewire-bin | alsa-utils, xdotool, xclip", {"xdotool": "1:3.2-1"})
    assert result.returncode != 0
    assert "missing dependencies: pipewire-bin | alsa-utils, xclip (" in result.stderr
    assert "xdotool" not in result.stderr
    assert not extracted(tmp_path)


@pytest.mark.parametrize(("installed_version", "satisfied"), [("3.11.4-1", False), ("3.12.3-0ubuntu2", True)])
def test_version_constraint_is_honoured(tmp_path, installed_version, satisfied):
    result = run_candidate(tmp_path, "python3 (>= 3.12), xdotool",
                           {"python3": installed_version, "xdotool": "1:3.2-1"})
    if satisfied:
        assert result.returncode == 0, result.stderr
        assert extracted(tmp_path)
    else:
        assert result.returncode != 0
        assert "missing dependencies: python3 (>= 3.12) (" in result.stderr
        assert not extracted(tmp_path)
