"""The real `votype --root R daemon` as a subprocess, for black-box tests (no votype import).

    daemon = start_daemon(root, out_dir)                    # `votype --root R daemon --no-tray`
    daemon = start_daemon(root, out_dir, env=session.env, tray=True)   # with its tray, in a RealSession
    daemon.status()  ->  "idle"
    daemon.stop()    ->  exit code (SIGTERM; SIGKILL after a timeout)

The daemon's stdout and stderr go to files in `out_dir`, never to a pipe nobody reads (a long log would
fill the pipe and block the daemon). It is ready when `votype --root R status` exits 0. Unless it runs
under strace, the process holding the root's socket must be the very process started (VOTYPE_CMD execs
votype, it does not fork it).
"""

import http.client
import json
import os
import signal
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from tests import daemon_protocol, votype_cmd

READY_TIMEOUT_S = 30.0
STOP_TIMEOUT_S = 10.0
RECORDER_NAMES = ("pw-record", "arecord")


def wait_until(predicate, timeout_s: float, what: str, interval_s: float = 0.05):
    deadline = time.monotonic() + timeout_s
    while True:
        value = predicate()
        if value:
            return value
        if time.monotonic() > deadline:
            raise AssertionError(f"{what}: not within {timeout_s} s")
        time.sleep(interval_s)


