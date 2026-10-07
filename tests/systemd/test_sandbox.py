"""The systemd sandbox is what docker-sandbox/lib.sh says it is: checked from inside, by the test user."""

import os
import socket
import subprocess
from pathlib import Path

from tests.systemd.other_user import OTHER_UID, run_as_other
from tests.votype_cmd import REPO_ROOT

CAP_SYS_ADMIN = 21
TEST_USER = "sandbox"


def capability_masks(pid: str = "self") -> dict[str, int]:
    """CapInh/CapPrm/CapEff/CapBnd/CapAmb of a process, as bit masks."""
    lines = Path(f"/proc/{pid}/status").read_text().splitlines()
    return {key: int(value, 16) for key, value in (line.split(":\t") for line in lines if line.startswith("Cap"))}


def status_field(name: str, pid: str = "self") -> str:
    for line in Path(f"/proc/{pid}/status").read_text().splitlines():
        if line.startswith(f"{name}:"):
            return line.split(":", 1)[1].strip()
    raise KeyError(name)


def test_the_tests_run_as_the_unprivileged_test_user_under_its_user_manager():
    assert os.getuid() == 10001 and os.geteuid() == 10001
    assert capability_masks()["CapEff"] == 0 and capability_masks()["CapPrm"] == 0
    assert status_field("NoNewPrivs") == "1"
    assert subprocess.run(["systemctl", "--user", "is-system-running"], capture_output=True,
                          text=True).stdout.strip() == "running"
    cgroup = Path("/proc/self/cgroup").read_text()
    assert "/user@10001.service/" in cgroup, cgroup  # a transient service of the user manager


def test_systemd_is_pid_1_without_sys_admin():
    assert Path("/proc/1/comm").read_text().strip() == "systemd"
    assert not capability_masks("1")["CapBnd"] & (1 << CAP_SYS_ADMIN)
    assert not capability_masks()["CapBnd"] & (1 << CAP_SYS_ADMIN)


def test_every_process_is_confined_by_apparmor_when_the_host_has_it():
    enabled = Path("/sys/module/apparmor/parameters/enabled")
    if not enabled.exists() or enabled.read_text().strip() != "Y":
        return  # a host without AppArmor: nothing to confine with
    for pid in ("1", "self"):
        profile = Path(f"/proc/{pid}/attr/current").read_text().strip()
        assert profile.startswith("docker-default"), (pid, profile)


def test_no_network_but_loopback():
    assert sorted(os.listdir("/sys/class/net")) == ["lo"]
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(("192.0.2.1", 9))  # TEST-NET-1: needs a route out
        except OSError:
            return
    raise AssertionError("a route out of the container exists")


def test_source_and_root_filesystem_are_read_only():
    assert os.statvfs(REPO_ROOT).f_flag & os.ST_RDONLY
    assert os.statvfs("/").f_flag & os.ST_RDONLY
    assert os.statvfs("/tmp").f_flag & os.ST_NOEXEC


def test_a_second_real_user_runs_commands():
    result = run_as_other(["id", "-u"])

    assert result.returncode == 0 and result.stdout.strip() == str(OTHER_UID)
    assert OTHER_UID != os.getuid()
