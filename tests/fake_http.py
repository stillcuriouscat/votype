"""Fake HTTP services (ASR, Phoneme, Polishing endpoint) on random local ports. Standard library only.

    service = fake_service(asr_reply("text"))            # answers at once
    slow = fake_service(polish_reply("text"), delay_s=1)  # answers after a delay
    held = held_service(asr_reply("text"))                # holds every request until held.release()

A held service keeps the daemon in the step that waits for it (processing for an ASR service, polishing
for the Polishing endpoint) for as long as the test wants, e.g. to stop the daemon in each status.
"""

import email
import email.policy
import json
import socket
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable

import pytest

SLOW_REPLY_S = 1.0  # delay_s of services whose requests must overlap: all are asked before the first reply
HOLD_LIMIT_S = 300.0  # a held request is answered after this long even if the test never releases it
LONG_PRIMARY = "这是一句足够长需要润色的主识别文本"  # 17 characters: a primary text that is polished (not Short)


@dataclass
class RecordedRequest:
    path: str
    headers: dict
    body: bytes
    method: str = "POST"
    received_at: float = field(default_factory=time.monotonic, compare=False)  # time.monotonic() on arrival
    replied_at: float | None = field(default=None, compare=False)  # time.monotonic() just before the reply was sent

    def json(self) -> dict:
        return json.loads(self.body)

    def multipart_fields(self) -> dict:
        """Parse a multipart/form-data body into {name: bytes}."""
        content_type = self.headers["Content-Type"]
        raw = f"Content-Type: {content_type}\r\n\r\n".encode() + self.body
        message = email.message_from_bytes(raw, policy=email.policy.HTTP)
        return {
            part.get_param("name", header="content-disposition"): part.get_payload(decode=True)
            for part in message.iter_parts()
        }


@dataclass(frozen=True)
class RawReply:
    """A reply sent as these raw bytes instead of an HTTP response (for example a status line that is not
    HTTP); the connection is closed after them."""

    data: bytes


@dataclass
class FakeService:
    """A fake HTTP service on a random local port that records every request."""

    respond: Callable[[RecordedRequest], tuple]
    delay_s: float = 0.0
    requests: list = field(default_factory=list)
    server: ThreadingHTTPServer | None = None
    gate: threading.Event | None = None  # set: requests are answered; None: never held

    @property
    def base_url(self) -> str:
        host, port = self.server.server_address
        return f"http://{host}:{port}/v1"

    def release(self) -> None:
        """Answer the held requests, and every later one at once."""
        self.gate.set()

    def wait_for_requests(self, count: int = 1, timeout_s: float = 10.0) -> list:
        """The requests received, once there are at least `count`."""
        deadline = time.monotonic() + timeout_s
        while len(self.requests) < count:
            if time.monotonic() > deadline:
                raise AssertionError(f"{len(self.requests)} of {count} requests arrived within {timeout_s} s")
            time.sleep(0.02)
        return list(self.requests)


def _make_handler(service: FakeService):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - http.server naming
            self._handle("GET")

        def do_POST(self):  # noqa: N802 - http.server naming
            self._handle("POST")

        def _handle(self, method):
            received_at = time.monotonic()
            length = int(self.headers.get("Content-Length", 0))
            request = RecordedRequest(self.path, dict(self.headers), self.rfile.read(length), method, received_at)
            service.requests.append(request)
            if service.gate is not None:
                service.gate.wait(HOLD_LIMIT_S)
            time.sleep(service.delay_s)
            reply = service.respond(request)
            request.replied_at = time.monotonic()
            if isinstance(reply, RawReply):
                self.wfile.write(reply.data)
                self.close_connection = True
                return
            status, payload = reply
            body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    return Handler


def start_service(respond, delay_s: float = 0.0, held: bool = False) -> FakeService:
    service = FakeService(respond=respond, delay_s=delay_s, gate=threading.Event() if held else None)
    service.server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(service))
    threading.Thread(target=service.server.serve_forever, args=(0.05,), daemon=True).start()
    return service


def stop_service(service: FakeService) -> None:
    if service.gate is not None:
        service.gate.set()
    service.server.shutdown()
    service.server.server_close()


@pytest.fixture
def fake_service():
    """Factory: fake_service(respond, delay_s=0) -> running FakeService."""
    started = []

    def start(respond, delay_s=0.0):
        started.append(start_service(respond, delay_s))
        return started[-1]

    yield start
    for service in started:
        stop_service(service)


@pytest.fixture
def held_service():
    """Factory: held_service(respond) -> running FakeService that holds every request until .release()."""
    started = []

    def start(respond):
        started.append(start_service(respond, held=True))
        return started[-1]

    yield start
    for service in started:
        stop_service(service)


def overlap_s(requests: list[RecordedRequest]) -> float:
    """Seconds from the arrival of the last of these requests to the first reply sent to any of them.

    Above 0: every request arrived before any reply was sent, so they were all waiting at the same time (sent
    in parallel). A client that waits for one reply before it sends the next request makes it 0 or less,
    however busy or idle the machine is.
    """
    return min(request.replied_at for request in requests) - max(request.received_at for request in requests)


def asr_reply(text):
    return lambda _request: (200, {"text": text})


def polish_reply(text, finish_reason="stop"):
    choice = {"message": {"role": "assistant", "content": text}, "finish_reason": finish_reason}
    return lambda _request: (200, {"choices": [choice]})


def models_reply(model_ids):
    return lambda _request: (200, {"object": "list", "data": [{"id": m, "object": "model"} for m in model_ids]})


def openai_endpoint(polished_text, model_ids):
    """One fake Polishing endpoint serving both GET /v1/models and POST /v1/chat/completions."""
    models, chat = models_reply(model_ids), polish_reply(polished_text)
    return lambda request: models(request) if request.method == "GET" else chat(request)


@contextmanager
def closed_port() -> Iterator[str]:
    """Base URL of a local port nobody listens on (connection refused), held while the block runs.

    The socket is bound but never listens: a connection to the port is refused, and no other socket can take
    the port meanwhile. A port that was only free for a moment can be handed to the next socket bound to
    port 0, such as another test's fake service, which then answers (2026-10-07: a "connection refused" test
    got HTTP 500 from a fake service of a test on another worker).
    """
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        yield f"http://127.0.0.1:{sock.getsockname()[1]}/v1"


@pytest.fixture
def closed_port_url():
    """Base URL of a local port nobody listens on (connection refused), held for the test (closed_port)."""
    with closed_port() as url:
        yield url
