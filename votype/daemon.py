"""The daemon core: single instance, hotkey toggle state machine, Recording state in memory only.

Headless by design. The GTK tray (votype.tray) only observes status changes, so the
socket server and state machine run and are tested without a display.

Single instance: the daemon binds an abstract Unix socket whose name derives from
the config root. A second daemon on the same root fails to bind; the kernel drops
the name the moment the daemon dies (even by SIGKILL), so it can restart at once.
Different roots (the default root, a Candidate's, each test's) get different names.
"""

import errno
import hashlib
import json
import logging
import os
import signal
import socket
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
import wave
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import NoReturn, Protocol

from votype import __version__, pipeline, recordings, settings
from votype.config import DEFAULT_CONFIG_ROOT, PACKAGE_DIR, ConfigRoot
from votype.recorder import RecorderError
from votype.reporting import Reporter

SOCKET_PREFIX = "votype-"
SOCKET_HASH_CHARS = 16
CLIENT_TIMEOUT_S = 5.0
KILL_TIMEOUT_S = 5.0  # `votype kill` waits this long for the daemon to exit after SIGTERM
KILL_POLL_S = 0.05
MAX_REQUEST_BYTES = 4096
ACCEPT_POLL_S = 0.2
MAX_RECORDING_BYTES = 10 * 1024 ** 3
MIN_WAV_BYTES = 44  # a WAV header with no audio
SYSTEMD_UNIT = "votype"
SYSTEMD_SERVICE = f"{SYSTEMD_UNIT}.service"
PROC_DIR = Path("/proc")
DAEMON_START_TIMEOUT_S = 30.0  # the old version's toggle waited as long for its daemon
DAEMON_START_POLL_S = 0.2
DAEMON_LOG_NAME = "daemon.log"

log = logging.getLogger(__name__)


class Status(str, Enum):
    IDLE = "idle"
    RECORDING = "recording"
    PROCESSING = "processing"
    POLISHING = "polishing"


BUSY_STATUSES = (Status.PROCESSING, Status.POLISHING)


class DaemonAlreadyRunning(Exception):
    pass


class DaemonNotRunning(Exception):
    pass


class DaemonNotResponding(Exception):
    """The daemon accepted the connection but did not reply in time (hung)."""

    def __init__(self, message: str, pid: int | None = None) -> None:
        super().__init__(message)
        self.pid = pid  # the process holding the socket, if it is this user's and not us


class DaemonStartFailed(Exception):
    """A daemon started in the background exited or did not answer in time."""


class ActiveRecording(Protocol):
    pid: int

    def stop(self) -> None: ...  # raises RecorderError if the recorder had already exited on its own


class Recorder(Protocol):
    def start(self, output: Path) -> ActiveRecording: ...


class Typer(Protocol):
    def type_text(self, text: str) -> None: ...


class Notifier(Protocol):
    def notify(self, message: str, urgent: bool = False) -> None: ...


# (Recording, on_polishing callback, type_text) -> None: runs the pipeline and types its final text
Transcriber = Callable[[Path, Callable[[], None], Callable[[str], None]], None]


@dataclass(frozen=True)
class Components:
    """Everything the daemon talks to; tests swap in fakes."""

    recorder: Recorder
    transcriber: Transcriber
    typer: Typer
    notifier: Notifier
    load_settings: Callable[[], settings.Settings | None]
    settings_page_url: str | None = None  # served by votype.settings_page; None when not running


def holds_audio(path: Path) -> bool:
    """True if the Recording file exists and has more than a WAV header."""
    return path.exists() and path.stat().st_size > MIN_WAV_BYTES


def failure_reporter(root: ConfigRoot, notifier: Notifier, secrets: tuple[str, ...] = ()) -> Reporter:
    """The pipeline's Reporter (log file + notification), notifying through the daemon's notifier."""
    return Reporter(root.error_log, notify=lambda _summary, body: notifier.notify(body, urgent=True),
                    secrets=secrets)


