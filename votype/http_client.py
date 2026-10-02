"""Minimal standard-library HTTP client for the external services."""

import json
import urllib.error
import urllib.request
import uuid


class ServiceError(Exception):
    """An external service (an ASR service or the Polishing endpoint) failed."""

    def __init__(self, service: str, reason: str, status: int | None = None) -> None:
        super().__init__(f"{service}: {reason}")
        self.service = service
        self.reason = reason
        self.status = status  # the HTTP status code, when the service answered with an error


def encode_multipart(fields: dict[str, str], files: dict[str, tuple[str, bytes, str]]) -> tuple[bytes, str]:
    """Encode form fields and files as multipart/form-data; returns (body, content type)."""
    boundary = f"votype-{uuid.uuid4().hex}"
    parts = []
    for name, value in fields.items():
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'.encode()
            + value.encode() + b"\r\n"
        )
    for name, (filename, content, content_type) in files.items():
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'
            f"Content-Type: {content_type}\r\n\r\n".encode()
            + content + b"\r\n"
        )
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def _is_timeout(exc: BaseException) -> bool:
    return isinstance(exc, TimeoutError) or isinstance(getattr(exc, "reason", None), TimeoutError)


def post(service: str, url: str, body: bytes, headers: dict[str, str], timeout_s: float) -> dict:
    """POST once (no retry) and return the decoded JSON response, or raise ServiceError."""
    return _send(service, urllib.request.Request(url, data=body, headers=headers, method="POST"), timeout_s)


def get(service: str, url: str, headers: dict[str, str], timeout_s: float) -> dict:
    """GET once (no retry) and return the decoded JSON response, or raise ServiceError."""
    return _send(service, urllib.request.Request(url, headers=headers, method="GET"), timeout_s)


def _send(service: str, request: urllib.request.Request, timeout_s: float) -> dict:
    """Send once (no retry). Error reasons keep the full response body: failures are reported untruncated."""
    url = request.full_url
    try:
        with urllib.request.urlopen(request, timeout=timeout_s) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        raise ServiceError(service, f"HTTP {exc.code} from {url}: {detail}", exc.code) from exc
    except (urllib.error.URLError, OSError) as exc:
        if _is_timeout(exc):
            raise ServiceError(service, f"no response within {timeout_s:g} s from {url}") from exc
        raise ServiceError(service, f"request to {url} failed: {exc}") from exc
    try:
        return json.loads(raw)
    except ValueError as exc:
        text = raw.decode("utf-8", "replace")
        raise ServiceError(service, f"response from {url} is not JSON: {text}") from exc
