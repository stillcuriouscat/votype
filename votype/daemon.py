"""The daemon core: single instance, hotkey toggle state machine, Recording state in memory only.

Headless by design. The GTK tray (votype.tray) only observes status changes, so the
socket server and state machine run and are tested without a display.

Single instance: the daemon binds an abstract Unix socket whose name derives from
the config root. A second daemon on the same root fails to bind; the kernel drops
the name the moment the daemon dies (even by SIGKILL), so it can restart at once.
Different roots (Production, Development, each test) get different names.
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
from typing import Protocol

from votype import __version__, pipeline, recordings, settings
from votype.config import PACKAGE_DIR, PRODUCTION_CONFIG_ROOT, ConfigRoot
from votype.recorder import RecorderError
from votype.reporting import Reporter

SOCKET_PREFIX = "votype-"
SOCKET_HASH_CHARS = 16
CLIENT_TIMEOUT_S = 5.0
MAX_REQUEST_BYTES = 4096
ACCEPT_POLL_S = 0.2
MAX_RECORDING_BYTES = 10 * 1024 ** 3
MIN_WAV_BYTES = 44  # a WAV header with no audio
SYSTEMD_UNIT = "votype"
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


# (Recording, on_polishing callback) -> final text
Transcriber = Callable[[Path, Callable[[], None]], str]


@dataclass(frozen=True)
class Components:
    """Everything the daemon talks to; tests swap in fakes."""

    recorder: Recorder
    transcriber: Transcriber
    typer: Typer
    notifier: Notifier
    polishing_model: Callable[[], str]
    check_settings: Callable[[], object] = lambda: None  # raises settings.SettingsDamaged: refuse to record


def holds_audio(path: Path) -> bool:
    """True if the Recording file exists and has more than a WAV header."""
    return path.exists() and path.stat().st_size > MIN_WAV_BYTES


def failure_reporter(root: ConfigRoot, notifier: Notifier, secrets: tuple[str, ...] = ()) -> Reporter:
    """The pipeline's Reporter (log file + notification), notifying through the daemon's notifier."""
    return Reporter(root.error_log, notify=lambda _summary, body: notifier.notify(body, urgent=True),
                    secrets=secrets)


def pipeline_transcriber(root: ConfigRoot, api_key_file: Path, notifier: Notifier) -> Transcriber:
    """The real pipeline. Settings and the API key are read per Recording, so changes apply to the next one.

    The pipeline reports its own failures; the returned text is empty when there is nothing to type.
    """

    def transcribe(recording: Path, on_polishing: Callable[[], None]) -> str:
        current = settings.load(root)
        pipeline_settings = pipeline.settings_from(current, api_key_file)
        reporter = failure_reporter(root, notifier, secrets=(pipeline_settings.polishing.api_key,))
        return pipeline.run(recording, pipeline_settings, root, reporter=reporter,
                            on_polishing=on_polishing).final_text

    return transcribe


def stored_polishing_model(root: ConfigRoot) -> Callable[[], str]:
    return lambda: settings.load(root).polishing_model


def stored_settings_check(root: ConfigRoot) -> Callable[[], object]:
    return lambda: settings.load(root)


# --- starting a daemon (the hotkey with no daemon, or a hung one) -------------------

def _runs_as_systemd_unit(root: ConfigRoot) -> bool:
    """The installed package's Production root: its daemon is the systemd user unit."""
    return root.installed and os.path.realpath(root.path) == os.path.realpath(PRODUCTION_CONFIG_ROOT.expanduser())


def start_command(root: ConfigRoot) -> list[str]:
    """How to start the daemon for this root: the systemd user unit for the installed package's Production
    root (so systemd keeps managing it), `votype daemon` on the root for anything else."""
    if _runs_as_systemd_unit(root):
        return ["systemctl", "--user", "start", SYSTEMD_UNIT]
    return [sys.executable, "-m", "votype", "--root", str(root.path), "daemon"]


def restart_commands(root: ConfigRoot) -> list[list[str]] | None:
    """How to replace a daemon that does not answer. The systemd unit: kill its processes first (a hung daemon
    may never finish a SIGTERM shutdown, and systemd would wait TimeoutStopSec, 90 s), then restart it.
    None: kill the process holding the socket ourselves, then start_command."""
    if not _runs_as_systemd_unit(root):
        return None
    return [["systemctl", "--user", "kill", "--signal=SIGKILL", SYSTEMD_UNIT],
            ["systemctl", "--user", "restart", SYSTEMD_UNIT]]


