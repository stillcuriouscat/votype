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
import threading
import wave
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Protocol

from votype import config, pipeline, recordings, settings
from votype.config import ConfigRoot
from votype.recorder import RecorderError
from votype.reporting import Reporter

SOCKET_PREFIX = "votype-"
SOCKET_HASH_CHARS = 16
CLIENT_TIMEOUT_S = 5.0
MAX_REQUEST_BYTES = 4096
ACCEPT_POLL_S = 0.2
MAX_RECORDING_BYTES = 10 * 1024 ** 3
MIN_WAV_BYTES = 44  # a WAV header with no audio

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
    load_settings: Callable[[], settings.Settings | None]
    settings_page_url: str | None = None  # served by votype.settings_page; None when not running


def failure_reporter(root: ConfigRoot, notifier: Notifier, secrets: tuple[str, ...] = ()) -> Reporter:
    """The pipeline's Reporter (log file + notification), notifying through the daemon's notifier."""
    return Reporter(root.error_log, notify=lambda _summary, body: notifier.notify(body, urgent=True),
                    secrets=secrets)


def pipeline_transcriber(root: ConfigRoot, api_key_file: Path | str | None, notifier: Notifier) -> Transcriber:
    """The real pipeline. Settings and the API key are read per Recording, so changes apply to the next one.

    `api_key_file` (`votype daemon --api-key-file`), when given, replaces the stored key file.

    The pipeline reports its own failures; the returned text is empty when there is nothing to type.
    """

    def transcribe(recording: Path, on_polishing: Callable[[], None]) -> str:
        current = settings.load(root)
        if current is None:
            raise ValueError(settings.SETUP_HINT)
        api_key = config.read_api_key(api_key_file or current.api_key_file) if current.polish_enabled else ""
        pipeline_settings = pipeline.settings_from(current, api_key)
        reporter = failure_reporter(root, notifier, secrets=(api_key,) if api_key else ())
        return pipeline.run(recording, pipeline_settings, root, reporter=reporter,
                            on_polishing=on_polishing).final_text

    return transcribe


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


def peer_is_same_user(connection: socket.socket) -> bool:
    """Abstract sockets have no file permissions, so check the client's uid ourselves."""
    credentials = connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    _pid, uid, _gid = struct.unpack("3i", credentials)
    return uid == os.getuid()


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
        client.sendall(json.dumps({"command": command}).encode() + b"\n")
        reply = _read_line(client)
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
            "recorder_pid": active.pid if active else None,
            "polishing_model": model,
            "root": str(self.root.path),
            "channel": self.root.channel,
        }

    def settings_page(self) -> dict:
        url = self._components.settings_page_url
        if url is None:
            return {"ok": False, "message": "this daemon does not serve the settings page"}
        return {"ok": True, "url": url}

    def toggle(self) -> dict:
        with self._lock:
            if self._status in BUSY_STATUSES:
                message = "Still processing the previous Recording; not starting a new one"
                self._components.notifier.notify(message)
                return {"ok": False, "status": self._status.value, "message": message}
            if self._status == Status.RECORDING:
                return self._stop_locked()
            problem = self._settings_problem()
            if problem is not None:
                self._components.notifier.notify(problem, urgent=True)
                return {"ok": False, "status": self._status.value, "message": problem}
            return self._start_locked()

    def _settings_problem(self) -> str | None:
        """Why nothing can be recorded: no Settings yet (before Setup) or unreadable Settings."""
        try:
            return settings.SETUP_HINT if self._components.load_settings() is None else None
        except (sqlite3.Error, OSError) as exc:
            return f"Could not read the settings: {exc}. Nothing was recorded."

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
        self.root.path.mkdir(parents=True, exist_ok=True)
        path = recordings.new_recording_path(self.root.path)
        try:
            self._active = self._components.recorder.start(path)
        except RecorderError as exc:
            message = f"Recording failed to start: {exc}"
            log.error(message)
            self._components.notifier.notify(message, urgent=True)
            return {"ok": False, "status": self._status.value, "message": message}
        self._recording_path = path
        self._set_status_locked(Status.RECORDING)
        return {"ok": True, "status": Status.RECORDING.value, "message": f"recording to {path}"}

    def _stop_locked(self) -> dict:
        active, self._active = self._active, None
        path, self._recording_path = self._recording_path, None
        try:
            active.stop()
        except RecorderError as exc:  # the Recording ended early: report the recorder's error, type nothing
            message = failure_reporter(self.root, self._components.notifier).report(
                f"Recording failed: {exc}. Nothing was typed.")
            self._set_status_locked(Status.IDLE)
            return {"ok": False, "status": Status.IDLE.value, "message": message}
        self._set_status_locked(Status.PROCESSING)
        threading.Thread(target=self._process, args=(path,), name="pipeline", daemon=True).start()
        return {"ok": True, "status": Status.PROCESSING.value, "message": "recording stopped, processing"}

    def _process(self, path: Path) -> None:
        try:
            self._transcribe_and_type(path)
        except Exception as exc:  # thread boundary: always report and return to idle
            log.exception("pipeline crashed")
            self._components.notifier.notify(f"Internal error: {exc}", urgent=True)
        finally:
            self._set_status(Status.IDLE)
            recordings.enforce_retention(self.root.path, self._max_recording_bytes)

    def _transcribe_and_type(self, path: Path) -> None:
        """Run the pipeline and type its text. Service failures are reported by the pipeline itself;
        only failures around it (empty Recording, unreadable settings or API key, typing) are reported here.
        """
        reporter = failure_reporter(self.root, self._components.notifier)
        if not path.exists() or path.stat().st_size <= MIN_WAV_BYTES:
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
