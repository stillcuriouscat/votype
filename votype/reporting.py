"""Failure reporting: one desktop notification per failure, with the same text appended to a log file.

Votype never retries or falls back to another service; it only makes failures visible.
"""

import subprocess
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable

APP_NAME = "Votype"
NOTIFICATION_SUMMARY = "Votype error"
NOTIFY_SEND_TIMEOUT_S = 5.0
REDACTED = "[redacted]"

Notifier = Callable[[str, str], None]


def notify_send(summary: str, body: str) -> None:
    """Show a desktop notification. Never raises: the failure is already in the log."""
    try:
        subprocess.run(
            ["notify-send", f"--app-name={APP_NAME}", "--urgency=normal", summary, body],
            check=False, timeout=NOTIFY_SEND_TIMEOUT_S,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def _send_with_default_notifier(summary: str, body: str) -> None:
    # Looked up at call time so tests can replace `notify_send`.
    notify_send(summary, body)


@dataclass(frozen=True)
class Reporter:
    """Reports failures to the user: notification + log line with identical text, secrets redacted."""

    log_path: Path
    notify: Notifier = _send_with_default_notifier
    secrets: tuple[str, ...] = field(default=(), repr=False)

    def _redact(self, text: str) -> str:
        for secret in self.secrets:
            if secret:
                text = text.replace(secret, REDACTED)
        return text

    def _append_log(self, message: str) -> None:
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with open(self.log_path, "a", encoding="utf-8") as f:
            f.write(f"{timestamp} {message}\n")

    def report(self, message: str) -> str:
        """Log and notify one failure; return the redacted text that was reported.

        A log that cannot be written (full disk, permissions) never hides the failure: the notification
        says so instead.
        """
        text = self._redact(message)
        try:
            self._append_log(text)
        except OSError as exc:
            text = f"{text} (not written to {self.log_path}: {exc.strerror or exc})"
        try:
            self.notify(NOTIFICATION_SUMMARY, text)
        except Exception as exc:  # noqa: BLE001 - a broken notifier must not break the pipeline
            try:
                self._append_log(self._redact(f"desktop notification failed: {exc!r}"))
            except OSError:
                pass  # neither channel works; nothing is left to tell
        return text