def restart_in_background(root: ConfigRoot, hung_pid: int | None, timeout_s: float = DAEMON_START_TIMEOUT_S) -> None:
    """Replace a daemon that does not answer (it is broken) and wait until the new one answers.

    Raises DaemonStartFailed.
    """
    commands = restart_commands(root)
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
        except (DaemonNotRunning, DaemonNotResponding):
            pass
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


def _read_line(connection: socket.socket) -> bytes:
    data = b""
    while b"\n" not in data and len(data) < MAX_REQUEST_BYTES:
        chunk = connection.recv(MAX_REQUEST_BYTES)
        if not chunk:
            break
        data += chunk
    return data.split(b"\n", 1)[0]


def send_command(root: Path, command: str) -> dict:
    """Send one command to the daemon for this root and return its reply."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(CLIENT_TIMEOUT_S)
        try:
            client.connect(socket_name(root))
        except (ConnectionRefusedError, FileNotFoundError) as exc:
            raise DaemonNotRunning(
                f"daemon not running for config root {root} (start it with `votype daemon`)"
            ) from exc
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
        if command == "status":
            return self.status()
        return {"ok": False, "message": f"unknown command: {command!r}"}

    def status(self) -> dict:
        with self._lock:
            status, active = self._status, self._active
        try:
            model = self._components.polishing_model()
        except (sqlite3.Error, OSError) as exc:
            model = f"unknown ({exc})"
        return {
            "ok": True,
            "status": status.value,
            "version": __version__,
            "recorder_pid": active.pid if active else None,
            "polishing_model": model,
            "root": str(self.root.path),
            "channel": self.root.channel,
        }

    def toggle(self) -> dict:
        with self._lock:
            if self._status in BUSY_STATUSES:
                message = "Still processing the previous Recording; not starting a new one"
                self._components.notifier.notify(message)
                return {"ok": False, "status": self._status.value, "message": message}
            if self._status == Status.RECORDING:
                return self._stop_locked()
            return self._start_locked()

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
        try:
            self._components.check_settings()
        except settings.SettingsDamaged as exc:
            message = failure_reporter(self.root, self._components.notifier).report(f"{exc}. Not recording.")
            return {"ok": False, "status": self._status.value, "message": message}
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
        """Run the pipeline and type its text. Service failures are reported by the pipeline itself;
        only failures around it (empty Recording, unreadable settings or API key, typing) are reported here.
        """
        reporter = failure_reporter(self.root, self._components.notifier)
        if not holds_audio(path):
            reporter.report(f"Recording is empty: {path}. Nothing was typed.")
            return
        try:
            text = self._components.transcriber(path, lambda: self._set_status(Status.POLISHING))
        except (OSError, ValueError, wave.Error, sqlite3.Error) as exc:
            reporter.report(f"Could not process {path.name}: {exc}. Nothing was typed.")
            return
        if not text:
            return  # primary ASR failed (already reported) or silence
        try:
            self._components.typer.type_text(text)
        except OSError as exc:
            reporter.report(f"Could not type the text ({exc}): {text}")


# --- server -----------------------------------------------------------------------

def _serve_connection(connection: socket.socket, core: Daemon) -> None:
    with connection:
        connection.settimeout(CLIENT_TIMEOUT_S)
        try:
            if not peer_is_same_user(connection):
                log.warning("rejected a connection from another user")
                return
            request = json.loads(_read_line(connection) or b"null")
            reply = core.handle(request)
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


def wait_for_termination_signal() -> None:
    """Headless main loop: block until SIGTERM or SIGINT."""
    stop = threading.Event()
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda *_: stop.set())
    while not stop.wait(0.5):
        pass


def serve(listener: socket.socket, core: Daemon, main_loop: Callable[[], None]) -> int:
    """Answer clients until `main_loop` returns, then stop any recorder and release the socket."""
    stopping = threading.Event()
    server = threading.Thread(target=_accept_loop, args=(listener, core, stopping), name="server", daemon=True)
    server.start()
    log.info("daemon ready: root=%s channel=%s socket=%s",
             core.root.path, core.root.channel, printable_socket_name(core.root.path))
    try:
        main_loop()
    finally:
        stopping.set()
        server.join(timeout=2)
        core.shutdown()
        listener.close()
    return 0
