"""The settings web page, served by the daemon on 127.0.0.1 only.

The page shows and edits exactly what settings.db holds. Saving goes through
checks.save_checked like every other change path, so nothing is saved unless every
service that is on passes its check.

Other websites must not be able to read or change the Settings, so every request needs
the random token created when the server starts (in the page URL's query, and in the
X-Votype-Token header for the API, which a cross-site form cannot send), and the Host
header must name this server (no DNS rebinding).
"""

import hmac
import json
import logging
import secrets
import sqlite3
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from urllib.parse import parse_qs, urlsplit

from votype import checks, settings
from votype.config import ConfigRoot

HOST = "127.0.0.1"
TOKEN_HEADER = "X-Votype-Token"
MAX_BODY_BYTES = 64 * 1024
PAGE = "settings-page.html"
EMPTY_ROWS = settings.Settings(primary_asr="").as_rows()
LOADING_MESSAGE = "Loading models from the ASR services and the Polishing endpoint..."

log = logging.getLogger(__name__)


def _security_headers(nonce: str) -> dict[str, str]:
    return {
        "Cache-Control": "no-store",
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": (
            f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
            "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
        ),
    }


class SettingsPage:
    """A running settings page server; `url` (with the token) is what the tray opens."""

    def __init__(self, root: ConfigRoot) -> None:
        self.root = root
        self.token = secrets.token_urlsafe(32)
        self._server = ThreadingHTTPServer((HOST, 0), _handler_for(self))
        self._server.daemon_threads = True
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, args=(0.2,),
                                        name="settings-page", daemon=True)

    @property
    def url(self) -> str:
        return f"http://{self.host}/?token={self.token}"

    @property
    def host(self) -> str:
        return f"{HOST}:{self.port}"

    def start(self) -> "SettingsPage":
        self._thread.start()
        log.info("settings page on http://%s/", self.host)
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def token_matches(self, candidate: str | None) -> bool:
        return candidate is not None and hmac.compare_digest(candidate.encode(), self.token.encode())


def asr_choice_text(choice: settings.AsrChoice) -> str:
    """How the page lists an ASR service: its reported model, or its address."""
    text = f"{choice.label} ({choice.key})"
    return f"{text} - unreachable" if choice.error else text


def saved_message(updated: settings.Settings) -> str:
    if updated.polish_enabled:
        return f"Saved. The next Recording is polished with {updated.polishing_model}."
    return f"Saved. Polish is off: the next Recording uses only {updated.single_asr}."


def current_message(current: settings.Settings) -> str:
    if current.polish_enabled:
        return f"Current: Polish on, {current.polishing_model}"
    return f"Current: Polish off, {current.single_asr} only (Polishing model {current.polishing_model} kept)"


def current_rows(root: ConfigRoot) -> dict:
    current = settings.load(root)
    return {"configured": current is not None, "rows": EMPTY_ROWS if current is None else current.as_rows(),
            "timeout_defaults": {key: settings.seconds_text(seconds)
                                 for key, seconds in settings.default_seconds().items()},
            "loading_message": LOADING_MESSAGE,
            "current_message": "" if current is None else current_message(current)}


def asr_choices(body: dict) -> dict:
    """The ASR services that are on in the form, labelled by what they report (GET /models)."""
    rows = {key: str(body.get(key, "")) for key in (settings.PRIMARY_ASR, settings.SECONDARY_ASR,
                                                    settings.SECONDARY_ASR_STATE)}
    form = settings.Settings(primary_asr=rows[settings.PRIMARY_ASR], secondary_asr=rows[settings.SECONDARY_ASR],
                             secondary_asr_on=rows[settings.SECONDARY_ASR_STATE] == settings.ON)
    return {"ok": True, "choices": [{"key": c.key, "text": asr_choice_text(c)}
                                    for c in settings.list_asr_choices(form)]}


