"""The only place that builds the command line of the votype under test.

Black-box tests run any votype build (the Python package now, a Rust binary later) as a process:

    VOTYPE_CMD="/usr/bin/python3 -m votype"   # or "target/release/votype", or an extracted /usr/bin/votype

VOTYPE_CMD is split like a shell would (shlex); unset, it is this interpreter running the package from
the checkout (`python -m votype` with cwd = the repo root). Its argv[0] is resolved to an absolute path
once, at import, with the PATH the test run started with: tests later narrow PATH to stand-in tools.

VOTYPE_CMD must exec votype itself (no wrapper that forks): tests take Popen.pid as the votype process.

The children never inherit PYTHONPATH (the test runner's path must not leak into the votype under test)
unless a test asks for it. HOME is not changed here; a test that needs its own home sets it.

Every run is checked for a crash: an exit code outside {0, 1, 2} (2 = bad arguments), death by a signal,
or a Python traceback / Rust panic on stderr.
"""

import functools
import os
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
CMD_ENV = "VOTYPE_CMD"
DEFAULT_CMD = (sys.executable, "-m", "votype")
EXIT_CODES = frozenset({0, 1, 2})
CRASH_MARKERS = ("Traceback (most recent call last)", "panicked at")
DEFAULT_TIMEOUT_S = 30.0


def _resolve(argv: list[str]) -> tuple[str, ...]:
    """argv with argv[0] made absolute (abspath, not realpath: a venv's python must stay in its venv)."""
    if not argv:
        raise RuntimeError(f"${CMD_ENV} is empty")
    program = argv[0] if os.sep in argv[0] else shutil.which(argv[0])
    if program is None or not os.access(program, os.X_OK) or os.path.isdir(program):
        raise RuntimeError(f"${CMD_ENV}: {argv[0]!r} is not an executable file (PATH={os.environ.get('PATH')})")
    return (os.path.abspath(program), *argv[1:])


VOTYPE: tuple[str, ...] = _resolve(shlex.split(os.environ[CMD_ENV]) if os.environ.get(CMD_ENV) else list(DEFAULT_CMD))


def votype_argv(*args: str | os.PathLike) -> list[str]:
    """The command line running votype with these arguments."""
    return [*VOTYPE, *map(str, args)]


def candidate_argv(extracted: Path, *args: str | os.PathLike) -> list[str]:
    """The command line running an extracted .deb's own /usr/bin/votype (any build) with these arguments.

    It must sit on a file system that allows exec: the sandbox's /tmp is noexec, $VOTYPE_TEST_EXEC_DIR is not."""
    return [str(Path(extracted) / "usr" / "bin" / "votype"), *map(str, args)]


@functools.cache
def version() -> str:
    """The version the votype under test reports (`VOTYPE_CMD --version` prints "votype <version>")."""
    printed = run("--version").stdout.strip()
    assert printed.startswith("votype "), printed
    return printed.removeprefix("votype ")


def child_env(env: dict | None = None, *, keep_pythonpath: bool = False) -> dict:
    """The environment for a votype process: `env` (default: this process's), without PYTHONPATH."""
    child = dict(os.environ if env is None else env)
    if not keep_pythonpath:
        child.pop("PYTHONPATH", None)
    return child


@dataclass(frozen=True)
class Fault:
    """One syscall fault for strace to inject: `syscall` fails with `errno` (a name such as ENOSPC), or,
    with errno None, succeeds but returns only after `delay_exit_us` microseconds (strace's delay_exit=).

    `when` is strace's when= (the Nth matching call; "N+" from the Nth on); `path` limits the matching
    calls to the ones that touch that path (strace -P). strace's trace goes to `trace_file`.
    """

    syscall: str
    errno: str | None
    trace_file: Path
    when: int | str = 1
    path: Path | str | None = None
    delay_exit_us: int | None = None

    def __post_init__(self) -> None:
        if (self.errno is None) == (self.delay_exit_us is None):
            raise ValueError("a Fault has either an errno or a delay_exit_us")

    def wrap(self, argv: list[str]) -> list[str]:
        """argv run under strace (strace starts the process and follows its children)."""
        strace = shutil.which("strace")
        if strace is None:
            raise RuntimeError("strace is not installed")
        effect = f"error={self.errno}" if self.errno is not None else f"delay_exit={self.delay_exit_us}"
        injection = f"inject={self.syscall}:{effect}:when={self.when}"
        limit = ["-P", str(self.path)] if self.path is not None else []
        return [strace, "-f", "-o", str(self.trace_file), "-e", f"trace={self.syscall}", "-e", injection,
                *limit, "--", *argv]

    def injected(self) -> int:
        """How many calls strace made fail or delayed."""
        if not self.trace_file.exists():
            return 0
        marker = "(INJECTED)" if self.errno is not None else "(DELAYED)"
        return sum(1 for line in self.trace_file.read_text(errors="replace").splitlines() if marker in line)


def crash(returncode: int, stderr: str) -> str | None:
    """Why this exit counts as a crash, or None."""
    if returncode < 0:
        return f"killed by signal {-returncode}"
    if returncode not in EXIT_CODES:
        return f"exit code {returncode} (expected one of {sorted(EXIT_CODES)})"
    for marker in CRASH_MARKERS:
        if marker in stderr:
            return f"stderr has {marker!r}"
    return None


def assert_no_crash(returncode: int, stderr: str, what: str = "votype") -> None:
    why = crash(returncode, stderr)
    assert why is None, f"{what} crashed: {why}\n--- stderr ---\n{stderr}"


def run(*args: str | os.PathLike, env: dict | None = None, input: str | None = None,
        timeout: float = DEFAULT_TIMEOUT_S, cwd: Path | str | None = None, fault: Fault | None = None,
        keep_pythonpath: bool = False, check_crash: bool = True) -> subprocess.CompletedProcess:
    """Run `votype ARGS...` to its end; stdout and stderr as UTF-8 text. Fails the test on a crash."""
    argv = votype_argv(*args)
    if fault is not None:
        argv = fault.wrap(argv)
    result = subprocess.run(argv, cwd=cwd or REPO_ROOT, env=child_env(env, keep_pythonpath=keep_pythonpath),
                            input=input, capture_output=True, text=True, encoding="utf-8", errors="replace",
                            timeout=timeout, stdin=None if input is not None else subprocess.DEVNULL)
    if check_crash:
        assert_no_crash(result.returncode, result.stderr, f"votype {shlex.join(map(str, args))}")
    return result


def popen(*args: str | os.PathLike, env: dict | None = None, cwd: Path | str | None = None,
          fault: Fault | None = None, keep_pythonpath: bool = False, **popen_args) -> subprocess.Popen:
    """Start `votype ARGS...` (a daemon). Never pass stdout/stderr=PIPE unless the test reads them while it
    runs: a full pipe blocks votype."""
    argv = votype_argv(*args)
    if fault is not None:
        argv = fault.wrap(argv)
    popen_args.setdefault("stdin", subprocess.DEVNULL)
    return subprocess.Popen(argv, cwd=cwd or REPO_ROOT, env=child_env(env, keep_pythonpath=keep_pythonpath),
                            **popen_args)
