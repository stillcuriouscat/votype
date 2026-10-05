"""Typing target selection: the Kitty window inside the X-focused OS window, never another one;
the paste key (ctrl+shift+v in terminals, ctrl+v elsewhere) chosen from the window's WM_CLASS."""

import json
import socket

import pytest

from votype import desktop
from votype.desktop import TypingError, XdotoolTyper, kitty_window_for

LS = [
    {"id": 1, "platform_window_id": 1001, "tabs": [
        {"id": 1, "is_active": True, "windows": [{"id": 1, "is_active": True}]},
    ]},
    {"id": 2, "platform_window_id": 2002, "tabs": [
        {"id": 2, "is_active": False, "windows": [{"id": 3, "is_active": True}]},
        {"id": 3, "is_active": True, "windows": [
            {"id": 4, "is_active": False}, {"id": 5, "is_active": True},
        ]},
    ]},
]


def test_picks_active_window_of_active_tab_in_focused_os_window():
    assert kitty_window_for(LS, 2002) == 5
    assert kitty_window_for(LS, 1001) == 1


def test_unknown_x_window_has_no_target():
    assert kitty_window_for(LS, 9999) is None


def test_malformed_listing_has_no_target():
    assert kitty_window_for([{"platform_window_id": 1001, "tabs": [{"is_active": True}]}], 1001) is None
    assert kitty_window_for({"not": "a list"}, 1001) is None


def test_kitty_send_text_uses_the_focused_windows_own_socket(tmp_path, monkeypatch):
    """Regression (2026-10-02): the legacy daemon took the first /tmp/kitty-socket* in sort order,
    so a second kitty (a test session on another display) received the user's dictation."""
    sockets = {}
    for pid in ("2355595", "8887"):  # the other kitty sorts first, as in the incident
        path = tmp_path / f"kitty-socket-{pid}"
        sockets[pid] = socket.socket(socket.AF_UNIX)
        sockets[pid].bind(str(path))
    monkeypatch.setattr(desktop, "KITTY_SOCKET_TEMPLATE", str(tmp_path / "kitty-socket-{pid}"))
    calls = []

    def fake_run(argv, input_bytes=None):
        calls.append(argv)
        if argv[:2] == ["xdotool", "getwindowpid"]:
            return "8887\n"
        if argv[-1] == "ls":
            return json.dumps([{"id": 1, "platform_window_id": 48234510, "tabs": [
                {"id": 1, "is_active": True, "windows": [{"id": 1, "is_active": True}]}]}])
        return ""

    monkeypatch.setattr(desktop, "_run", fake_run)
    try:
        assert desktop.XdotoolTyper._kitty_send_text("48234510", "你好")
    finally:
        for s in sockets.values():
            s.close()
    remote_targets = {argv[3] for argv in calls if argv[:2] == ["kitty", "@"]}
    assert remote_targets == {f"unix:{tmp_path / 'kitty-socket-8887'}"}


@pytest.mark.parametrize("failure", ["send-text fails", "no window in the focused OS window"])
def test_kitty_that_cannot_take_the_text_gets_it_pasted(tmp_path, monkeypatch, failure):
    """The Legacy version fell back to the clipboard when `kitty @ send-text` failed; the text must
    still arrive, pasted with ctrl+shift+v (ported from the unmerged a3c17c98 worktree)."""
    monkeypatch.setattr(desktop, "KITTY_SOCKET_TEMPLATE", str(tmp_path / "kitty-socket-{pid}"))
    focused_os_window = 48234510 if failure == "send-text fails" else 999
    calls, clipboard = [], []

    def fake_run(argv, input_bytes=None):
        calls.append(argv)
        if argv[:2] == ["xdotool", "getactivewindow"]:
            return "48234510\n"
        if argv[0] == "xprop":
            return 'WM_CLASS(STRING) = "kitty", "kitty"\n'
        if argv[:2] == ["xdotool", "getwindowpid"]:
            return "8887\n"
        if argv[-1] == "ls":
            return json.dumps([{"id": 1, "platform_window_id": focused_os_window, "tabs": [
                {"id": 1, "is_active": True, "windows": [{"id": 1, "is_active": True}]}]}])
        if "send-text" in argv:
            raise TypingError("kitty @ --to failed: No matching windows")
        if argv[:3] == ["xclip", "-selection", "clipboard"]:
            raise TypingError("empty clipboard")
        return ""

    monkeypatch.setattr(desktop, "_run", fake_run)
    monkeypatch.setattr(desktop, "_set_clipboard", clipboard.append)
    monkeypatch.setattr(desktop.time, "sleep", lambda _s: None)
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(tmp_path / "kitty-socket-8887"))
        XdotoolTyper().type_text("你好\n第二行")

    assert clipboard == ["你好\n第二行"]
    assert [argv[-1] for argv in calls if argv[:2] == ["xdotool", "key"]] == ["ctrl+shift+v"]
    assert any("send-text" in argv for argv in calls) == (failure == "send-text fails")


# WM_CLASS as `xprop -id <window> WM_CLASS` prints it for real windows (read from Ubuntu 24.04 desktops).
TERMINAL = "ctrl+shift+v"
GUI = "ctrl+v"


@pytest.mark.parametrize("wm_class, paste_key", [
    ('WM_CLASS(STRING) = "gnome-terminal-server", "Gnome-terminal"', TERMINAL),
    ('WM_CLASS(STRING) = "gnome-terminal-server", "Gnome-terminal-server"', TERMINAL),
    ('WM_CLASS(STRING) = "konsole", "konsole"', TERMINAL),
    ('WM_CLASS(STRING) = "xfce4-terminal", "Xfce4-terminal"', TERMINAL),
    ('WM_CLASS(STRING) = "kitty", "kitty"', TERMINAL),  # a Kitty without a remote-control socket
    ('WM_CLASS(STRING) = "google-chrome", "Google-chrome"', GUI),
    ('WM_CLASS(STRING) = "Navigator", "firefox_firefox"', GUI),
    ('WM_CLASS(STRING) = "obsidian", "obsidian"', GUI),
    ('WM_CLASS(STRING) = "code", "Code"', GUI),
    ('WM_CLASS(STRING) = "sublime_text", "Sublime_text"', GUI),
], ids=["gnome-terminal", "gnome-terminal-server", "konsole", "xfce4-terminal", "kitty-no-socket", "chrome",
        "firefox", "obsidian", "vscode", "sublime"])
def test_paste_key_follows_the_real_wm_class(tmp_path, monkeypatch, wm_class, paste_key):
    """Regression (2026-02-13): GNOME Terminal received a literal ^V instead of the dictation, because
    terminals paste with ctrl+shift+v. Browsers and editors paste with ctrl+v."""
    keys = []

    def fake_run(argv, input_bytes=None):
        if argv[:2] == ["xdotool", "getactivewindow"]:
            return "48234510\n"
        if argv[0] == "xprop":
            return wm_class + "\n"
        if argv[:2] == ["xdotool", "getwindowpid"]:
            return "999999\n"
        if argv[:2] == ["xdotool", "key"]:
            keys.append(argv[-1])
            return ""
        if argv[:3] == ["xclip", "-selection", "clipboard"]:
            raise TypingError("empty clipboard")
        raise AssertionError(f"unexpected command {argv}")

    monkeypatch.setattr(desktop, "KITTY_SOCKET_TEMPLATE", str(tmp_path / "kitty-socket-{pid}"))
    monkeypatch.setattr(desktop, "_run", fake_run)
    monkeypatch.setattr(desktop, "_set_clipboard", lambda text: None)

    XdotoolTyper().type_text("你好")

    assert keys == [paste_key]
