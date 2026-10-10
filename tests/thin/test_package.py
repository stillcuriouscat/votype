"""The .deb package: built by scripts/build-deb.sh, inspected and run without installing it.

Nothing here imports votype: the package is read with dpkg-deb, its sources (a Python build) with ast, and
the extracted /usr/bin/votype runs as a process. Checks that depend on the build are chosen by the
package's Architecture: "all" is the Python build, "amd64" the Rust build (a draft until the Rust port
ships: RUST_RESOURCES is where its resources are expected).
"""

import ast
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

import pytest

from tests import settings_db, votype_cmd
from tests.fake_http import LONG_PRIMARY, asr_reply, polish_reply
from tests.transcribe_run import service_flags

REPO_ROOT = Path(__file__).resolve().parents[2]
BUILD_SCRIPT = REPO_ROOT / "scripts" / "build-deb.sh"
VERSION = "2.0.0~test1"
BUILD_TIMEOUT_S = 900  # a Rust build compiles
pytestmark = pytest.mark.timeout(BUILD_TIMEOUT_S + 60)  # the first test of the module waits for the build
EXEC_DIR_ENV = "VOTYPE_TEST_EXEC_DIR"  # a file system that allows exec (docker-sandbox/run-tests.sh)
REQUIRED_DEPENDS = (  # the tools votype runs and the libraries it loads, in every build
    "pipewire-bin", "xdotool", "x11-utils", "xclip", "libnotify-bin", "libglib2.0-bin", "libopencc1.1",
    "libopencc-data",
)
PYTHON_DEPENDS = ("python3", "python3-gi", "gir1.2-gtk-3.0", "gir1.2-ayatanaappindicator3-0.1")
MAINTAINER_SCRIPTS = ("postinst", "prerm", "postrm")
STATUS_ICONS = {"idle": "mic-idle", "recording": "mic-recording", "processing": "mic-processing",
                "polishing": "mic-polishing"}
RESOURCE_FILES = ("polish-system.txt", "terms.txt", "polish-phonemes.txt", "icons/mic-idle.svg")
PYTHON_PACKAGE = "/usr/share/votype/votype"
PYTHON_RESOURCES = f"{PYTHON_PACKAGE}/resources"
RUST_RESOURCES = "/usr/share/votype/resources"
RUST_INTERMEDIATE = re.compile(r"\.(rs|d|rlib|o)$|/Cargo\.[^/]*$|/target(/|$)")
SHADOWED = "SHADOWED"


@dataclass(frozen=True)
class Build:
    name: str  # "python" or "rust"
    resources: str  # the directory of polish-system.txt, terms.txt, ... and icons/


BUILDS = {"all": Build("python", PYTHON_RESOURCES), "amd64": Build("rust", RUST_RESOURCES)}


