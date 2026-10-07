"""What the real-service scripts (tests/real/) share: default addresses, the votype run, test-side services.

The scripts run on the host against the real services and run votype only as a process
(`votype --root <tmp> transcribe`, through tests/votype_cmd.py; VOTYPE_CMD picks the build, e.g. the
extracted Candidate). Settings go into the temporary root's settings.db with plain sqlite3
(tests/settings_db.py). Results are read where the user sees them: stdout, stderr, the new
transcriptions.csv row, errors.log, and the HTTP traffic of the test-side services below.

Defaults are the services `votype setup` suggests, read from the same resource file votype reads
(votype/resources/setup-suggestions.json; tests/features/setup.feature asserts what Setup pre-fills), and
the Polishing model the user chose there.

Standard library only: the scripts run under the host's /usr/bin/python3 (no pytest there).
"""

import array
import csv
import json
import math
import os
import socket
import threading
import time
import urllib.error
import urllib.request
import wave
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from tests import votype_cmd

REPO = Path(__file__).resolve().parents[2]
# What `votype setup` suggests, from the resource file votype/setup.py reads (setting key -> value).
SETUP_SUGGESTIONS = json.loads((REPO / "votype" / "resources" / "setup-suggestions.json").read_text(encoding="utf-8"))
PRIMARY_ASR_URL = SETUP_SUGGESTIONS["primary-asr"]
SECONDARY_ASR_URL = SETUP_SUGGESTIONS["secondary-asr"]
POLISHING_ENDPOINT = SETUP_SUGGESTIONS["polishing-endpoint"]
PHONEME_SERVICE_URL = SETUP_SUGGESTIONS["phoneme-service"]
API_KEY_FILE = Path(SETUP_SUGGESTIONS["api-key-file"]).expanduser()
# Setup suggests no Polishing model (it lists the endpoint's models, nothing pre-filled): this is the one
# the user chose there (2026-10-05).
POLISHING_MODEL = "gpt-5.6-terra"
PHONEME_NOTE_FILE = REPO / "votype" / "resources" / "polish-phonemes.txt"
ASR_RELAY_TIMEOUT_S = 900  # a 290 s piece of a long Recording
POLISH_RELAY_TIMEOUT_S = 120
TRANSCRIBE_TIMEOUT_S = 3 * 3600  # one votype run on a 60 minute Recording, both services, Polish included
CSV_NAME = "transcriptions.csv"
ERROR_LOG_NAME = "errors.log"
SAMPLE_RATE = 16000


class Checks:
    """One PASS/FAIL line per check; `failed` counts the failures."""

    def __init__(self) -> None:
        self.failed = 0

    def check(self, ok: bool, name: str, detail: str) -> None:
        self.failed += not ok
        print(f"{'PASS' if ok else 'FAIL'}  {name}: {detail}", flush=True)


# --- votype as a process --------------------------------------------------------------------------

def host_env(tmp: Path) -> dict[str, str]:
    """This process's environment for votype without the user's desktop: no DISPLAY or WAYLAND_DISPLAY,
    and a session bus address nobody listens on, so a real notify-send fails at once (about 3 ms) and
    never reaches the user's desktop or starts a bus service."""
    env = {key: value for key, value in os.environ.items() if key not in ("DISPLAY", "WAYLAND_DISPLAY")}
    env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={Path(tmp) / 'no-bus'}"
    return env


def csv_rows(root: Path) -> list[dict[str, str]]:
    path = Path(root) / CSV_NAME
    if not path.exists():
        return []
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def error_log(root: Path) -> str:
    path = Path(root) / ERROR_LOG_NAME
    return path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""