def models(body: dict) -> dict:
    try:
        offered = checks.polishing_models(str(body.get(settings.POLISHING_ENDPOINT, "")),
                                          str(body.get(settings.API_KEY_FILE, "")))
    except checks.CHECK_ERRORS as exc:
        return {"ok": False, "error": f"Polishing endpoint: {checks.failure_reason(exc)}"}
    return {"ok": True, "models": offered}


def save(root: ConfigRoot, body: dict) -> dict:
    rows = body.get("rows")
    if not isinstance(rows, dict) or not all(isinstance(v, str) for v in rows.values()):
        return {"ok": False, "errors": ["bad request: expected {\"rows\": {setting: text}}"]}
    try:
        saved = checks.save_checked(root, settings.from_rows(rows))
    except settings.NotSaved as exc:
        return {"ok": False, "errors": list(exc.problems)}
    except settings.InvalidSettingError as exc:
        return {"ok": False, "errors": [str(exc)]}
    return {"ok": True, "rows": saved.as_rows(), "message": saved_message(saved)}


def _handler_for(page: SettingsPage) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "votype"
        sys_version = ""

        def do_GET(self) -> None:  # noqa: N802 - http.server naming
            if not self._allowed():
                return
            path = urlsplit(self.path).path
            if path == "/":
                self._send_page()
            elif path == "/api/settings":
                self._answer(lambda: current_rows(page.root))
            else:
                self._send_json(404, {"ok": False, "error": "not found"})

        def do_POST(self) -> None:  # noqa: N802 - http.server naming
            if not self._allowed():
                return
            body = self._read_json()
            if body is None:
                return
            path = urlsplit(self.path).path
            if path == "/api/models":
                self._send_json(200, models(body))
            elif path == "/api/asr":
                self._send_json(200, asr_choices(body))
            elif path == "/api/save":
                self._answer(lambda: save(page.root, body))
            else:
                self._send_json(404, {"ok": False, "error": "not found"})

        def _answer(self, reply: Callable[[], dict]) -> None:
            try:
                payload = reply()
            except sqlite3.Error as exc:
                log.error("settings page: %s", exc)
                self._send_json(500, {"ok": False, "error": f"settings database: {exc}"})
                return
            self._send_json(200, payload)

        def _allowed(self) -> bool:
            """Right Host header, and the token: in the query for the page, in the header for the API."""
            if self.headers.get("Host") != page.host:
                self._send_json(403, {"ok": False, "error": "wrong Host header"})
                return False
            parts = urlsplit(self.path)
            if parts.path == "/" and self.command == "GET":
                token = parse_qs(parts.query).get("token", [None])[0]
            else:
                token = self.headers.get(TOKEN_HEADER)
            if not page.token_matches(token):
                self._send_json(403, {"ok": False, "error": "missing or wrong token"})
                return False
            return True

        def _read_json(self) -> dict | None:
            if self.headers.get_content_type() != "application/json":
                self._send_json(415, {"ok": False, "error": "expected application/json"})
                return None
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = -1
            if not 0 <= length <= MAX_BODY_BYTES:
                self._send_json(413, {"ok": False, "error": "bad Content-Length"})
                return None
            try:
                body = json.loads(self.rfile.read(length) or b"null")
            except ValueError:
                body = None
            if not isinstance(body, dict):
                self._send_json(400, {"ok": False, "error": "expected a JSON object"})
                return None
            return body

        def _send_page(self) -> None:
            nonce = secrets.token_urlsafe(16)
            html = resources.files("votype.resources").joinpath(PAGE).read_text(encoding="utf-8")
            self._send(200, html.replace("{{NONCE}}", nonce).encode(), "text/html; charset=utf-8", nonce)

        def _send_json(self, status: int, payload: dict) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode()
            self._send(status, body, "application/json; charset=utf-8", secrets.token_urlsafe(16))

        def _send(self, status: int, body: bytes, content_type: str, nonce: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            for name, value in _security_headers(nonce).items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args) -> None:  # noqa: A002 - http.server naming
            log.debug("settings page: " + format, *args)

    return Handler
