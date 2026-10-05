"""Typing on a private X display: into non-Kitty windows (clipboard paste) and into Kitty (`kitty @ send-text`).

Regression (2026-10-02 21:50-23:04): every dictation into Chrome and Obsidian failed with
"xclip timed out". Setting the clipboard, xclip forks a child that keeps serving the selection;
the child inherited the stdout/stderr pipes, so subprocess.run() waited for their EOF until the
5 s timeout and nothing was pasted. Kitty was unaffected (it uses `kitty @ send-text`).

Regression (2026-02-13): nothing arrived in a terminal that is not Kitty (GNOME Terminal).
Terminals paste with ctrl+shift+v; ctrl+v sends a literal ^V to the program instead.

Each test gets its own Xvfb display, window manager (metacity, for _NET_ACTIVE_WINDOW), D-Bus
session and home directory; nothing here can reach the user's display, clipboard, session bus or
settings. The targets are real applications that receive the text only by pasting: a GTK text box
(paste_target.py) like any GUI application, and xfce4-terminal (VTE, like GNOME Terminal).

Multi-line Polish output keeps its line breaks. In a terminal a typed newline is Enter, which would
run half a shell command or submit half a Claude Code prompt; votype sends the text to Kitty as a
bracketed paste whenever the program asked for it, so the newlines arrive as pasted text. The Kitty
target is a real Kitty with remote control running paste_recorder.py, which records the bytes a
shell or Claude Code would get.
"""

import logging
import os
import re
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from votype.desktop import TERMINAL_WM_CLASSES, XdotoolTyper

TARGET_SCRIPT = Path(__file__).with_name("paste_target.py")
RECORDER_SCRIPT = Path(__file__).with_name("paste_recorder.py")
SYSTEM_PYTHON = "/usr/bin/python3"  # has PyGObject; the test runner's Python does not
TARGET_TITLE = "votype-paste-target"
TERMINAL_TITLE = "votype-terminal-target"
KITTY_TITLE = "votype-kitty-target"
DICTATION = "我用 Python 写代码，100% 确定。"
MULTI_LINE_DICTATION = "第一段：先停掉服务。\n第二段：rm -rf build 然后重新构建。"
BRACKETED_PASTE = re.compile(re.escape(b"\x1b[200~") + b"(.*?)" + re.escape(b"\x1b[201~"), re.DOTALL)
MAX_TYPING_S = 2.0  # the paste itself takes ~0.3 s; the bug took the full 5 s timeout
STARTUP_TIMEOUT_S = 10.0


def wait_for(predicate, timeout_s: float = STARTUP_TIMEOUT_S, interval_s: float = 0.05):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval_s)
    raise AssertionError(f"condition not met within {timeout_s}s")


def x(*argv: str) -> str:
    return subprocess.run(list(argv), capture_output=True, text=True, timeout=5).stdout.strip()


@dataclass
class PrivateDisplay:
    env: dict
    processes: list = field(default_factory=list)

    def start(self, argv: list[str]) -> None:
        """Start an application on this display in its own D-Bus session."""
        self.processes.append(subprocess.Popen(["dbus-run-session", "--", *argv], env=self.env,
                                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))

    def open_focused(self, argv: list[str], title: str) -> str:
        """Start an application, wait for its window and focus it."""
        self.start(argv)
        window = wait_for(lambda: x("xdotool", "search", "--name", f"^{title}$")).split()[0]
        x("xdotool", "windowactivate", "--sync", window)
        wait_for(lambda: x("xdotool", "getactivewindow") == window)
        return window