@dataclass
class Transcription:
    """One `votype --root R transcribe WAV` run, as the user sees it."""

    returncode: int
    stdout: str
    stderr: str
    rows: list[dict[str, str]]  # the CSV rows this run appended
    errors: str  # what this run appended to errors.log
    crash: str | None  # votype_cmd.crash(): a signal, an exit code outside {0, 1, 2}, a traceback or panic
    elapsed_s: float

    @property
    def row(self) -> dict[str, str]:
        """The one new row, or {} when there is none."""
        return self.rows[-1] if self.rows else {}

    def failure(self) -> str:
        """Why this run is not a clean success ("" when it is): no new row, a failed step, anything on stderr
        or in errors.log, or a crash. The exit code is not looked at: a run without output exits 1."""
        reasons = []
        if self.crash:
            reasons.append(f"crashed: {self.crash}")
        if len(self.rows) != 1:
            reasons.append(f"{len(self.rows)} new CSV rows (want 1)")
        elif self.row.get("failed_step"):
            reasons.append(f"failed_step {self.row['failed_step']!r}")
        if self.stderr.strip():
            reasons.append(f"stderr: {self.stderr.strip()[:300]}")
        if self.errors.strip():
            reasons.append(f"errors.log: {self.errors.strip()[:300]}")
        return "; ".join(reasons)


def transcribe(root: Path, recording: Path, timeout_s: float = TRANSCRIBE_TIMEOUT_S) -> Transcription:
    """Run `votype --root ROOT transcribe RECORDING` with host_env (ROOT/no-bus as the dead bus)."""
    rows_before, errors_before = len(csv_rows(root)), len(error_log(root))
    started = time.monotonic()
    result = votype_cmd.run("--root", root, "transcribe", recording, env=host_env(root), timeout=timeout_s,
                            check_crash=False)
    elapsed = time.monotonic() - started
    return Transcription(result.returncode, result.stdout, result.stderr, csv_rows(root)[rows_before:],
                         error_log(root)[errors_before:], votype_cmd.crash(result.returncode, result.stderr),
                         elapsed)


def join_texts(texts: list[str]) -> str:
    """How votype joins the pieces' texts (written down again as a spec): each one stripped, and a space
    only between two ASCII characters."""
    joined = ""
    for text in (text.strip() for text in texts):
        if joined and text and joined[-1].isascii() and text[0].isascii():
            joined += " "
        joined += text
    return joined


def write_tone_wav(path: Path, seconds: float, hz: float = 440.0, amplitude: int = 8000) -> Path:
    """A 16 kHz mono 16-bit WAV of a sine tone (not digital silence)."""
    frames = int(seconds * SAMPLE_RATE)
    samples = (int(amplitude * math.sin(2 * math.pi * hz * i / SAMPLE_RATE)) for i in range(frames))
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(SAMPLE_RATE)
        wav.writeframes(array.array("h", samples).tobytes())
    return path


# --- test-side services ---------------------------------------------------------------------------

class _Server:
    """A ThreadingHTTPServer on a random local port, answering POST with self.answer(path, body)."""

    def __init__(self) -> None:
        self.requests: list[bytes] = []
        self.paths: list[str] = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802 - http.server naming
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                owner.requests.append(body)
                owner.paths.append(self.path)
                status, data = owner.answer(self.path, body, self.headers)
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *_args) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True).start()
        self.endpoint = f"http://127.0.0.1:{self.server.server_address[1]}/v1"

    def answer(self, path: str, body: bytes, headers) -> tuple[int, bytes]:
        raise NotImplementedError

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def __enter__(self):
        return self

    def __exit__(self, *_exc) -> None:
        self.close()


