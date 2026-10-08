"""Fixtures for the tests that need a real systemd user manager (docker-sandbox/run-tests.sh: the systemd sandbox).

The tests run as the test user, as a transient service of that user's manager. `user_unit` installs the
package's votype.service (packaging/votype.service) for the test user, with ExecStart running the votype
under test (VOTYPE_CMD) instead of /usr/bin/votype, and removes it afterwards. No test imports votype.
"""

import os
import shlex
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

from tests import daemon_protocol, votype_cmd
from tests.blackbox_daemon import daemons, wait_until  # noqa: F401 - fixture
from tests.fake_http import fake_service  # noqa: F401 - fixture
from tests.real_session import real_desktop  # noqa: F401 - fixture

UNIT = "votype.service"
PACKAGED_UNIT = votype_cmd.REPO_ROOT / "packaging" / UNIT
UNIT_DIR = Path.home() / ".config" / "systemd" / "user"  # the user's own units: no root needed
DEFAULT_ROOT = Path.home() / ".config" / "voice-input"  # what the unit's `votype daemon` serves
# One worker runs every test that uses the unit: there is one user manager and one default root.
UNIT_GROUP = pytest.mark.xdist_group("votype-user-unit")


def systemctl(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, timeout=30, check=check)


def unit_property(name: str) -> str:
    return systemctl("show", UNIT, "--property", name, "--value").stdout.strip()


def journal_cursor() -> str:
    """The cursor of the user journal's newest entry; journal_since() shows what came after it."""
    result = subprocess.run(["journalctl", "--user", "--lines=0", "--show-cursor", "--quiet"], capture_output=True,
                            text=True, timeout=30, check=True)
    return result.stdout.strip().removeprefix("-- cursor: ")


def journal_since(cursor: str) -> str:
    """What the user manager logged about votype.service after the cursor (its messages, one per line)."""
    subprocess.run(["journalctl", "--user", "--sync"], capture_output=True, timeout=30, check=False)
    return subprocess.run(["journalctl", "--user", f"--after-cursor={cursor}", "--output=cat", f"USER_UNIT={UNIT}"],
                          capture_output=True, text=True, timeout=30, check=True).stdout


def exec_start_with_votype_cmd() -> str:
    """The packaged ExecStart= with /usr/bin/votype replaced by VOTYPE_CMD, and --no-tray: the sandbox has
    no display for the tray (the tray's own tests run it in a RealSession)."""
    [line] = [line for line in PACKAGED_UNIT.read_text().splitlines() if line.startswith("ExecStart=")]
    program, *args = shlex.split(line.removeprefix("ExecStart="))
    assert program == "/usr/bin/votype", f"{PACKAGED_UNIT}: ExecStart= runs {program}, not /usr/bin/votype"
    argv = [*votype_cmd.VOTYPE, *args, "--no-tray"]
    return shlex.join(argv).replace("%", "%%").replace("$", "$$")  # no systemd specifiers or variables


@dataclass
class UserUnit:
    """votype.service of the test user's manager."""

    def start(self) -> int:
        """Start the unit and wait until its daemon answers; returns its main PID."""
        systemctl("start", UNIT)
        return self.wait_answering()

    def wait_answering(self, timeout_s: float = 30.0) -> int:
        """Wait until the unit's main process answers on the default root's socket; returns its PID."""
        def answering() -> int | None:
            pid = self.main_pid()
            if not pid or not answers(DEFAULT_ROOT):
                return None
            try:
                return pid if daemon_protocol.peer_pid(DEFAULT_ROOT) == pid else None
            except daemon_protocol.DaemonNotRunning:
                return None
        return wait_until(answering, timeout_s, "votype.service's daemon answers", interval_s=0.1)

    def active_state(self) -> str:
        return unit_property("ActiveState")

    def main_pid(self) -> int:
        return int(unit_property("MainPID") or 0)

    def ever_started(self) -> bool:
        """Whether the unit ran since it was installed (systemd gives every run an invocation ID)."""
        return bool(unit_property("InvocationID"))


@pytest.fixture
def default_root():
    """The test user's default root, under a running user manager; removed afterwards (a test that left a
    daemon on it stops it first)."""
    if not os.environ.get("XDG_RUNTIME_DIR"):
        pytest.fail("no systemd user manager: run the tests with docker-sandbox/run-tests.sh")
    state = systemctl("is-system-running", check=False).stdout.strip()
    if state != "running":  # "degraded": a unit an earlier test left failed
        failed = systemctl("--failed", "--no-legend", check=False).stdout
        pytest.fail(f"the user manager is {state!r}, not running; failed units:\n{failed}")
    assert not DEFAULT_ROOT.exists(), f"{DEFAULT_ROOT} is left over from another test"
    yield DEFAULT_ROOT
    if DEFAULT_ROOT.exists():
        daemon_protocol.wait_socket_free(DEFAULT_ROOT)
        shutil.rmtree(DEFAULT_ROOT)


@pytest.fixture
def user_unit(default_root):
    """votype.service installed for the test user (stopped); removed afterwards."""
    UNIT_DIR.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(PACKAGED_UNIT, UNIT_DIR / UNIT)
    drop_in = UNIT_DIR / f"{UNIT}.d"
    drop_in.mkdir(exist_ok=True)
    (drop_in / "50-votype-cmd.conf").write_text(
        "[Service]\n"
        "ExecStart=\n"
        f"ExecStart={exec_start_with_votype_cmd()}\n"
        f"WorkingDirectory={votype_cmd.REPO_ROOT}\n")
    systemctl("daemon-reload")
    try:
        yield UserUnit()
    finally:
        systemctl("stop", UNIT, check=False)
        systemctl("reset-failed", UNIT, check=False)
        shutil.rmtree(UNIT_DIR / f"{UNIT}.d")
        (UNIT_DIR / UNIT).unlink()
        systemctl("daemon-reload")


def votype_default_env() -> dict:
    """The environment of a votype on the default root: this test's, without VOTYPE_ROOT."""
    env = votype_cmd.child_env()
    env.pop("VOTYPE_ROOT", None)
    return env


def votype_default_root(*args: str, **run_args) -> subprocess.CompletedProcess:
    """`votype ARGS...` on the default root: no --root, no VOTYPE_ROOT."""
    return votype_cmd.run(*args, env=votype_default_env(), **run_args)


def answers(root: Path) -> bool:
    """Whether a daemon answers `status` on the root's socket."""
    try:
        daemon_protocol.send(root, "status")
    except (daemon_protocol.DaemonNotRunning, ConnectionError, TimeoutError):
        return False
    return True


def daemon_argv(root: Path) -> list[str]:
    """The argv of the process holding the root's socket, as the kernel has it (/proc/<pid>/cmdline)."""
    pid = daemon_protocol.peer_pid(root)
    return Path(f"/proc/{pid}/cmdline").read_bytes().decode().split("\0")[:-1]


def process_gone(pid: int) -> bool:
    """Whether the process exited and was reaped (or is a zombie its parent has not reaped yet)."""
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except OSError:
        return True
    return state == "Z"


def wait_gone(pid: int, timeout_s: float = 10.0) -> None:
    wait_until(lambda: process_gone(pid), timeout_s, f"process {pid} exits")
