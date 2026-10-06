"""tests/votype_cmd.py: how the votype under test is started, and its crash check."""

import json
import os
import subprocess
import sys

import pytest

from tests import settings_db, votype_cmd
from tests.votype_cmd import REPO_ROOT, Fault


def resolved_cmd(cmd: str | None, path: str) -> subprocess.CompletedProcess:
    """Import votype_cmd in a fresh interpreter with this VOTYPE_CMD and PATH; prints its VOTYPE as JSON."""
    env = {k: v for k, v in os.environ.items() if k != "VOTYPE_CMD"} | {"PATH": path}
    if cmd is not None:
        env["VOTYPE_CMD"] = cmd
    code = "import json; from tests import votype_cmd; print(json.dumps(votype_cmd.VOTYPE))"
    return subprocess.run([sys.executable, "-c", code], cwd=REPO_ROOT, env=env, capture_output=True, text=True,
                          timeout=30)


def test_argv_zero_is_an_absolute_executable():
    assert os.path.isabs(votype_cmd.VOTYPE[0]) and os.access(votype_cmd.VOTYPE[0], os.X_OK)
    assert votype_cmd.votype_argv("--root", REPO_ROOT, "status")[-3:] == ["--root", str(REPO_ROOT), "status"]


def test_votype_cmd_is_split_like_a_shell_and_found_on_the_path_it_started_with(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "python-for-votype").symlink_to(sys.executable)

    result = resolved_cmd("python-for-votype -m 'votype'", str(bin_dir))

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == [str(bin_dir / "python-for-votype"), "-m", "votype"]


def test_votype_cmd_unset_runs_the_package_with_this_interpreter():
    result = resolved_cmd(None, os.environ["PATH"])

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == [os.path.abspath(sys.executable), "-m", "votype"]


def test_a_votype_cmd_that_is_not_found_stops_the_run_at_once(tmp_path):
    result = resolved_cmd("no-such-votype --flag", str(tmp_path))

    assert result.returncode != 0
    assert "RuntimeError" in result.stderr and "'no-such-votype' is not an executable file" in result.stderr


def test_the_votype_under_test_never_sees_the_test_runners_pythonpath(tmp_path, monkeypatch):
    """PYTHONPATH comes before the standard library: a module there would shadow one votype imports.
    Children never inherit it."""
    shadow = tmp_path / "shadow"
    shadow.mkdir()
    (shadow / "argparse.py").write_text("print('SHADOWED')\nraise SystemExit(0)\n")
    monkeypatch.setenv("PYTHONPATH", str(shadow))

    assert "PYTHONPATH" not in votype_cmd.child_env()
    assert votype_cmd.child_env(keep_pythonpath=True)["PYTHONPATH"] == str(shadow)
    assert votype_cmd.run("--version").stdout.startswith("votype ")
    if votype_cmd.VOTYPE[1:] == ("-m", "votype"):  # only a Python votype can be shadowed
        assert votype_cmd.run("--version", keep_pythonpath=True).stdout == "SHADOWED\n"


@pytest.mark.parametrize(("returncode", "stderr", "why"), [
    (0, "", None),
    (1, "votype: daemon not running\n", None),
    (2, "usage: votype ...\nvotype: error: invalid choice\n", None),
    (3, "", "exit code 3"),
    (-9, "", "killed by signal 9"),
    (1, "Traceback (most recent call last):\n  File ...\nKeyError: 'x'\n", "Traceback"),
    (101, "thread 'main' panicked at src/main.rs:3:5:\n", "exit code 101"),
    (1, "thread 'main' panicked at src/main.rs:3:5:\n", "panicked at"),
])
def test_crash_check(returncode, stderr, why):
    found = votype_cmd.crash(returncode, stderr)

    assert (found is None) if why is None else (why in found)


@pytest.mark.parametrize(("script", "why"), [
    ("raise KeyError('x')", "Traceback"),
    ("import os, signal; os.kill(os.getpid(), signal.SIGKILL)", "killed by signal 9"),
    ("raise SystemExit(3)", "exit code 3"),
])
def test_run_fails_the_test_when_votype_crashes(monkeypatch, script, why):
    monkeypatch.setattr(votype_cmd, "VOTYPE", (sys.executable, "-c", script))

    with pytest.raises(AssertionError, match=why):
        votype_cmd.run("status")
    assert votype_cmd.run("status", check_crash=False).returncode != 0


def test_strace_makes_one_syscall_fail_for_votype(tmp_path):
    """strace starts votype and makes every opening of settings.db fail with EACCES: votype cannot read the
    Settings, while the same command without the fault can. (when=1 alone is not enough: SQLite retries a
    failed read-write open read-only.)"""
    root = tmp_path / "root"
    settings_db.write_rows(root, primary_asr="http://127.0.0.1:9/v1")
    fault = Fault("openat", "EACCES", tmp_path / "strace.txt", when="1+", path=root / "settings.db")

    faulted = votype_cmd.run("--root", root, "settings", "show", fault=fault)
    clean = votype_cmd.run("--root", root, "settings", "show")

    assert fault.injected() >= 1
    assert faulted.returncode == 1 and "primary-asr" not in faulted.stdout
    assert clean.returncode == 0 and "primary-asr = http://127.0.0.1:9/v1" in clean.stdout


def test_strace_injects_only_the_chosen_call(tmp_path):
    """when=2: the first open of the file succeeds, the second fails."""
    target = tmp_path / "target.txt"
    target.write_text("x")
    fault = Fault("openat", "ENOSPC", tmp_path / "strace.txt", when=2, path=target)
    argv = fault.wrap([sys.executable, "-c", f"open({str(target)!r}).close(); open({str(target)!r})"])

    result = subprocess.run(argv, capture_output=True, text=True, timeout=30)

    assert result.returncode == 1 and "OSError: [Errno 28]" in result.stderr
    assert fault.injected() == 1
