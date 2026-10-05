"""Desktop side effects: typing text into the focused window, and notifications (X11).

Typing: when the focused window is a Kitty window whose instance has a remote-control
socket, the text goes through `kitty @ send-text` (exact, no clipboard involved), as a
bracketed paste if the program enabled it. Otherwise the text is pasted through the clipboard
with an xdotool key press (ctrl+shift+v in terminals, ctrl+v elsewhere) and the previous
clipboard is restored. Either way newlines in the text are pasted, not pressed as Enter, in
programs that use bracketed paste.
"""

import json
import logging
import subprocess
import tempfile
import time
from pathlib import Path

COMMAND_TIMEOUT_S = 5.0
CLIPBOARD_SETTLE_S = 0.1
PASTE_SETTLE_S = 0.2
NOTIFY_EXPIRE_MS = 4000
KITTY_SOCKET_TEMPLATE = "/tmp/kitty-socket-{pid}"
TERMINAL_WM_CLASSES = (
    "kitty", "gnome-terminal", "konsole", "xterm", "alacritty", "tilix", "terminator",
    "urxvt", "rxvt", "xfce4-terminal", "mate-terminal", "wezterm", "foot",
)

log = logging.getLogger(__name__)


class TypingError(OSError):
    """The text could not be typed into the focused window."""


def _run(argv: list[str], input_bytes: bytes | None = None) -> str:
    try:
        result = subprocess.run(argv, input=input_bytes, capture_output=True, timeout=COMMAND_TIMEOUT_S,
                                check=True)
    except FileNotFoundError as exc:
        raise TypingError(f"{argv[0]} is not installed") from exc
    except subprocess.CalledProcessError as exc:
        detail = exc.stderr.decode("utf-8", "replace").strip()
        raise TypingError(f"{' '.join(argv[:3])} failed: {detail or exc.returncode}") from exc
    except subprocess.TimeoutExpired as exc:
        raise TypingError(f"{argv[0]} timed out") from exc
    return result.stdout.decode("utf-8", "replace")


def _set_clipboard(text: str) -> None:
    """Hand `text` to xclip, which forks a child that keeps serving the clipboard after we return.

    The child inherits our stdout/stderr, so they must not be pipes: subprocess.run() would wait
    for the pipes to close, i.e. until the next clipboard owner replaces the child. xclip's own
    errors come before the fork, so stderr goes to a file that is read only on failure.
    """
    argv = ["xclip", "-selection", "clipboard"]
    with tempfile.TemporaryFile() as stderr:
        try:
            subprocess.run(argv, input=text.encode("utf-8"), stdout=subprocess.DEVNULL, stderr=stderr,
                           timeout=COMMAND_TIMEOUT_S, check=True)
        except FileNotFoundError as exc:
            raise TypingError("xclip is not installed") from exc
        except subprocess.CalledProcessError as exc:
            stderr.seek(0)
            detail = stderr.read().decode("utf-8", "replace").strip()
            raise TypingError(f"xclip failed: {detail or exc.returncode}") from exc
        except subprocess.TimeoutExpired as exc:
            raise TypingError("xclip timed out") from exc


def kitty_window_for(kitty_ls: object, x_window_id: int) -> int | None:
    """The Kitty window id to type into: the active window of the active tab in the OS window
    whose X11 id is `x_window_id` (from `kitty @ ls`). Kitty's own "active window" can belong
    to another OS window than the one X has focused, so it is never used implicitly.
    """
    if not isinstance(kitty_ls, list):
        return None
    for os_window in kitty_ls:
        if not isinstance(os_window, dict) or os_window.get("platform_window_id") != x_window_id:
            continue
        for tab in os_window.get("tabs", []):
            if not tab.get("is_active"):
                continue
            for window in tab.get("windows", []):
                if window.get("is_active") and isinstance(window.get("id"), int):
                    return window["id"]
    return None


class XdotoolTyper:
    def type_text(self, text: str) -> None:
        window = _run(["xdotool", "getactivewindow"]).strip()
        wm_class = self._wm_class(window)
        if "kitty" in wm_class and self._kitty_send_text(window, text):
            return
        self._paste(text, terminal=any(name in wm_class for name in TERMINAL_WM_CLASSES))

    @staticmethod
    def _wm_class(window: str) -> str:
        try:
            return _run(["xprop", "-id", window, "WM_CLASS"]).lower()
        except TypingError as exc:
            log.warning("could not read WM_CLASS: %s", exc)
            return ""

    @staticmethod
    def _kitty_send_text(window: str, text: str) -> bool:
        """Send to the Kitty window inside the X-focused OS window; False if that is not possible."""
        try:
            pid = _run(["xdotool", "getwindowpid", window]).strip()
        except TypingError as exc:
            log.warning("could not get the Kitty window's PID: %s", exc)
            return False
        kitty_socket = Path(KITTY_SOCKET_TEMPLATE.format(pid=pid))
        if not kitty_socket.is_socket():
            return False
        remote = ["kitty", "@", "--to", f"unix:{kitty_socket}"]
        try:
            target = kitty_window_for(json.loads(_run(remote + ["ls"])), int(window))
            if target is None:
                log.warning("no Kitty window matches X window %s, falling back to paste", window)
                return False
            # --stdin sends the text as is, with no escape interpretation. --bracketed-paste=auto wraps
            # it in paste brackets when the program asked for them (shells, Claude Code), so its
            # newlines are pasted text, not Enter.
            _run(remote + ["send-text", "--match", f"id:{target}", "--bracketed-paste=auto", "--stdin"],
                 text.encode("utf-8"))
        except (TypingError, ValueError) as exc:
            log.warning("kitty send-text failed, falling back to paste: %s", exc)
            return False
        log.info("typed via kitty send-text (%s, window id:%s)", kitty_socket, target)
        return True

    @staticmethod
    def _paste(text: str, terminal: bool) -> None:
        try:
            previous = _run(["xclip", "-selection", "clipboard", "-o"])
        except TypingError:
            previous = None  # empty or non-text clipboard: nothing to restore
        _set_clipboard(text)
        time.sleep(CLIPBOARD_SETTLE_S)
        _run(["xdotool", "key", "--clearmodifiers", "ctrl+shift+v" if terminal else "ctrl+v"])
        time.sleep(PASTE_SETTLE_S)
        if previous:
            _set_clipboard(previous)
        log.info("typed via clipboard paste (%s)", "terminal" if terminal else "GUI")


class NotifySendNotifier:
    """Desktop notification plus a log line with the same full text."""

    def __init__(self, title: str) -> None:
        self._title = title

    def notify(self, message: str, urgent: bool = False) -> None:
        (log.error if urgent else log.info)("notify: %s", message)
        try:
            subprocess.run(
                ["notify-send", "-a", self._title, "-u", "critical" if urgent else "normal",
                 "-t", str(NOTIFY_EXPIRE_MS), self._title, message],
                capture_output=True, timeout=COMMAND_TIMEOUT_S, check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            log.warning("notify-send failed: %s", exc)