@pytest.fixture(scope="module")
def deb(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("dist")
    result = subprocess.run(["bash", str(BUILD_SCRIPT), "--version", VERSION, "--out", str(out)],
                            capture_output=True, text=True, timeout=BUILD_TIMEOUT_S)
    assert result.returncode == 0, result.stdout + result.stderr
    built = list(out.glob(f"votype_{VERSION}_*.deb"))
    assert len(built) == 1, built
    path = built[0]
    arch = control_field(path, "Architecture")
    assert arch in BUILDS, f"Architecture {arch!r} is neither the Python (all) nor the Rust (amd64) build"
    assert path.name == f"votype_{VERSION}_{arch}.deb"
    assert result.stdout.strip().endswith(str(path))
    return path


@pytest.fixture(scope="module")
def build(deb) -> Build:
    return BUILDS[control_field(deb, "Architecture")]


@pytest.fixture(scope="module")
def extracted(deb, tmp_path_factory) -> Path:
    """The package extracted where it can run: $VOTYPE_TEST_EXEC_DIR (the sandbox's /tmp is noexec)."""
    exec_dir = os.environ.get(EXEC_DIR_ENV)
    parent = Path(tempfile.mkdtemp(prefix="candidate-", dir=exec_dir)) if exec_dir else tmp_path_factory.mktemp("candidate")
    root = parent / "root"
    subprocess.run(["dpkg-deb", "-x", str(deb), str(root)], check=True, timeout=60)
    yield root
    shutil.rmtree(parent, ignore_errors=True)


def control_field(deb: Path, name: str) -> str:
    return subprocess.run(["dpkg-deb", "-f", str(deb), name], check=True, capture_output=True,
                          text=True, timeout=30).stdout.strip()


def preferred_depends(deb: Path) -> list[str]:
    """The first package name of every Depends item (the one before "|", which apt prefers)."""
    return [item.strip().split(" ")[0] for item in control_field(deb, "Depends").split(",")]


def listing(deb: Path) -> dict[str, str]:
    """{path: "mode owner/group"} from `dpkg-deb -c`."""
    lines = subprocess.run(["dpkg-deb", "-c", str(deb)], check=True, capture_output=True,
                           text=True, timeout=30).stdout.splitlines()
    entries = {}
    for line in lines:
        mode, owner, _size, _date, _time, path = line.split(maxsplit=5)
        entries[path.removeprefix(".")] = f"{mode} {owner}"
    return entries


def candidate_env(home: Path) -> dict[str, str]:
    """The test's environment for the extracted votype, with its own HOME and no root or Python path."""
    env = {k: v for k, v in os.environ.items() if k not in ("VOTYPE_ROOT", "PYTHONPATH")}
    env["HOME"] = str(home)
    return env


def run_extracted(extracted: Path, home: Path, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(votype_cmd.candidate_argv(extracted, *args), cwd=cwd or home, env=candidate_env(home),
                          capture_output=True, text=True, timeout=30)


def shlib_packages(binary: Path, workdir: Path) -> set[str]:
    """The packages of the shared libraries an ELF binary loads, as dpkg-shlibdeps finds them."""
    (workdir / "debian").mkdir(parents=True)
    (workdir / "debian" / "control").write_text("Source: votype\n\nPackage: votype\nArchitecture: any\n")
    result = subprocess.run(["dpkg-shlibdeps", "-O", f"-e{binary}"], cwd=workdir, capture_output=True, text=True,
                            timeout=60)
    assert result.returncode == 0, result.stderr
    depends = result.stdout.strip().removeprefix("shlibs:Depends=")
    return {item.strip().split(" ")[0] for item in depends.split(",") if item.strip()}


def test_control_fields(deb, build, extracted, tmp_path):
    depends = preferred_depends(deb)

    assert control_field(deb, "Package") == "votype"
    assert control_field(deb, "Version") == VERSION
    assert int(control_field(deb, "Installed-Size")) > 0
    assert set(REQUIRED_DEPENDS) <= set(depends)
    if build.name == "python":
        assert control_field(deb, "Architecture") == "all"
        assert set(PYTHON_DEPENDS) <= set(depends)
        assert "python3-requests" not in depends
    else:
        assert control_field(deb, "Architecture") == "amd64"
        assert shlib_packages(extracted / "usr" / "bin" / "votype", tmp_path) <= set(depends)
        assert "python3" not in depends


def test_depends_accept_alsa_utils_instead_of_pipewire(deb):
    """The recorder falls back to arecord when pw-record is missing (Legacy behaviour), so a machine with
    ALSA but no PipeWire can install the Package; apt still prefers pipewire-bin (bd voice_input-z3k)."""
    depends = control_field(deb, "Depends").split(",")
    alternatives = [[name.split()[0] for name in group.split("|")] for group in depends]

    assert ["pipewire-bin", "alsa-utils"] in alternatives


def test_files_and_modes(deb, build):
    entries = listing(deb)
    files = ["/usr/lib/systemd/user/votype.service", "/usr/share/doc/votype/copyright",
             "/usr/share/doc/votype/changelog.gz", "/usr/share/man/man1/votype.1.gz",
             *(f"{build.resources}/{name}" for name in RESOURCE_FILES)]
    if build.name == "python":
        files += [f"{PYTHON_PACKAGE}/cli.py", f"{PYTHON_PACKAGE}/__main__.py"]

    assert entries["/usr/bin/votype"] == "-rwxr-xr-x root/root"
    for path in files:
        assert entries.get(path) == "-rw-r--r-- root/root", path
    assert all(mode.split()[1] == "root/root" for mode in entries.values())


def test_only_runtime_files_are_shipped(deb, build):
    paths = listing(deb)

    assert not [p for p in paths if "/tests/" in p or "test_" in p]
    if build.name == "python":
        assert not [p for p in paths if "__pycache__" in p or p.endswith(".pyc")]
    else:
        assert not [p for p in paths if RUST_INTERMEDIATE.search(p)]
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


def assigned(tree: ast.Module, name: str) -> ast.expr:
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == name for t in node.targets):
            return node.value
    raise AssertionError(f"{name} not found")


def packaged_tray_icons(extracted: Path) -> dict[str, str]:
    """tray.ICONS of the packaged Python sources as {Status member name: icon name} (the sandbox has no gi)."""
    tree = ast.parse((extracted / PYTHON_PACKAGE.lstrip("/") / "tray.py").read_text())
    icons = assigned(tree, "ICONS")
    return {key.attr: value.elts[0].value for key, value in zip(icons.keys, icons.values)}


def packaged_statuses(extracted: Path) -> set[str]:
    """The member names of daemon.Status in the packaged Python sources."""
    tree = ast.parse((extracted / PYTHON_PACKAGE.lstrip("/") / "daemon.py").read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == "Status":
            return {target.id for item in node.body if isinstance(item, ast.Assign) for target in item.targets}
    raise AssertionError("class Status not found in the packaged daemon.py")


def test_every_status_has_a_tray_icon_in_the_package(deb, build, extracted):
    """Old TestTrayIconStatus::test_icon_state_transitions: recording, processing and polishing each
    show their own icon. A new Status without an icon, or an icon file missing from the package,
    would leave the tray stuck on the previous icon. Read from the package under test, not the checkout."""
    shipped = listing(deb)

    for icon in STATUS_ICONS.values():
        assert f"{build.resources}/icons/{icon}.svg" in shipped, icon
    if build.name == "python":
        icons, statuses = packaged_tray_icons(extracted), packaged_statuses(extracted)
        assert set(icons) == statuses
        assert len(set(icons.values())) == len(statuses)
        for icon in icons.values():
            assert f"{PYTHON_RESOURCES}/icons/{icon}.svg" in shipped, icon


@pytest.fixture
def shadowing_home(tmp_path) -> tuple[Path, Path]:
    """(cwd, HOME), each holding a votype package whose __main__ prints SHADOWED: the current directory and
    HOME's user site directory, the two places Python would import it from before the packaged one."""
    def shadow(directory: Path) -> None:
        package = directory / "votype"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("")
        (package / "__main__.py").write_text(f"print({SHADOWED!r})\n")

    cwd, home = tmp_path / "work", tmp_path / "home"
    home.mkdir()
    user_site = subprocess.run(["/usr/bin/python3", "-c", "import site; print(site.getusersitepackages())"],
                               env=candidate_env(home), capture_output=True, text=True, check=True,
                               timeout=30).stdout.strip()
    assert user_site.startswith(str(home)), user_site
    shadow(cwd)
    shadow(Path(user_site))
    for where in (cwd, tmp_path):  # control: a plain `python3 -m votype` does import each shadow
        plain = subprocess.run(["/usr/bin/python3", "-m", "votype"], cwd=where, env=candidate_env(home),
                               capture_output=True, text=True, timeout=30)
        assert plain.stdout.strip() == SHADOWED, (where, plain.stdout + plain.stderr)
    return cwd, home


def test_launcher_finds_the_package_next_to_itself(extracted, build, shadowing_home):
    launcher = extracted / "usr" / "bin" / "votype"
    cwd, home = shadowing_home

    result = run_extracted(extracted, home, "--version", cwd=cwd)

    assert launcher.stat().st_mode & stat.S_IXUSR
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == f"votype {VERSION}"
    if build.name == "python":
        text = launcher.read_text()
        assert "/usr/bin/python3 -s -P -m votype" in text
        assert "share/votype" in text
    else:
        assert launcher.read_bytes().startswith(b"\x7fELF")


def test_extracted_package_reports_the_stamped_version(extracted, tmp_path):
    result = run_extracted(extracted, tmp_path, "--version")

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == f"votype {VERSION}"


def test_extracted_package_runs_on_its_explicit_root(extracted, tmp_path):
    root = tmp_path / "candidate-config"

    result = run_extracted(extracted, tmp_path, "--root", str(root), "status")

    assert re.fullmatch(rf"root={re.escape(str(root))} socket=@votype-[0-9a-f]{{16}}",
                        result.stdout.splitlines()[0]), result.stdout


def test_status_shows_the_version_the_running_daemon_loaded(extracted, tmp_path):
    """After an upgrade a daemon that was not restarted still runs the old code; status must show it."""
    root = tmp_path / "config"
    key = tmp_path / "api_key"
    key.write_text("test-key")
    this_votype = votype_cmd.version()
    assert this_votype != VERSION
    old_daemon = subprocess.Popen(
        votype_cmd.candidate_argv(extracted, "--root", root, "daemon", "--no-tray", "--api-key-file", key),
        cwd=tmp_path, env=candidate_env(tmp_path), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL)

    try:
        deadline = time.monotonic() + 10
        status = votype_cmd.run("--root", root, "status")
        while status.returncode != 0 and time.monotonic() < deadline:
            time.sleep(0.1)
            status = votype_cmd.run("--root", root, "status")
    finally:
        old_daemon.terminate()
        old_daemon.wait(timeout=10)

    assert status.returncode == 0, status.stdout + status.stderr
    assert f"Daemon version: {VERSION} (this votype is {this_votype}; restart the daemon)" in status.stdout


@pytest.fixture
def installed_copy(extracted) -> Path:
    """A copy of the extracted package that a test may change, where it can run ($VOTYPE_TEST_EXEC_DIR)."""
    exec_dir = os.environ.get(EXEC_DIR_ENV)
    parent = Path(tempfile.mkdtemp(prefix="installed-copy-", dir=exec_dir))
    shutil.copytree(extracted, parent / "root", symlinks=True)
    yield parent / "root"
    shutil.rmtree(parent, ignore_errors=True)


def test_the_polish_prompt_is_read_from_the_installed_files(build, installed_copy, tmp_path, fake_service,
                                                            recording, api_key_file):
    """Prompts are files read at runtime, so they can be changed without a new build (global rule #80): the
    package's own polish-system.txt, changed after the build, is the prompt the Polish request carries."""
    prompt_file = installed_copy / build.resources.lstrip("/") / "polish-system.txt"
    original = prompt_file.read_text(encoding="utf-8")
    marker = "EDITED-AFTER-THE-BUILD 安装后改过的提示词"
    prompt_file.write_text(f"{marker}\n{original}", encoding="utf-8")
    primary, secondary = fake_service(asr_reply(LONG_PRIMARY)), fake_service(asr_reply("secondary"))
    polishing = fake_service(polish_reply("最终文本。"))
    root = tmp_path / "root"
    settings_db.write_rows(root, settings_db.all_on_rows(primary.base_url, secondary.base_url, polishing.base_url,
                                                         api_key_file))

    result = run_extracted(installed_copy, tmp_path, "--root", str(root), "transcribe", str(recording),
                           *service_flags(primary, secondary, polishing, api_key_file))

    assert result.returncode == 0, result.stdout + result.stderr
    assert len(polishing.requests) == 1
    system = polishing.requests[0].json()["messages"][0]["content"]
    assert system.startswith(f"{marker}\n{original.strip()}\n\n")


def test_rejects_an_invalid_version(tmp_path):
    result = subprocess.run(["bash", str(BUILD_SCRIPT), "--version", "2.0 bad", "--out", str(tmp_path)],
                            capture_output=True, text=True, timeout=60)

    assert result.returncode != 0
    assert not list(tmp_path.iterdir())


def test_rejects_a_rust_binary_without_a_version_slot(tmp_path):
    """The Rust build stamps the package version into the binary's version slot (src/version.rs); a file
    without exactly one slot is not a Rust votype, and no .deb is built around it."""
    not_votype = tmp_path / "not-votype"
    not_votype.write_bytes(b"\x7fELF no slot here")
    out = tmp_path / "out"

    result = subprocess.run(["bash", str(BUILD_SCRIPT), "--version", VERSION, "--out", str(out),
                             "--rust-binary", str(not_votype)], capture_output=True, text=True, timeout=60)

    assert result.returncode != 0
    assert "0 version slots" in result.stderr
    assert not out.exists()