def pipeline_transcriber(root: ConfigRoot, api_key_file: Path | str | None, notifier: Notifier) -> Transcriber:
    """The real pipeline. Settings and the API key are read per Recording, so changes apply to the next one.

    `api_key_file` (`votype daemon --api-key-file`), when given, replaces the stored key file.

    The pipeline reports its own failures and types only when there is a final text.
    """

    def transcribe(recording: Path, on_polishing: Callable[[], None], type_text: Callable[[str], None]) -> None:
        current = settings.load(root)
        if current is None:
            raise ValueError(settings.SETUP_HINT)
        pipeline_settings = pipeline.settings_from(current, api_key_file)
        reporter = failure_reporter(root, notifier, secrets=(pipeline_settings.polishing.api_key,))
        pipeline.run(recording, pipeline_settings, root, reporter=reporter, on_polishing=on_polishing,
                     type_text=type_text)

    return transcribe


# --- starting a daemon (the hotkey with no daemon, or a hung one) -------------------

# systemd and the daemon. The installed package's votype.service runs `votype daemon` on the default root.
#   - A running (or hung) daemon is systemd's when its process is in votype.service's cgroup
#     (managed_by_systemd); then `votype kill` stops the unit first and a hung one is restarted
#     through the unit, so Restart= never fights us. Any other daemon gets SIGTERM / SIGKILL.
#   - With no daemon running, systemd starts the daemon (and `votype kill` stops the unit, which may be
#     about to restart a crashed one) when the root is the default root and votype.service is installed
#     (systemd_starts). Otherwise the hotkey runs `votype --root ROOT daemon` itself.

def managed_by_systemd(pid: int) -> bool:
    """Whether the process runs in votype.service's cgroup, where systemd keeps the unit's processes.

    /proc/PID/cgroup has one "ID:CONTROLLERS:PATH" line per hierarchy; for the unit's process the path ends
    in the unit (cgroup v2: "0::/user.slice/user-1000.slice/user@1000.service/app.slice/votype.service").
    Not INVOCATION_ID: processes started from a unit's children (a terminal, its shells) inherit it.
    """
    try:
        lines = (PROC_DIR / str(pid) / "cgroup").read_text(encoding="utf-8").splitlines()
    except OSError:
        return False
    return any(line.split(":", 2)[-1].rsplit("/", 1)[-1] == SYSTEMD_SERVICE for line in lines)


def systemd_starts(root: ConfigRoot) -> bool:
    """Whether systemd starts this root's daemon: the default root, and votype.service is installed."""
    if os.path.realpath(root.path) != os.path.realpath(DEFAULT_CONFIG_ROOT.expanduser()):
        return False
    try:
        found = subprocess.run(["systemctl", "--user", "cat", SYSTEMD_SERVICE], stdin=subprocess.DEVNULL,
                               capture_output=True, timeout=CLIENT_TIMEOUT_S, check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    return found.returncode == 0


def start_command(root: ConfigRoot) -> list[str]:
    """How to start the daemon for this root: the systemd user unit when systemd starts it (so systemd keeps
    managing it), `votype daemon` on the root otherwise."""
    if systemd_starts(root):
        return ["systemctl", "--user", "start", SYSTEMD_UNIT]
    return [sys.executable, "-m", "votype", "--root", str(root.path), "daemon"]


def restart_commands(hung_pid: int | None) -> list[list[str]] | None:
    """How to replace a daemon that does not answer. systemd's daemon: kill the unit's processes first (a hung
    daemon may never finish a SIGTERM shutdown, and systemd would wait TimeoutStopSec, 90 s), then restart
    the unit. None: kill the process holding the socket ourselves, then start_command."""
    if hung_pid is None or not managed_by_systemd(hung_pid):
        return None
    return [["systemctl", "--user", "kill", "--signal=SIGKILL", SYSTEMD_UNIT],
            ["systemctl", "--user", "restart", SYSTEMD_UNIT]]


def restart_in_background(root: ConfigRoot, hung_pid: int | None, timeout_s: float = DAEMON_START_TIMEOUT_S) -> None:
    """Replace a daemon that does not answer (it is broken) and wait until the new one answers.

    Raises DaemonStartFailed.
    """
    commands = restart_commands(hung_pid)
    if commands is not None:
        kill, restart = commands
        subprocess.run(kill, stdin=subprocess.DEVNULL, capture_output=True, timeout=CLIENT_TIMEOUT_S, check=False)
        start_in_background(root, timeout_s, restart)
        return
    if hung_pid is None:
        raise DaemonStartFailed("cannot tell which process holds the daemon socket; stop it by hand")
    try:
        os.kill(hung_pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    deadline = time.monotonic() + CLIENT_TIMEOUT_S
    while time.monotonic() < deadline:  # the kernel frees the socket name as the process dies
        try:
            send_command(root.path, "status")
        except DaemonNotRunning:
            start_in_background(root, timeout_s)
            return
        except (DaemonNotResponding, OSError):
            pass
        time.sleep(DAEMON_START_POLL_S)
    raise DaemonStartFailed(f"process {hung_pid} still holds the daemon socket after SIGKILL")


def start_in_background(root: ConfigRoot, timeout_s: float = DAEMON_START_TIMEOUT_S,
                        argv: list[str] | None = None) -> None:
    """Start the daemon for this root, detached, and wait until it answers; raise DaemonStartFailed.

    Its output goes to <root>/daemon.log (a systemd unit logs to the journal instead).
    """
    argv = argv or start_command(root)
    log_path = root.path / DAEMON_LOG_NAME
    where = f"`journalctl --user -u {SYSTEMD_UNIT}`" if argv[0] == "systemctl" else str(log_path)
    # The package the hotkey's votype runs from, whatever the current directory.
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(
        filter(None, (str(PACKAGE_DIR.parent), os.environ.get("PYTHONPATH"))))}
    try:
        root.path.mkdir(parents=True, exist_ok=True)
        output = open(log_path, "ab")
    except OSError as exc:
        output, where = subprocess.DEVNULL, f"no log: {log_path}: {exc.strerror or exc}"
    try:
        process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                                   env=env, start_new_session=True)
    except OSError as exc:
        raise DaemonStartFailed(f"cannot run {argv[0]}: {exc.strerror or exc}") from exc
    finally:
        if output is not subprocess.DEVNULL:
            output.close()
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            send_command(root.path, "status")
            return
        except (DaemonNotRunning, DaemonNotResponding, ConnectionError):
            pass  # ConnectionError: it bound its socket, then died before replying; its exit code says why
        code = process.poll()
        if code not in (None, 0):  # `systemctl start` exits 0 once the unit is started
            raise DaemonStartFailed(f"`{' '.join(argv)}` exited with code {code}; see {where}")
        time.sleep(DAEMON_START_POLL_S)
    raise DaemonStartFailed(f"no answer within {timeout_s:g} s; see {where}")


