"""Typing into a non-Kitty GUI window (clipboard paste) on a private X display.

Regression (2026-10-02 21:50-23:04): every dictation into Chrome and Obsidian failed with
"xclip timed out". Setting the clipboard, xclip forks a child that keeps serving the selection;
the child inherited the stdout/stderr pipes, so subprocess.run() waited for their EOF until the
5 s timeout and nothing was pasted. Kitty was unaffected (it uses `kitty @ send-text`).

Each test gets its own Xvfb display, window manager (metacity, for _NET_ACTIVE_WINDOW), D-Bus
session and home directory; nothing here can reach the user's display, clipboard, session bus or
settings. The target is a real GTK text box (paste_target.py) that receives the text through Ctrl+V
like any GUI application.
"""

import os
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

import pytest

from votype.desktop import XdotoolTyper

TARGET_SCRIPT = Path(__file__).with_name("paste_target.py")
SYSTEM_PYTHON = "/usr/bin/python3"  # has PyGObject; the test runner's Python does not
TARGET_TITLE = "votype-paste-target"
DICTATION = "我用 Python 写代码，100% 确定。"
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
def private_desktop(tmp_path, monkeypatch) -> PrivateDesktop:
    read_fd, write_fd = os.pipe()
    xvfb = subprocess.Popen(["Xvfb", "-displayfd", str(write_fd), "-screen", "0", "800x600x24", "-nolisten", "tcp"],
                            pass_fds=(write_fd,), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    os.close(write_fd)
    with os.fdopen(read_fd) as displayfd:
        display = f":{displayfd.readline().strip()}"
    monkeypatch.setenv("DISPLAY", display)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    env = desktop_env(tmp_path / "desktop-home", display)
    processes = [xvfb, subprocess.Popen(["dbus-run-session", "--", "metacity", "--no-composite"], env=env,
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)]
    target_file = tmp_path / "pasted.txt"
    try:
        wait_for(lambda: x("xprop", "-root", "_NET_SUPPORTING_WM_CHECK").startswith("_NET_SUPPORTING_WM_CHECK(WINDOW)"))
        processes.append(subprocess.Popen([SYSTEM_PYTHON, str(TARGET_SCRIPT), TARGET_TITLE, str(target_file)],
                                          env=env, stderr=subprocess.DEVNULL))
        window = wait_for(lambda: x("xdotool", "search", "--name", f"^{TARGET_TITLE}$")).split()[0]
        x("xdotool", "windowactivate", "--sync", window)
        wait_for(lambda: x("xdotool", "getactivewindow") == window)
        yield PrivateDesktop(target_file)
    finally:
        for process in reversed(processes):  # xclip's selection owners exit with their X server
            process.terminate()
            process.wait(timeout=10)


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
