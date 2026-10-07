"""The daemon's socket protocol, written down again on the test side as a spec (no votype import).

One daemon per config root holds the abstract Unix socket
    "\\0votype-" + sha256(realpath(root)).hexdigest()[:16]
(realpath also of a root that does not exist yet). A client connects, sends one JSON line
{"command": X}, and reads one JSON line back.

Fake daemons run as separate processes, never in the test process: votype kills a daemon that does not
answer, and that must never be the test runner.

    python -I tests/daemon_protocol.py hold ROOT [--ignore-sigterm]
        binds ROOT's socket and listens (connections queue), never accepts; prints "ready"
    python -I tests/daemon_protocol.py fake ROOT REQUEST_LOG [REPLY_JSON]
        answers every request with REPLY_JSON (none given: hangs up without a reply) and appends each
        request line to REQUEST_LOG; prints "ready"
    python -I tests/daemon_protocol.py exchange ROOT COMMAND
        a client, as votype's own: sends {"command": COMMAND} and reads until the daemon hangs up or
        CLIENT_TIMEOUT_S passes; prints {"received": the bytes as text, "ended": "hang-up", "reset" or
        "timeout"} as JSON (for a client that runs as another user, tests/systemd/other_user.py)
"""

import errno
import hashlib
import json
import os
import signal
import socket
import struct
import subprocess
import sys
import time
from pathlib import Path

SOCKET_PREFIX = "votype-"
SOCKET_HASH_CHARS = 16
CLIENT_TIMEOUT_S = 5.0
READY_TIMEOUT_S = 10.0
MAX_LINE_BYTES = 1 << 20


class DaemonNotRunning(ConnectionError):
    """Nothing holds the root's socket."""


def socket_name(root: Path | str) -> str:
    digest = hashlib.sha256(os.path.realpath(root).encode()).hexdigest()[:SOCKET_HASH_CHARS]
    return f"\0{SOCKET_PREFIX}{digest}"


def _connected(root: Path | str, timeout: float) -> socket.socket:
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(timeout)
    try:
        client.connect(socket_name(root))
    except (ConnectionRefusedError, FileNotFoundError) as exc:
        client.close()
        raise DaemonNotRunning(f"no daemon holds the socket of {root}") from exc
    return client


def _read_line(connection: socket.socket) -> bytes:
    data = b""
    while b"\n" not in data and len(data) < MAX_LINE_BYTES:
        chunk = connection.recv(65536)
        if not chunk:
            break
        data += chunk
    return data.split(b"\n", 1)[0]


def send(root: Path | str, command: str, timeout: float = CLIENT_TIMEOUT_S) -> dict:
    """Send {"command": command} and return the reply; TimeoutError when none comes within `timeout`."""
    with _connected(root, timeout) as client:
        client.sendall(json.dumps({"command": command}).encode() + b"\n")
        line = _read_line(client)
    if not line:
        raise ConnectionError("the daemon hung up without a reply")
    return json.loads(line)


def raw_exchange(root: Path | str, data: bytes, timeout: float = CLIENT_TIMEOUT_S, half_close: bool = True) -> bytes:
    """Send raw bytes, optionally shut down the writing side, and read everything until the daemon hangs up."""
    with _connected(root, timeout) as client:
        client.sendall(data)
        if half_close:
            client.shutdown(socket.SHUT_WR)
        received = b""
        while chunk := client.recv(65536):
            received += chunk
    return received


def peer_pid(root: Path | str) -> int:
    """PID of the process holding the root's socket (the kernel's SO_PEERCRED), also of one that never answers."""
    with _connected(root, CLIENT_TIMEOUT_S) as client:
        pid, _uid, _gid = struct.unpack("3i", client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED,
                                                                struct.calcsize("3i")))
    return pid


def socket_in_use(root: Path | str) -> bool:
    """Whether some process holds the root's socket name (bound, listening or not)."""
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        probe.bind(socket_name(root))
    except OSError as exc:
        if exc.errno == errno.EADDRINUSE:
            return True
        raise
    finally:
        probe.close()
    return False


def wait_socket_free(root: Path | str, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while socket_in_use(root):
        if time.monotonic() > deadline:
            raise AssertionError(f"the socket of {root} is still held after {timeout} s")
        time.sleep(0.05)


class FakeDaemonProcess:
    """A separate process holding a root's socket (see the module doc); stopped with stop()."""

    def __init__(self, argv: list[str], request_log: Path | None = None) -> None:
        self.request_log = request_log
        self.process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, text=True)
        ready = self.process.stdout.readline().strip()  # printed once the socket is bound
        if ready != "ready":
            self.stop()
            raise AssertionError(f"the fake daemon did not start: {argv}")

    @property
    def pid(self) -> int:
        return self.process.pid

    def requests(self) -> list[str]:
        """Every request line received so far, as text."""
        if self.request_log is None or not self.request_log.exists():
            return []
        return self.request_log.read_text(encoding="utf-8").splitlines()

    def stop(self) -> None:
        if self.process.poll() is None:
            self.process.kill()
        self.process.wait(timeout=10)
        self.process.stdout.close()

    def __enter__(self) -> "FakeDaemonProcess":
        return self

    def __exit__(self, *_exc) -> None:
        self.stop()


def _script(*args: str) -> list[str]:
    return [sys.executable, "-I", str(Path(__file__).resolve()), *args]


def hold_socket(root: Path | str, ignore_sigterm: bool = False) -> FakeDaemonProcess:
    """A hung daemon: holds the root's socket, queues connections, never accepts one."""
    return FakeDaemonProcess(_script("hold", str(root), *(["--ignore-sigterm"] if ignore_sigterm else [])))


def bind_fake_daemon(root: Path | str, reply: dict | None, request_log: Path) -> FakeDaemonProcess:
    """A daemon that answers every request with `reply` (None: hangs up without a reply), logging requests."""
    args = ["fake", str(root), str(request_log), *([json.dumps(reply)] if reply is not None else [])]
    return FakeDaemonProcess(_script(*args), request_log)


def _bind(root: str) -> socket.socket:
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(socket_name(root))
    listener.listen()
    return listener


def _main(argv: list[str]) -> int:
    mode, root, *rest = argv
    if mode == "hold":
        if rest == ["--ignore-sigterm"]:
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
        listener = _bind(root)
        print("ready", flush=True)
        while True:
            time.sleep(3600)
    if mode == "fake":
        request_log, *reply = rest
        listener = _bind(root)
        print("ready", flush=True)
        while True:
            connection, _ = listener.accept()
            with connection:
                connection.settimeout(CLIENT_TIMEOUT_S)
                try:
                    line = _read_line(connection)
                except OSError:
                    continue
                with open(request_log, "a", encoding="utf-8") as log:
                    log.write(line.decode("utf-8", "replace") + "\n")
                if reply:
                    connection.sendall(reply[0].encode() + b"\n")
    if mode == "exchange":
        [command] = rest
        received, ended = b"", "hang-up"
        with _connected(root, CLIENT_TIMEOUT_S) as client:
            try:
                client.sendall(json.dumps({"command": command}).encode() + b"\n")
                while chunk := client.recv(65536):
                    received += chunk
            except TimeoutError:
                ended = "timeout"
            except (ConnectionResetError, BrokenPipeError):
                ended = "reset"  # the daemon closed the connection without reading the request
        print(json.dumps({"received": received.decode("utf-8", "replace"), "ended": ended}))
        return 0
    raise SystemExit(f"unknown mode {mode!r}")


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