# --- socket ---------------------------------------------------------------------

def socket_name(root: Path) -> str:
    """Abstract socket name: NUL + "votype-" + first 16 hex chars of sha256(realpath(root))."""
    digest = hashlib.sha256(os.path.realpath(root).encode()).hexdigest()[:SOCKET_HASH_CHARS]
    return f"\0{SOCKET_PREFIX}{digest}"


def printable_socket_name(root: Path) -> str:
    return "@" + socket_name(root)[1:]


def bind_socket(root: Path) -> socket.socket:
    """Claim the single-instance socket for this root, or raise DaemonAlreadyRunning."""
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        listener.bind(socket_name(root))
    except OSError as exc:
        listener.close()
        if exc.errno == errno.EADDRINUSE:
            raise DaemonAlreadyRunning(
                f"a daemon is already running for config root {root} ({printable_socket_name(root)})"
            ) from exc
        raise
    listener.listen()
    return listener


def _peer_credentials(connection: socket.socket) -> tuple[int, int]:
    """(pid, uid) of the process at the other end of a connected Unix socket."""
    credentials = connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    pid, uid, _gid = struct.unpack("3i", credentials)
    return pid, uid


def peer_is_same_user(connection: socket.socket) -> bool:
    """Abstract sockets have no file permissions, so check the client's uid ourselves."""
    return _peer_credentials(connection)[1] == os.getuid()


def _daemon_pid(client: socket.socket) -> int | None:
    """The process holding the daemon socket a client is connected to: this user's, never this process."""
    try:
        pid, uid = _peer_credentials(client)
    except OSError:
        return None
    return pid if uid == os.getuid() and pid > 0 and pid != os.getpid() else None


def _read_line(connection: socket.socket) -> bytes | None:
    """The first line received; None when the peer hung up without sending a byte."""
    data = b""
    while b"\n" not in data and len(data) < MAX_REQUEST_BYTES:
        chunk = connection.recv(MAX_REQUEST_BYTES)
        if not chunk:
            break
        data += chunk
    return data.split(b"\n", 1)[0] if data else None


