"""The settings page of a running daemon, as a black-box HTTP client (no votype import).

    url = page_url(root)                     # what `votype --root R settings page` prints (exit 0)
    page = SettingsPageClient(url)
    status, headers, body = page.request("GET", "/api/settings")
    reply = page.post_json("/api/save", {"rows": {...}})

The page serves http://127.0.0.1:<port>/?token=<token>: the page itself needs the token in its URL's
query, the API (/api/...) needs it in the X-Votype-Token header, and every request needs the Host header
127.0.0.1:<port>.
"""

import http.client
import json
import re
from dataclasses import dataclass
from email.message import Message
from pathlib import Path

from tests import votype_cmd

URL = re.compile(r"^http://127\.0\.0\.1:(\d+)/\?token=([A-Za-z0-9_-]+)$")
TOKEN_HEADER = "X-Votype-Token"
REQUEST_TIMEOUT_S = 30.0


def page_url(root: Path, env: dict | None = None) -> str:
    """The URL `votype --root ROOT settings page` prints; the command must exit 0."""
    result = votype_cmd.run("--root", root, "settings", "page", env=env)
    assert result.returncode == 0, f"`votype settings page` exited {result.returncode}:\n{result.stderr}"
    return result.stdout.strip()


@dataclass(frozen=True)
class SettingsPageClient:
    url: str

    @property
    def _match(self) -> re.Match:
        match = URL.match(self.url)
        assert match, f"not a local settings page URL with a token: {self.url!r}"
        return match

    @property
    def port(self) -> int:
        return int(self._match[1])

    @property
    def token(self) -> str:
        return self._match[2]

    @property
    def host(self) -> str:
        return f"127.0.0.1:{self.port}"

    def request(self, method: str, path: str, body: dict | None = None, *, token: bool = True,
                host: str | None = None, content_type: str = "application/json") -> tuple[int, Message, bytes]:
        """One request: (status, response headers, body). With `token`, the X-Votype-Token header is sent."""
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=REQUEST_TIMEOUT_S)
        headers = {"Host": host or self.host}
        if token:
            headers[TOKEN_HEADER] = self.token
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = content_type
        try:
            connection.request(method, path, body=data, headers=headers)
            response = connection.getresponse()
            return response.status, response.headers, response.read()
        finally:
            connection.close()

    def get_json(self, path: str) -> dict:
        status, _headers, body = self.request("GET", path)
        assert status == 200, (status, body)
        return json.loads(body)

    def post_json(self, path: str, body: dict) -> dict:
        status, _headers, reply = self.request("POST", path, body)
        assert status == 200, (status, reply)
        return json.loads(reply)