@dataclass
class PrivateDesktop:
    target_file: Path

    def clipboard(self) -> str:
        return x("xclip", "-selection", "clipboard", "-o")

    def set_clipboard(self, text: str) -> None:
        subprocess.run(["xclip", "-selection", "clipboard"], input=text.encode(), timeout=5, check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def typed(self) -> str:
        return self.target_file.read_text(encoding="utf-8") if self.target_file.exists() else ""


def desktop_env(home: Path, display: str) -> dict:
    """The private desktop's own home and XDG dirs (dconf, D-Bus autolaunch write there), no outside bus."""
    env = {k: v for k, v in os.environ.items() if k != "DBUS_SESSION_BUS_ADDRESS"}
    env.update(DISPLAY=display, HOME=str(home), XDG_CONFIG_HOME=str(home / ".config"),
               XDG_CACHE_HOME=str(home / ".cache"), XDG_DATA_HOME=str(home / ".local/share"))
    home.mkdir()
    return env


@pytest.fixture
def private_display(tmp_path, monkeypatch) -> PrivateDisplay:
    read_fd, write_fd = os.pipe()
    xvfb = subprocess.Popen(["Xvfb", "-displayfd", str(write_fd), "-screen", "0", "800x600x24", "-nolisten", "tcp"],
                            pass_fds=(write_fd,), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    os.close(write_fd)
    with os.fdopen(read_fd) as displayfd:
        display = f":{displayfd.readline().strip()}"
    monkeypatch.setenv("DISPLAY", display)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    private = PrivateDisplay(desktop_env(tmp_path / "desktop-home", display), [xvfb])
    try:
        private.start(["metacity", "--no-composite"])
        wait_for(lambda: x("xprop", "-root", "_NET_SUPPORTING_WM_CHECK").startswith("_NET_SUPPORTING_WM_CHECK(WINDOW)"))
        yield private
    finally:
        for process in reversed(private.processes):  # xclip's selection owners exit with their X server
            process.terminate()
            process.wait(timeout=10)


@pytest.fixture
def private_desktop(private_display, tmp_path) -> PrivateDesktop:
    """A focused GTK text box that mirrors its content into a file."""
    target_file = tmp_path / "pasted.txt"
    private_display.open_focused([SYSTEM_PYTHON, str(TARGET_SCRIPT), TARGET_TITLE, str(target_file)], TARGET_TITLE)
    return PrivateDesktop(target_file)


@pytest.fixture
def private_terminal(private_display, tmp_path) -> PrivateDesktop:
    """A focused xfce4-terminal running `cat` into a file, with the tty in non-canonical mode
    so each pasted byte reaches the file at once (no Enter needed)."""
    target_file = tmp_path / "terminal.txt"
    reader = f"stty -icanon; exec cat > '{target_file}'"
    window = private_display.open_focused(
        ["xfce4-terminal", "--disable-server", "--title", TERMINAL_TITLE, "-x", "sh", "-c", reader], TERMINAL_TITLE)
    wm_class = x("xprop", "-id", window, "WM_CLASS").lower()
    assert "kitty" not in wm_class and any(name in wm_class for name in TERMINAL_WM_CLASSES), wm_class
    wait_for(lambda: target_file.exists())  # cat is reading
    return PrivateDesktop(target_file)


@pytest.fixture
def kitty_terminal(private_display, tmp_path):
    """Factory: kitty_terminal(bracketed_paste) -> the file recording what the program in a focused Kitty gets.

    Kitty listens on /tmp/kitty-socket-<pid> like the user's own Kitty, which is where votype looks.
    """

    def start(bracketed_paste: bool) -> Path:
        received = tmp_path / "received.bin"
        recorder = [SYSTEM_PYTHON, str(RECORDER_SCRIPT), str(received)]
        private_display.open_focused(
            ["env", "LIBGL_ALWAYS_SOFTWARE=1", "kitty", "--config", "NONE", "--title", KITTY_TITLE,
             "-o", "allow_remote_control=yes", "-o", "listen_on=unix:/tmp/kitty-socket-{kitty_pid}",
             "-o", "confirm_os_window_close=0", *recorder, *(["--bracketed-paste"] if bracketed_paste else [])],
            KITTY_TITLE)
        wait_for(Path(f"{received}.ready").exists)
        return received

    return start


def test_dictation_is_pasted_into_a_gui_window_promptly(private_desktop):
    started = time.monotonic()
    XdotoolTyper().type_text(DICTATION)
    took = time.monotonic() - started

    assert took < MAX_TYPING_S, f"typing took {took:.1f}s"
    assert wait_for(lambda: private_desktop.typed() == DICTATION, timeout_s=2.0)


def test_previous_clipboard_is_restored_after_pasting(private_desktop):
    private_desktop.set_clipboard("the user's own clipboard")

    XdotoolTyper().type_text(DICTATION)

    assert wait_for(lambda: private_desktop.typed() == DICTATION, timeout_s=2.0)
    assert private_desktop.clipboard() == "the user's own clipboard"


def test_back_to_back_dictations_all_arrive(private_desktop):
    for part in ("第一句。", "第二句。", "third."):
        XdotoolTyper().type_text(part)

    assert wait_for(lambda: private_desktop.typed() == "第一句。第二句。third.", timeout_s=2.0)


def test_dictation_is_pasted_into_a_terminal(private_terminal):
    XdotoolTyper().type_text(DICTATION)

    assert wait_for(lambda: private_terminal.typed() == DICTATION, timeout_s=2.0), private_terminal.typed()


def test_multi_line_dictation_is_pasted_into_a_gui_window_with_its_line_breaks(private_desktop):
    XdotoolTyper().type_text(MULTI_LINE_DICTATION)

    assert wait_for(lambda: private_desktop.typed() == MULTI_LINE_DICTATION, timeout_s=2.0)


def received_bytes(received: Path) -> bytes:
    """What the program got: everything that arrived within a moment of the first byte."""
    wait_for(lambda: received.stat().st_size > 0, timeout_s=5.0)
    time.sleep(0.5)
    return received.read_bytes()


def split_pastes(received: bytes) -> tuple[list[bytes], bytes]:
    """The contents of each bracketed paste, and every byte outside a complete paste (an unclosed one included)."""
    return BRACKETED_PASTE.findall(received), BRACKETED_PASTE.sub(b"", received)


def test_multi_line_dictation_reaches_kitty_as_one_bracketed_paste(kitty_terminal, caplog):
    """The program enabled bracketed paste (as shells and Claude Code do): the whole text, line breaks
    included, arrives inside one paste, and no byte arrives outside it, so no line is submitted early.
    (`kitty @ send-text --stdin` ends with an empty paste; an empty paste inserts nothing.)"""
    received = kitty_terminal(bracketed_paste=True)

    with caplog.at_level(logging.INFO, logger="votype.desktop"):
        XdotoolTyper().type_text(MULTI_LINE_DICTATION)

    assert "typed via kitty send-text" in caplog.text  # not Kitty's own clipboard paste
    pastes, outside = split_pastes(received_bytes(received))
    assert outside == b""
    assert [paste for paste in pastes if paste] == [MULTI_LINE_DICTATION.encode()]


def test_kitty_program_without_bracketed_paste_gets_the_plain_text(kitty_terminal, caplog):
    """A program that did not ask for bracketed paste must not get the bracket escape codes as input."""
    received = kitty_terminal(bracketed_paste=False)

    with caplog.at_level(logging.INFO, logger="votype.desktop"):
        XdotoolTyper().type_text(DICTATION)

    assert "typed via kitty send-text" in caplog.text
    assert received_bytes(received) == DICTATION.encode()