def _connect(client: socket.socket, root: Path) -> None:
    try:
        client.connect(socket_name(root))
    except (ConnectionRefusedError, FileNotFoundError) as exc:
        raise DaemonNotRunning(f"daemon not running for config root {root} (start it with `votype daemon`)") from exc


def send_command(root: Path, command: str) -> dict:
    """Send one command to the daemon for this root and return its reply."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(CLIENT_TIMEOUT_S)
        _connect(client, root)
        try:
            client.sendall(json.dumps({"command": command}).encode() + b"\n")
            reply = _read_line(client)
        except TimeoutError as exc:
            raise DaemonNotResponding(
                f"daemon for config root {root} is not responding (no reply within {CLIENT_TIMEOUT_S:g} s)",
                _daemon_pid(client),
            ) from exc
    if not reply:
        raise ConnectionError("daemon closed the connection without a reply")
    return json.loads(reply)


def daemon_pid(root: Path) -> int:
    """PID of the daemon holding this root's socket, from the kernel (SO_PEERCRED): a hung daemon is found too."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        _connect(client, root)
        credentials = client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    pid, uid, _gid = struct.unpack("3i", credentials)
    if uid != os.getuid():
        raise PermissionError(f"the socket of config root {root} belongs to another user (uid {uid})")
    return pid


def terminate(root: Path, pid: int, timeout_s: float = KILL_TIMEOUT_S) -> None:
    """SIGTERM the daemon and wait until its socket is free; raise DaemonNotResponding if it outlives timeout_s."""
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            bind_socket(root).close()
            return
        except DaemonAlreadyRunning:
            time.sleep(KILL_POLL_S)
    raise DaemonNotResponding(f"daemon (PID {pid}) for config root {root} did not stop within {timeout_s:g} s "
                              f"of SIGTERM")


# --- state machine ----------------------------------------------------------------

