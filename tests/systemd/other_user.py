"""Run a command as the second real user of the systemd sandbox (`other`, uid 10002), from a test that runs
as the test user.

The test user has no way to become another user (no root, no sudo, no-new-privileges). systemd does it:
votype-other-user.socket (docker-sandbox/systemd/image) starts this script as `other` for each
connection, with the connection as its stdin and stdout.

    result = run_as_other(["python3", "-I", "tests/daemon_protocol.py", ...])   # in a test
    python3 -I tests/systemd/other_user.py serve                                # the socket's service

Request: one JSON line {"argv": [...], "timeout": seconds}; the command runs in /workspace with the service's
environment. Reply: one JSON line {"uid": the uid it ran as, "returncode": ..., "stdout": ..., "stderr": ...}.
Only the standard library: the service runs it with `python3 -I`.
"""

import json
import os
import socket
import subprocess
import sys
from dataclasses import dataclass

SOCKET_PATH = "/run/votype-other-user.sock"
OTHER_UID = 10002
DEFAULT_TIMEOUT_S = 30.0


@dataclass(frozen=True)
class Result:
    uid: int
    returncode: int
    stdout: str
    stderr: str


def run_as_other(argv: list[str], timeout: float = DEFAULT_TIMEOUT_S) -> Result:
    """Run argv as the second user and return its result; it ran as uid OTHER_UID or this fails."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(timeout + 10)
        client.connect(SOCKET_PATH)
        client.sendall(json.dumps({"argv": [str(arg) for arg in argv], "timeout": timeout}).encode() + b"\n")
        client.shutdown(socket.SHUT_WR)
        data = b""
        while chunk := client.recv(65536):
            data += chunk
    if not data:
        raise AssertionError(f"no reply from {SOCKET_PATH} (see the container's journal)")
    result = Result(**json.loads(data))
    assert result.uid == OTHER_UID, f"the command ran as uid {result.uid}, not as the second user"
    return result


def _serve() -> int:
    request = json.loads(sys.stdin.buffer.readline())
    try:
        done = subprocess.run(request["argv"], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              errors="replace", timeout=request["timeout"], check=False)
        returncode, stdout, stderr = done.returncode, done.stdout, done.stderr
    except subprocess.TimeoutExpired as exc:
        returncode, stdout, stderr = -1, "", f"timed out after {exc.timeout} s"
    except OSError as exc:
        returncode, stdout, stderr = -1, "", f"cannot run {request['argv'][0]}: {exc}"
    sys.stdout.write(json.dumps({"uid": os.getuid(), "returncode": returncode, "stdout": stdout,
                                 "stderr": stderr}) + "\n")
    return 0


if __name__ == "__main__":
    if sys.argv[1:] != ["serve"]:
        sys.exit(__doc__)
    sys.exit(_serve())
