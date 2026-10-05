"""The .deb package: built by scripts/build-deb.sh, inspected and run without installing it."""

import ast
import os
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

from votype import __version__
from votype.daemon import Status

REPO_ROOT = Path(__file__).resolve().parents[2]
BUILD_SCRIPT = REPO_ROOT / "scripts" / "build-deb.sh"
VERSION = "2.0.0~test1"
REQUIRED_DEPENDS = (
    "python3", "python3-gi", "gir1.2-gtk-3.0", "gir1.2-ayatanaappindicator3-0.1",
    "pipewire-bin", "xdotool", "x11-utils", "xclip", "libnotify-bin", "libglib2.0-bin", "libopencc1.1",
    "libopencc-data",
)
MAINTAINER_SCRIPTS = ("postinst", "prerm", "postrm")


@pytest.fixture(scope="module")
def deb(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("dist")
    result = subprocess.run(["bash", str(BUILD_SCRIPT), "--version", VERSION, "--out", str(out)],
                            capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr
    path = out / f"votype_{VERSION}_all.deb"
    assert path.is_file()
    assert result.stdout.strip().endswith(str(path))
    return path


@pytest.fixture(scope="module")
def extracted(deb, tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("candidate") / "root"
    subprocess.run(["dpkg-deb", "-x", str(deb), str(root)], check=True, timeout=60)
    return root


def control_field(deb: Path, name: str) -> str:
    return subprocess.run(["dpkg-deb", "-f", str(deb), name], check=True, capture_output=True,
                          text=True, timeout=30).stdout.strip()


def listing(deb: Path) -> dict[str, str]:
    """{path: "mode owner/group"} from `dpkg-deb -c`."""
    lines = subprocess.run(["dpkg-deb", "-c", str(deb)], check=True, capture_output=True,
                           text=True, timeout=30).stdout.splitlines()
    entries = {}
    for line in lines:
        mode, owner, _size, _date, _time, path = line.split(maxsplit=5)
        entries[path.removeprefix(".")] = f"{mode} {owner}"
    return entries


def extracted_argv_env(extracted: Path, home: Path, *args: str) -> tuple[list[str], dict[str, str]]:
    """The extracted package run the way the launcher does: system-style isolated sys.path."""
    env = {k: v for k, v in os.environ.items() if k not in ("VOTYPE_ROOT", "PYTHONPATH")}
    env.update(HOME=str(home), PYTHONPATH=str(extracted / "usr" / "share" / "votype"))
    return [sys.executable, "-s", "-P", "-m", "votype", *args], env


def run_extracted(extracted: Path, home: Path, *args: str) -> subprocess.CompletedProcess:
    argv, env = extracted_argv_env(extracted, home, *args)
    return subprocess.run(argv, cwd=home, env=env, capture_output=True, text=True, timeout=30)


def test_control_fields(deb):
    depends = [d.strip().split(" ")[0] for d in control_field(deb, "Depends").split(",")]

    assert control_field(deb, "Package") == "votype"
    assert control_field(deb, "Version") == VERSION
    assert control_field(deb, "Architecture") == "all"
    assert set(REQUIRED_DEPENDS) <= set(depends)
    assert "python3-requests" not in depends
    assert int(control_field(deb, "Installed-Size")) > 0


def test_depends_accept_alsa_utils_instead_of_pipewire(deb):
    """The recorder falls back to arecord when pw-record is missing (Legacy behaviour), so a machine with
    ALSA but no PipeWire can install the Package; apt still prefers pipewire-bin (bd voice_input-z3k)."""
    depends = control_field(deb, "Depends").split(",")
    alternatives = [[name.split()[0] for name in group.split("|")] for group in depends]

    assert ["pipewire-bin", "alsa-utils"] in alternatives


def test_files_and_modes(deb):
    entries = listing(deb)

    assert entries["/usr/bin/votype"] == "-rwxr-xr-x root/root"
    for path in ("/usr/share/votype/votype/cli.py", "/usr/share/votype/votype/__main__.py",
                 "/usr/share/votype/votype/resources/polish-system.txt",
                 "/usr/share/votype/votype/resources/terms.txt",
                 "/usr/share/votype/votype/resources/polish-phonemes.txt",
                 "/usr/share/votype/votype/resources/icons/mic-idle.svg",
                 "/usr/lib/systemd/user/votype.service", "/usr/share/doc/votype/copyright",
                 "/usr/share/doc/votype/changelog.gz", "/usr/share/man/man1/votype.1.gz"):
        assert entries[path] == "-rw-r--r-- root/root", path
    assert all(mode.split()[1] == "root/root" for mode in entries.values())


def test_only_runtime_files_are_shipped(deb):
    paths = listing(deb)

    assert not [p for p in paths if "__pycache__" in p or p.endswith(".pyc")]
    assert not [p for p in paths if "/tests/" in p or "test_" in p]
    parent_dirs = {"/", "/usr/", "/usr/share/", "/usr/share/doc/", "/usr/share/man/", "/usr/share/man/man1/",
                   "/usr/lib/", "/usr/lib/systemd/"}
    owned = ("/usr/bin/", "/usr/share/votype/", "/usr/share/doc/votype/", "/usr/lib/systemd/user/",
             "/usr/share/man/man1/votype.1.gz")
    assert [p for p in paths if p not in parent_dirs and not p.startswith(owned)] == []


@pytest.fixture(scope="module")
def control_area(deb, tmp_path_factory) -> dict[str, Path]:
    """The control area of the .deb, extracted: {name: path}."""
    out = tmp_path_factory.mktemp("control") / "DEBIAN"
    subprocess.run(["dpkg-deb", "--control", str(deb), str(out)], check=True, timeout=30)
    return {p.name: p for p in out.iterdir()}


def test_maintainer_scripts_manage_the_user_unit(deb, control_area):
    """debhelper's user-unit code: enable on install, reload + restart on install/upgrade so the
    running daemons run the new code, stop on remove, clean the enable links on purge."""
    scripts = {name: control_area[name].read_text() for name in MAINTAINER_SCRIPTS}

    assert set(control_area) == {"control", "md5sums", *MAINTAINER_SCRIPTS}
    assert all(control_area[name].stat().st_mode & 0o777 == 0o755 for name in MAINTAINER_SCRIPTS)
    assert "deb-systemd-helper --user enable votype.service >/dev/null || true" in scripts["postinst"]
    assert "deb-systemd-invoke --user daemon-reload >/dev/null || true" in scripts["postinst"]
    assert "deb-systemd-invoke --user restart votype.service >/dev/null || true" in scripts["postinst"]
    assert '[ "$1" = remove ]' in scripts["prerm"]
    assert "deb-systemd-invoke --user stop votype.service >/dev/null || true" in scripts["prerm"]
    assert "deb-systemd-helper --user purge votype.service >/dev/null || true" in scripts["postrm"]
    assert "init-system-helpers (>= 1.66~)" in control_field(deb, "Depends")


def test_a_failing_user_manager_never_fails_the_package(control_area):
    """dpkg must finish even when no user manager can be reached: every systemd helper call that is
    not an `if` condition ends in `|| true`. (Their behaviour is tested in the gate container.)"""
    calls = [line.strip() for name in MAINTAINER_SCRIPTS
             for line in control_area[name].read_text().splitlines()
             if "deb-systemd-" in line and not line.strip().startswith(("#", "if "))]

    assert len(calls) == 8
    assert [call for call in calls if not call.endswith("|| true")] == []
    for name in MAINTAINER_SCRIPTS:
        assert subprocess.run(["sh", "-n", str(control_area[name])], timeout=30).returncode == 0, name


def test_systemd_unit_runs_the_installed_command(extracted):
    unit = (extracted / "usr" / "lib" / "systemd" / "user" / "votype.service").read_text()

    assert "ExecStart=/usr/bin/votype daemon" in unit
    assert "WantedBy=graphical-session.target" in unit


def test_systemd_restarts_the_daemon_after_a_crash(extracted):
    """A daemon killed by a crash (or kill -9) comes back by itself, so the hotkey keeps working.
    The pre-release check proves it on the installed system (kill -9 -> new MainPID -> Super+R)."""
    unit = (extracted / "usr" / "lib" / "systemd" / "user" / "votype.service").read_text()

    assert "Restart=on-failure" in unit
    assert "RestartSec=" in unit


def tray_icons() -> dict[str, str]:
    """tray.ICONS as {Status member name: icon name}, read from the source (the sandbox has no gi)."""
    tree = ast.parse((REPO_ROOT / "votype" / "tray.py").read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "ICONS" for t in node.targets):
            return {key.attr: value.elts[0].value for key, value in zip(node.value.keys, node.value.values)}
    raise AssertionError("ICONS not found in votype/tray.py")


def test_every_status_has_a_tray_icon_in_the_package(deb):
    """Old TestTrayIconStatus::test_icon_state_transitions: recording, processing and polishing each
    show their own icon. A new Status without an icon, or an icon file missing from the package,
    would leave the tray stuck on the previous icon."""
    icons = tray_icons()
    shipped = listing(deb)

    assert set(icons) == {status.name for status in Status}
    assert len(set(icons.values())) == len(Status)
    for icon in icons.values():
        assert f"/usr/share/votype/votype/resources/icons/{icon}.svg" in shipped, icon


def test_launcher_finds_the_package_next_to_itself(extracted):
    launcher = extracted / "usr" / "bin" / "votype"

    assert launcher.stat().st_mode & stat.S_IXUSR
    text = launcher.read_text()
    assert "/usr/bin/python3 -s -P -m votype" in text
    assert "share/votype" in text


def test_extracted_package_reports_the_stamped_version(extracted, tmp_path):
    result = run_extracted(extracted, tmp_path, "--version")

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == f"votype {VERSION}"


def test_extracted_package_is_a_development_channel_on_its_explicit_root(extracted, tmp_path):
    root = tmp_path / "candidate-config"

    result = run_extracted(extracted, tmp_path, "--root", str(root), "status")

    assert result.stdout.splitlines()[0].startswith(f"root={root} channel=development ")


def test_status_shows_the_version_the_running_daemon_loaded(extracted, tmp_path):
    """After an upgrade a daemon that was not restarted still runs the old code; status must show it."""
    root = tmp_path / "config"
    key = tmp_path / "api_key"
    key.write_text("test-key")
    argv, env = extracted_argv_env(extracted, tmp_path, "--root", str(root), "daemon", "--no-tray",
                                   "--api-key-file", str(key))
    old_daemon = subprocess.Popen(argv, cwd=tmp_path, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    def current_status() -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, "-m", "votype", "--root", str(root), "status"], cwd=REPO_ROOT,
                              capture_output=True, text=True, timeout=30)

    try:
        deadline = time.monotonic() + 10
        status = current_status()
        while status.returncode != 0 and time.monotonic() < deadline:
            time.sleep(0.1)
            status = current_status()
    finally:
        old_daemon.terminate()
        old_daemon.wait(timeout=10)

    assert status.returncode == 0, status.stdout + status.stderr
    assert f"Daemon version: {VERSION} (this votype is {__version__}; restart the daemon)" in status.stdout


def test_extracted_package_refuses_production_root(extracted, tmp_path):
    production = tmp_path / ".config" / "voice-input"

    result = run_extracted(extracted, tmp_path, "--root", str(production), "status")

    assert result.returncode == 1
    assert "Production" in result.stderr
    assert not production.exists()


def test_rejects_an_invalid_version(tmp_path):
    result = subprocess.run(["bash", str(BUILD_SCRIPT), "--version", "2.0 bad", "--out", str(tmp_path)],
                            capture_output=True, text=True, timeout=60)

    assert result.returncode != 0
    assert not list(tmp_path.iterdir())