class Daemon:
    """Toggle state machine: idle -> recording -> processing -> polishing -> idle."""

    def __init__(self, root: ConfigRoot, components: Components,
                 max_recording_bytes: int = MAX_RECORDING_BYTES) -> None:
        self.root = root
        self._components = components
        self._max_recording_bytes = max_recording_bytes
        self._lock = threading.Lock()
        self._status = Status.IDLE
        self._active: ActiveRecording | None = None
        self._recording_path: Path | None = None
        self._recording_unsaved: str | None = None  # why the Recording could not go into the config root
        self._listeners: list[Callable[[Status], None]] = []

    def add_status_listener(self, listener: Callable[[Status], None]) -> None:
        self._listeners.append(listener)
        listener(self._status)

    def handle(self, request: dict) -> dict:
        command = request.get("command") if isinstance(request, dict) else None
        if command == "toggle":
            return self.toggle()
        if command == "start":
            return self.start()
        if command == "stop":
            return self.stop()
        if command == "status":
            return self.status()
        if command == "settings-page":
            return self.settings_page()
        return {"ok": False, "message": f"unknown command: {command!r}"}

    def status(self) -> dict:
        with self._lock:
            status, active = self._status, self._active
        try:
            model = settings.polishing_model_text(self._components.load_settings())
        except (sqlite3.Error, OSError) as exc:
            model = f"unknown ({exc})"
        return {
            "ok": True,
            "status": status.value,
            "version": __version__,
            "recorder_pid": active.pid if active else None,
            "polishing_model": model,
            "root": str(self.root.path),
            "systemd_managed": managed_by_systemd(os.getpid()),
        }

    def settings_page(self) -> dict:
        url = self._components.settings_page_url
        if url is None:
            return {"ok": False, "message": "this daemon does not serve the settings page"}
        return {"ok": True, "url": url}

    def toggle(self) -> dict:
        with self._lock:
            if self._status in BUSY_STATUSES:
                return self._refuse_busy_locked()
            if self._status == Status.RECORDING:
                return self._stop_locked()
            return self._start_locked()

    def start(self) -> dict:
        """`votype start`: start a Recording; refused while one is running or being processed."""
        with self._lock:
            if self._status in BUSY_STATUSES:
                return self._refuse_busy_locked()
            if self._status == Status.RECORDING:
                return self._refuse_locked("Already recording; stop it with `votype stop` or the hotkey")
            return self._start_locked()

    def stop(self) -> dict:
        """`votype stop`: stop the Recording and type its text; refused when nothing is being recorded."""
        with self._lock:
            if self._status != Status.RECORDING:
                return self._refuse_locked("No Recording in progress; start one with `votype start` or the hotkey")
            return self._stop_locked()

    def _refuse_busy_locked(self) -> dict:
        message = "Still processing the previous Recording; not starting a new one"
        self._components.notifier.notify(message)
        return {"ok": False, "status": self._status.value, "message": message}

    def _refuse_locked(self, message: str) -> dict:
        log.warning(message)
        self._components.notifier.notify(message, urgent=True)
        return {"ok": False, "status": self._status.value, "message": message}

    def _settings_refusal(self) -> str | None:
        """Why nothing can be recorded, already told to the user: no Settings yet (before Setup), or a
        settings database that cannot be read (reported: notification + errors.log). None to record."""
        try:
            if self._components.load_settings() is not None:
                return None
        except (sqlite3.Error, OSError) as exc:
            return failure_reporter(self.root, self._components.notifier).report(f"{exc}. Not recording.")
        self._components.notifier.notify(settings.SETUP_HINT, urgent=True)
        return settings.SETUP_HINT

    def shutdown(self) -> None:
        """Stop a running recorder so it never outlives the daemon."""
        with self._lock:
            if self._active is not None:
                try:
                    self._active.stop()
                except RecorderError as exc:
                    log.error("recorder at shutdown: %s", exc)
                self._active = None

    def _set_status_locked(self, status: Status) -> None:
        self._status = status
        log.info("status: %s", status.value)
        for listener in self._listeners:
            listener(status)

    def _set_status(self, status: Status) -> None:
        with self._lock:
            self._set_status_locked(status)

    def _start_locked(self) -> dict:
        refusal = self._settings_refusal()
        if refusal is not None:
            return {"ok": False, "status": self._status.value, "message": refusal}
        path, unsaved = self._new_recording_file()
        try:
            self._active = self._components.recorder.start(path)
        except RecorderError as exc:
            if path.exists() and path.stat().st_size == 0:
                path.unlink()  # nothing was recorded into the file made for it
            message = f"Recording failed to start: {exc}"
            log.error(message)
            self._components.notifier.notify(message, urgent=True)
            return {"ok": False, "status": self._status.value, "message": message}
        self._recording_path, self._recording_unsaved = path, unsaved
        self._set_status_locked(Status.RECORDING)
        return {"ok": True, "status": Status.RECORDING.value, "message": f"recording to {path}"}

    def _new_recording_file(self) -> tuple[Path, str | None]:
        """(a new Recording file in the config root, None), or a temporary file and why the root cannot be
        written (full disk, permissions): the text is still typed (decision 2026-10-05, 7a)."""
        try:
            self.root.path.mkdir(parents=True, exist_ok=True)
            path = recordings.new_recording_path(self.root.path)
            path.touch(exist_ok=False)
            return path, None
        except OSError as exc:
            descriptor, temporary = tempfile.mkstemp(prefix="votype-recording-", suffix=".wav",
                                                     dir=os.environ.get("XDG_RUNTIME_DIR") or None)
            os.close(descriptor)
            return Path(temporary), exc.strerror or str(exc)

    def _stop_locked(self) -> dict:
        active, self._active = self._active, None
        path, self._recording_path = self._recording_path, None
        unsaved, self._recording_unsaved = self._recording_unsaved, None
        try:
            active.stop()
        except RecorderError as exc:  # the Recording ended early (decision 2026-10-05, 8a): type what it holds
            reporter = failure_reporter(self.root, self._components.notifier)
            if not holds_audio(path):
                message = reporter.report(f"Recording failed: {exc}. Nothing was typed.")
                if unsaved is not None:
                    path.unlink(missing_ok=True)
                self._set_status_locked(Status.IDLE)
                return {"ok": False, "status": Status.IDLE.value, "message": message}
            reporter.report(f"Recording interrupted: {exc}. Typing what was recorded.")
        self._set_status_locked(Status.PROCESSING)
        threading.Thread(target=self._process, args=(path, unsaved), name="pipeline", daemon=True).start()
        return {"ok": True, "status": Status.PROCESSING.value, "message": "recording stopped, processing"}

    def _process(self, path: Path, unsaved: str | None) -> None:
        try:
            self._transcribe_and_type(path)
        except Exception as exc:  # thread boundary: always report and return to idle
            log.exception("pipeline crashed")
            failure_reporter(self.root, self._components.notifier).report(f"Internal error: {exc}")
        finally:
            if unsaved is not None:
                path.unlink(missing_ok=True)
                failure_reporter(self.root, self._components.notifier).report(
                    f"Recording not saved in {self.root.path}: {unsaved}.")
            self._set_status(Status.IDLE)
            recordings.enforce_retention(self.root.path, self._max_recording_bytes)

    def _transcribe_and_type(self, path: Path) -> None:
        """Run the pipeline, which types its text. Service failures are reported by the pipeline itself;
        only failures around it (empty Recording, unreadable settings or API key, typing) are reported here.
        """
        reporter = failure_reporter(self.root, self._components.notifier)
        if not holds_audio(path):
            reporter.report(f"Recording is empty: {path}. Nothing was typed.")
            return
        typed = []

        def type_text(text: str) -> None:
            typed.append(text)
            try:
                self._components.typer.type_text(text)
            except OSError as exc:
                reporter.report(f"Could not type the text ({exc}): {text}")

        try:
            self._components.transcriber(path, lambda: self._set_status(Status.POLISHING), type_text)
        except (OSError, ValueError, wave.Error, sqlite3.Error) as exc:
            consequence = "The text was typed." if typed else "Nothing was typed."
            reporter.report(f"Could not process {path.name}: {exc}. {consequence}")