class RecordingProxy(_Server):
    """Relays every POST to the upstream base URL unchanged (path without /v1) and keeps, in order of
    arrival, each request body, reply body and status. A relay that fails answers 502."""

    def __init__(self, upstream: str, relay_timeout_s: float = ASR_RELAY_TIMEOUT_S) -> None:
        self.upstream = upstream.rstrip("/")
        self.relay_timeout_s = relay_timeout_s
        self.replies: list[bytes] = []
        self.statuses: list[int] = []
        self._lock = threading.Lock()
        super().__init__()

    def answer(self, path: str, body: bytes, headers) -> tuple[int, bytes]:
        forwarded = {k: headers[k] for k in ("Content-Type", "Authorization") if headers[k]}
        request = urllib.request.Request(self.upstream + path.removeprefix("/v1"), body, forwarded)
        try:
            with urllib.request.urlopen(request, timeout=self.relay_timeout_s) as reply:
                status, data = reply.status, reply.read()
        except urllib.error.HTTPError as exc:
            status, data = exc.code, exc.read()
        except (urllib.error.URLError, OSError) as exc:
            status, data = 502, json.dumps({"error": f"relay to {self.upstream} failed: {exc}"}).encode()
        with self._lock:
            self.replies.append(data)
            self.statuses.append(status)
        return status, data

    def ok_texts(self) -> list[str]:
        """The "text" of every 200 reply, in order (an ASR service's answers)."""
        texts = []
        for status, reply in zip(self.statuses, self.replies):
            if status == 200:
                try:
                    texts.append(str(json.loads(reply)["text"]))
                except (ValueError, KeyError, TypeError):
                    texts.append("")
        return texts


class FixedTextAsr(_Server):
    """An ASR service that answers every request with 200 {"text": TEXT}."""

    def __init__(self, text: str) -> None:
        self.text = text
        super().__init__()

    def answer(self, path: str, body: bytes, headers) -> tuple[int, bytes]:
        return 200, json.dumps({"text": self.text}).encode()


class FixedTextPolish(_Server):
    """A Polishing endpoint that answers every request with "好" and finish_reason "stop" (no quota)."""

    TEXT = "好"

    def answer(self, path: str, body: bytes, headers) -> tuple[int, bytes]:
        choice = {"message": {"role": "assistant", "content": self.TEXT}, "finish_reason": "stop"}
        return 200, json.dumps({"choices": [choice]}).encode()


@dataclass
class BlackHoleEndpoint:
    """Accepts connections and reads each request, but never answers until the client closes.

    `arrivals` and `closes` hold time.monotonic() of each request and of each client hang-up.
    """

    arrivals: list[float] = field(default_factory=list)
    closes: list[float] = field(default_factory=list)

    def __post_init__(self) -> None:
        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listener.bind(("127.0.0.1", 0))
        self._listener.listen()
        self._listener.settimeout(0.1)
        self._stopped = threading.Event()
        self.endpoint = f"http://127.0.0.1:{self._listener.getsockname()[1]}/v1"
        threading.Thread(target=self._accept, daemon=True).start()

    @property
    def requests(self) -> int:
        return len(self.arrivals)

    def _accept(self) -> None:
        while not self._stopped.is_set():
            try:
                connection, _ = self._listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            threading.Thread(target=self._hold, args=(connection,), daemon=True).start()

    def _hold(self, connection: socket.socket) -> None:
        with connection:
            connection.settimeout(0.1)
            data = b""
            while b"\r\n\r\n" not in data and not self._stopped.is_set():
                try:
                    chunk = connection.recv(65536)
                except TimeoutError:
                    continue
                if not chunk:
                    return
                data += chunk
            self.arrivals.append(time.monotonic())
            while not self._stopped.is_set():  # read the body and anything else, never answer
                try:
                    if not connection.recv(65536):
                        self.closes.append(time.monotonic())
                        return
                except TimeoutError:
                    continue
                except OSError:
                    self.closes.append(time.monotonic())
                    return

    def close(self) -> None:
        self._stopped.set()
        self._listener.close()

    def __enter__(self) -> "BlackHoleEndpoint":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()


def free_port_url() -> str:
    """Base URL of a local port nobody listens on (connection refused)."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{probe.getsockname()[1]}/v1"


def phoneme_note() -> str:
    """The system prompt note votype adds for a Transcript with phonemes (its resource file, stripped)."""
    return PHONEME_NOTE_FILE.read_text(encoding="utf-8").strip()