def proc_stat(pid: int) -> tuple[str, str, int] | None:
    """(comm, state, parent pid) of a process from /proc, or None when it is gone."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    name, rest = stat[stat.index("(") + 1:stat.rindex(")")], stat[stat.rindex(")") + 2:].split()
    return name, rest[0], int(rest[1])


def ancestors(pid: int) -> list[int]:
    """Parent, grandparent, ... of a process, up to init."""
    found = []
    while (stat := proc_stat(pid)) is not None and stat[2] > 0:
        pid = stat[2]
        found.append(pid)
    return found


def children(pid: int) -> list[int]:
    """PIDs of the live (not zombie) child processes of `pid`."""
    found = []
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit():
            stat = proc_stat(int(entry.name))
            if stat is not None and stat[2] == pid and stat[1] != "Z":
                found.append(int(entry.name))
    return sorted(found)


def status_of(root: Path, env: dict | None = None) -> str | None:
    """The daemon status `votype --root R status` prints ("idle", "recording", ...), None when it exits non-zero."""
    result = votype_cmd.run("--root", root, "status", env=env)
    if result.returncode != 0:
        return None
    for line in result.stdout.splitlines():
        if line.startswith("Daemon: "):
            return line.removeprefix("Daemon: ")
    raise AssertionError(f"`votype status` exited 0 without a Daemon line:\n{result.stdout}")


@dataclass
class DaemonProcess:
    root: Path
    process: subprocess.Popen
    stdout_file: Path
    stderr_file: Path
    env: dict | None
    pid: int | None = None  # the votype process (Popen.pid, or the traced child under strace)
    check_crash: bool = True  # the `daemons` fixture checks the exit for a crash

    def status(self) -> str | None:
        return status_of(self.root, self.env)

    def wait_status(self, wanted: str, timeout_s: float = 15.0) -> None:
        wait_until(lambda: self.status() == wanted, timeout_s, f"daemon status {wanted!r}")

    def send(self, command: str, timeout: float = daemon_protocol.CLIENT_TIMEOUT_S) -> dict:
        return daemon_protocol.send(self.root, command, timeout)

    def votype(self, *args: str, **run_args) -> subprocess.CompletedProcess:
        """Run `votype --root R ARGS...` with the daemon's environment."""
        run_args.setdefault("env", self.env)
        return votype_cmd.run("--root", self.root, *args, **run_args)

    def stdout(self) -> str:
        return self.stdout_file.read_text(encoding="utf-8", errors="replace")

    def stderr(self) -> str:
        return self.stderr_file.read_text(encoding="utf-8", errors="replace")

    def errors_log(self) -> str:
        """<root>/errors.log, "" when votype has not written it."""
        path = self.root / "errors.log"
        return path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""

    def recorder_pids(self) -> list[int]:
        """PIDs of the daemon's child processes that run a recorder (pw-record, arecord)."""
        return [pid for pid in children(self.pid) if (proc_stat(pid) or ("",))[0] in RECORDER_NAMES]

    def running(self) -> bool:
        return self.process.poll() is None

    def stop(self, timeout_s: float = STOP_TIMEOUT_S) -> int:
        """SIGTERM the daemon and wait; SIGKILL when it outlives `timeout_s`. Returns its exit code.

        Under strace the signal goes to votype itself; strace then exits with votype's exit code.
        """
        if self.process.poll() is None:
            try:
                os.kill(self.pid or self.process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                return self.process.wait(timeout_s)
            except subprocess.TimeoutExpired:
                self.process.kill()
        return self.process.wait(timeout_s)

    def assert_no_crash(self) -> None:
        """After it exited: no crash (see votype_cmd.crash)."""
        votype_cmd.assert_no_crash(self.process.returncode, self.stderr(), "votype daemon")


def start_daemon(root: Path, out_dir: Path, *, env: dict | None = None, tray: bool = False,
                 extra_args: tuple[str, ...] = (), fault: votype_cmd.Fault | None = None,
                 expect_ready: bool = True, ready_timeout_s: float = READY_TIMEOUT_S) -> DaemonProcess:
    """Start `votype --root ROOT daemon [--no-tray]`; with expect_ready, return once it answers `status`.

    `env` is the daemon's whole environment (default: this process's, without PYTHONPATH); the tray needs
    a display and a session bus (a RealSession's env).
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    stdout_file, stderr_file = out_dir / "daemon.stdout", out_dir / "daemon.stderr"
    with open(stdout_file, "wb") as stdout, open(stderr_file, "wb") as stderr:
        process = votype_cmd.popen("--root", root, "daemon", *([] if tray else ["--no-tray"]), *extra_args,
                                   env=env, fault=fault, stdout=stdout, stderr=stderr, start_new_session=True)
    daemon = DaemonProcess(Path(root), process, stdout_file, stderr_file, env)
    if not expect_ready:
        return daemon

    def ready() -> int | None:
        """The PID holding the socket once the daemon answers, if it is the started process or one it started
        (not another daemon already running on this root)."""
        if process.poll() is not None:
            raise AssertionError(f"the daemon exited ({process.returncode}) before it was ready:\n{daemon.stderr()}")
        if daemon.status() is None:
            return None
        try:
            holder = daemon_protocol.peer_pid(root)
        except daemon_protocol.DaemonNotRunning:
            return None
        return holder if holder == process.pid or process.pid in ancestors(holder) else None

    try:
        daemon.pid = wait_until(ready, ready_timeout_s, "daemon ready", interval_s=0.1)
        if fault is None:
            assert daemon.pid == process.pid, (
                f"the socket of {root} is held by PID {daemon.pid}, not by the started process {process.pid}: "
                f"VOTYPE_CMD must exec votype, not fork it")
    except BaseException:
        daemon.stop()
        kill_process_group(process)
        raise
    return daemon


TOKEN_HEADER = "X-Votype-Token"


@dataclass(frozen=True)
class SettingsPage:
    """The settings page of a running daemon, as a browser on this machine reaches it.

    `url` is what `votype --root R settings page` prints: http://127.0.0.1:PORT/?token=TOKEN.
    """

    url: str

    @property
    def host(self) -> str:
        return urlsplit(self.url).netloc

    @property
    def token(self) -> str:
        return parse_qs(urlsplit(self.url).query)["token"][0]

    def request(self, method: str, path: str, body: dict | bytes | None = None, *, token: bool = True,
                host: str | None = None, content_type: str = "application/json",
                timeout_s: float = 60.0) -> tuple[int, dict | str]:
        """(HTTP status, reply) of one request: the reply parsed as JSON when it is JSON, else text.

        Sends the page's Host header (or `host`) and, with `token`, the X-Votype-Token header.
        """
        parts = urlsplit(self.url)
        headers = {"Host": host or self.host}
        if token:
            headers[TOKEN_HEADER] = self.token
        data = None
        if body is not None:
            data = body if isinstance(body, bytes) else json.dumps(body).encode()
            headers["Content-Type"] = content_type
        connection = http.client.HTTPConnection(parts.hostname, parts.port, timeout=timeout_s)
        try:
            connection.request(method, path, body=data, headers=headers)
            response = connection.getresponse()
            payload = response.read().decode("utf-8", errors="replace")
            is_json = response.headers.get_content_type() == "application/json"
            return response.status, json.loads(payload) if is_json else payload
        finally:
            connection.close()

    def settings(self) -> dict:
        """GET /api/settings."""
        status, reply = self.request("GET", "/api/settings")
        assert status == 200, (status, reply)
        return reply

    def save(self, rows: dict[str, str]) -> tuple[int, dict]:
        """POST /api/save {"rows": rows}."""
        return self.request("POST", "/api/save", {"rows": rows})


def settings_page(daemon: DaemonProcess) -> SettingsPage:
    """The settings page of this daemon, from `votype --root R settings page`."""
    result = daemon.votype("settings", "page")
    assert result.returncode == 0, (result.stdout, result.stderr)
    return SettingsPage(result.stdout.strip())


def kill_process_group(process: subprocess.Popen) -> None:
    """SIGKILL everything left in the process group a start_new_session child leads."""
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


@pytest.fixture
def daemons(tmp_path):
    """Factory: daemons(root, **start_daemon_args) -> a ready DaemonProcess (output in tmp_path/daemon-N).

    Afterwards every daemon is stopped (SIGTERM), what is left of its process group killed, and each must
    have ended without a crash; set `check_crash = False` on one that a test makes crash on purpose.
    """
    started: list[DaemonProcess] = []

    def start(root: Path, **start_args) -> DaemonProcess:
        start_args.setdefault("out_dir", tmp_path / f"daemon-{len(started)}")
        started.append(start_daemon(root, **start_args))
        return started[-1]

    yield start
    crashed = []
    for daemon in started:
        daemon.stop()
        kill_process_group(daemon.process)
        if daemon.check_crash and votype_cmd.crash(daemon.process.returncode, daemon.stderr()):
            crashed.append(f"{daemon.root}: {votype_cmd.crash(daemon.process.returncode, daemon.stderr())}\n"
                           f"{daemon.stderr()}")
    assert not crashed, "\n".join(crashed)