# --- server -----------------------------------------------------------------------

def _serve_connection(connection: socket.socket, core: Daemon) -> None:
    with connection:
        connection.settimeout(CLIENT_TIMEOUT_S)
        try:
            if not peer_is_same_user(connection):
                log.warning("rejected a connection from another user")
                return
            line = _read_line(connection)
            if line is None:
                return  # the client hung up without a request (`votype kill` reading the daemon's PID)
            reply = core.handle(json.loads(line or b"null"))
        except (OSError, ValueError) as exc:
            reply = {"ok": False, "message": f"bad request: {exc}"}
        try:
            connection.sendall(json.dumps(reply, ensure_ascii=False).encode() + b"\n")
        except OSError as exc:
            log.warning("could not reply to client: %s", exc)


def _accept_loop(listener: socket.socket, core: Daemon, stopping: threading.Event) -> None:
    listener.settimeout(ACCEPT_POLL_S)
    while not stopping.is_set():
        try:
            connection, _ = listener.accept()
        except TimeoutError:
            continue
        except OSError:
            if stopping.is_set():
                return
            raise
        threading.Thread(target=_serve_connection, args=(connection, core), name="client", daemon=True).start()


_termination = threading.Event()


def catch_termination_signals() -> None:
    """Catch SIGTERM and SIGINT from the very start: the socket accepts `votype kill` as soon as it is
    bound, and a stop that arrives during the rest of the startup is honoured by the main loop."""
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda *_: _termination.set())


def termination_requested() -> bool:
    return _termination.is_set()


def wait_for_termination_signal() -> None:
    """Headless main loop: block until SIGTERM or SIGINT. Needs catch_termination_signals() first."""
    while not _termination.wait(0.5):
        pass


def serve(listener: socket.socket, core: Daemon, main_loop: Callable[[], None]) -> int:
    """Answer clients until `main_loop` returns, then stop any recorder and release the socket."""
    stopping = threading.Event()
    server = threading.Thread(target=_accept_loop, args=(listener, core, stopping), name="server", daemon=True)
    server.start()
    log.info("daemon ready: root=%s socket=%s", core.root.path, printable_socket_name(core.root.path))
    try:
        main_loop()
    finally:
        stopping.set()
        server.join(timeout=2)
        core.shutdown()
        listener.close()
    return 0


def exit_at_once(code: int) -> NoReturn:
    """End the daemon process now; call it after serve() stopped the recorder and released the socket.

    A stop drops the Recording being processed: its pipeline thread and the ASR and Polish requests in
    flight are abandoned, never awaited, so nothing is typed and no Training data row is written for it.
    A normal interpreter exit would wait for them: it joins the pipeline's ThreadPoolExecutor workers
    (concurrent.futures does so at exit), up to the ASR timeout. Only the log and the output are flushed.
    """
    logging.shutdown()
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(code)
