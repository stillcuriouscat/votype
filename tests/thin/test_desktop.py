"""Typing target selection, black-box: the real daemon types each dictation into the Kitty window inside the
X-focused OS window, never another one, and pastes with the key the window's real WM_CLASS asks for
(ctrl+shift+v in terminals, ctrl+v elsewhere). Real Kittys run paste_recorder.py in every window, so the
tests see which window got the text; strace shows every program the daemon ran to type it.
"""

import re
import time
from pathlib import Path

import pytest

from tests.blackbox_daemon import daemons  # noqa: F401 - fixture
from tests.dictation import (
    KITTY_SOCKET,
    KittyTarget,
    assert_nothing_reported,
    clipboard,
    focus_window,
    open_gtk_target,
    rc_gate_kitty,
    start_kitty,
    votypes,  # noqa: F401 - fixture
)
from tests.exec_trace import ExecTrace
from tests.real_session import wait_for

TEXT = "口述的文字：发给聚焦的窗口。"
SETTLE_S = 0.5  # after the text arrived: time for any stray byte to reach another window
NO_REMOTE_CONTROL = ("allow_remote_control=no", "listen_on=none", "paste_actions=quote-urls-at-prompt")


def remote_calls(execs) -> list[tuple[str, ...]]:
    return [call.argv for call in execs if call.argv[:2] == ("kitty", "@")]


def send_texts(execs) -> list[tuple[str, ...]]:
    return [argv for argv in remote_calls(execs) if "send-text" in argv]


def key_presses(execs) -> list[tuple[str, ...]]:
    return [call.argv for call in execs if call.argv[:2] == ("xdotool", "key")]


def clipboard_sets(execs) -> list[tuple[str, ...]]:
    return [call.argv for call in execs if call.argv == ("xclip", "-selection", "clipboard")]


def arrived(window, text: str, before: int = 0) -> list[bytes]:
    """The non-empty pastes `window` got after its first `before` pastes, once they hold `text`; then a moment more."""
    wait_for(lambda: len(b"".join(window.pastes()[before:])) >= len(text.encode()), timeout_s=10)
    time.sleep(SETTLE_S)
    return window.pastes()[before:]


def set_pid(session, window: str, pid: int) -> None:
    """Make X say `window` belongs to process `pid` (_NET_WM_PID), as a Kitty OS window of another instance."""
    session.run("xprop", "-id", window, "-f", "_NET_WM_PID", "32c", "-set", "_NET_WM_PID", str(pid))
    assert session.run("xdotool", "getwindowpid", window) == str(pid)


def test_picks_active_window_of_active_tab_in_focused_os_window(real_desktop, tmp_path, votypes):  # noqa: F811
    """One Kitty with two OS windows: OS window 1 has w1; OS window 2 has an inactive tab (w3, its active
    window) and the active tab (w4 inactive, w5 active). Only the active window of the active tab of the
    OS window X has focused gets the text."""
    kitty = start_kitty(real_desktop, tmp_path, "kitty-target")
    w3 = kitty.launch(tmp_path / "w3.bin", "--type=os-window", "--title", "second")
    w4 = kitty.launch(tmp_path / "w4.bin", "--type=tab", "--match", f"id:{w3.id}")
    w5 = kitty.launch(tmp_path / "w5.bin", "--type=window", "--match", f"id:{w4.id}")
    listed = kitty.ls()
    kitty.first.id = listed[0]["tabs"][0]["windows"][0]["id"]
    w1 = kitty.first
    structure = [[(tab["is_active"], [(window["id"], window["is_active"]) for window in tab["windows"]])
                  for tab in os_window["tabs"]] for os_window in listed]
    assert structure == [[(True, [(w1.id, True)])],
                         [(False, [(w3.id, True)]), (True, [(w4.id, False), (w5.id, True)])]], structure
    first, second = (str(os_window["platform_window_id"]) for os_window in listed)
    for os_window in (first, second):
        assert real_desktop.run("xprop", "-id", os_window, "_NET_WM_PID") == f"_NET_WM_PID(CARDINAL) = {kitty.pid}"
    votype = votypes(real_desktop, trace=ExecTrace(tmp_path / "exec.txt"))

    focus_window(real_desktop, second)
    one = votype.dictate("口述一：发到第二个系统窗口。")
    assert arrived(w5, "口述一：发到第二个系统窗口。") == ["口述一：发到第二个系统窗口。".encode()]
    assert (w1.received_bytes(), w3.received_bytes(), w4.received_bytes()) == (b"", b"", b"")
    focus_window(real_desktop, first)
    two = votype.dictate("口述二：发到第一个系统窗口。")
    assert arrived(w1, "口述二：发到第一个系统窗口。") == ["口述二：发到第一个系统窗口。".encode()]

    for dictation, target in ((one, w5), (two, w1)):
        sends = send_texts(dictation.execs)
        assert len(sends) == 1 and sends[0][5:7] == ("--match", f"id:{target.id}"), sends
        assert not key_presses(dictation.execs) and not [c for c in dictation.execs if c.name == "xclip"]
    assert w5.pastes() == ["口述一：发到第二个系统窗口。".encode()]
    assert w3.received_bytes() == b"" and w4.received_bytes() == b""
    assert_nothing_reported(votype)


def two_kittys_one_without_remote_control(session, tmp_path) -> tuple[KittyTarget, KittyTarget]:
    """Kitty A (remote control on its socket) and the focused Kitty B (no remote control), whose OS window
    claims A's pid: votype asks A, whose `ls` has no OS window with B's X id."""
    a = start_kitty(session, tmp_path, "kitty-a")
    b = start_kitty(session, tmp_path, "kitty-b", options=NO_REMOTE_CONTROL)
    set_pid(session, b.os_window, a.pid)
    assert int(b.os_window) not in [os_window["platform_window_id"] for os_window in a.ls()]
    assert session.run("xdotool", "getactivewindow") == b.os_window
    return a, b


def assert_pasted_once(dictation, session, kitty: KittyTarget, text: str) -> None:
    """The text went through the clipboard once (empty before: votype restores nothing) and one ctrl+shift+v,
    and the focused Kitty's program got it as one paste."""
    assert len(clipboard_sets(dictation.execs)) == 1, dictation.execs
    assert key_presses(dictation.execs) == [("xdotool", "key", "--clearmodifiers", "ctrl+shift+v")]
    assert clipboard(session).stdout == text.encode()
    assert arrived(kitty.first, text) == [text.encode()]


def test_unknown_x_window_has_no_target(real_desktop, tmp_path, votypes):  # noqa: F811
    a, b = two_kittys_one_without_remote_control(real_desktop, tmp_path)
    assert clipboard(real_desktop).returncode != 0  # empty
    votype = votypes(real_desktop, trace=ExecTrace(tmp_path / "exec.txt"))

    dictation = votype.dictate(TEXT)

    assert ("kitty", "@", "--to", f"unix:{a.socket}", "ls") in remote_calls(dictation.execs)
    assert send_texts(dictation.execs) == []
    assert_pasted_once(dictation, real_desktop, b, TEXT)
    assert a.first.received_bytes() == b""
    assert_nothing_reported(votype)


@pytest.mark.parametrize("refusal", ["remote-control-off", "password-not-given"])
def test_kitty_that_refuses_remote_control_gets_the_text_pasted(real_desktop, tmp_path, votypes, refusal):  # noqa: F811
    """The focused Kitty does not take remote control (allow_remote_control=no: it opens no socket; or a
    password the daemon does not have: `kitty @ ls` fails): votype pastes, the text arrives whole, and with a
    socket that refused, the daemon's log says it fell back. (Replaces the in-process test of malformed
    `kitty @ ls` replies; user decision 2026-10-07.)"""
    options = {"remote-control-off": ("allow_remote_control=no", f"listen_on=unix:{KITTY_SOCKET.format(pid='{kitty_pid}')}"),
               "password-not-given": ("allow_remote_control=password", "remote_control_password=pw ls",
                                      f"listen_on=unix:{KITTY_SOCKET.format(pid='{kitty_pid}')}")}[refusal]
    kitty = start_kitty(real_desktop, tmp_path, "kitty-target", options=(*options, "paste_actions=quote-urls-at-prompt"))
    assert Path(kitty.socket).exists() == (refusal == "password-not-given")
    votype = votypes(real_desktop, trace=ExecTrace(tmp_path / "exec.txt"))

    dictation = votype.dictate(TEXT)

    assert_pasted_once(dictation, real_desktop, kitty, TEXT)
    if refusal == "password-not-given":
        assert remote_calls(dictation.execs) == [("kitty", "@", "--to", f"unix:{kitty.socket}", "ls")]
        assert "kitty ls failed, falling back to paste" in votype.daemon.stderr()
    else:
        assert remote_calls(dictation.execs) == []
    assert_nothing_reported(votype)


def test_kitty_send_text_uses_the_focused_windows_own_socket(real_desktop, tmp_path, votypes):  # noqa: F811
    """Regression (2026-10-02): the legacy daemon took the first /tmp/kitty-socket* in sort order,
    so a second kitty (a test session on another display) received the user's dictation."""
    one = start_kitty(real_desktop, tmp_path, "kitty-one")
    two = start_kitty(real_desktop, tmp_path, "kitty-two")
    decoy, target = sorted((one, two), key=lambda kitty: kitty.socket)
    assert decoy.socket < target.socket  # the other kitty's socket sorts first, as in the incident
    focus_window(real_desktop, target.os_window)
    window = target.active_window()
    votype = votypes(real_desktop, trace=ExecTrace(tmp_path / "exec.txt"))

    dictation = votype.dictate("你好")

    assert {argv[3] for argv in remote_calls(dictation.execs)} == {f"unix:{target.socket}"}
    assert [argv[5:7] for argv in send_texts(dictation.execs)] == [("--match", f"id:{window}")]
    assert arrived(target.first, "你好") == ["你好".encode()]
    assert decoy.first.received_bytes() == b""
    assert not key_presses(dictation.execs) and not [c for c in dictation.execs if c.name == "xclip"]
    assert_nothing_reported(votype)


@pytest.mark.parametrize("failure", ["send-text fails", "no window in the focused OS window"])
def test_kitty_that_cannot_take_the_text_gets_it_pasted(real_desktop, tmp_path, votypes, failure):  # noqa: F811
    """The Legacy version fell back to the clipboard when `kitty @ send-text` failed; the text must
    still arrive, pasted with ctrl+shift+v (ported from the unmerged a3c17c98 worktree). The send-text
    failure is real: Kitty's socket path is gone after `ls` (kitty_rc_gate.py)."""
    text = "你好\n第二行"
    if failure == "send-text fails":
        focused = rc_gate_kitty(real_desktop, tmp_path, "kitty-target", "ls",
                                options=("paste_actions=quote-urls-at-prompt",))
        env = focused.rc_env()
    else:
        _, focused = two_kittys_one_without_remote_control(real_desktop, tmp_path)
        env = real_desktop.env
    assert clipboard(real_desktop).returncode != 0  # empty
    votype = votypes(real_desktop, env=env, trace=ExecTrace(tmp_path / "exec.txt"))

    dictation = votype.dictate(text)

    assert [argv[-1] for argv in remote_calls(dictation.execs)].count("ls") == 1
    assert bool(send_texts(dictation.execs)) == (failure == "send-text fails")
    assert_pasted_once(dictation, real_desktop, focused, text)
    assert_nothing_reported(votype)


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
def test_paste_key_follows_the_real_wm_class(real_desktop, tmp_path, votypes, wm_class, paste_key):  # noqa: F811
    """Regression (2026-02-13): GNOME Terminal received a literal ^V instead of the dictation, because
    terminals paste with ctrl+shift+v. Browsers and editors paste with ctrl+v."""
    target = open_gtk_target(real_desktop, tmp_path)
    instance, class_name = re.fullmatch(r'WM_CLASS\(STRING\) = "(.*)", "(.*)"', wm_class).groups()
    real_desktop.run("xdotool", "set_window", "--classname", instance, "--class", class_name, target.window)
    assert real_desktop.run("xprop", "-id", target.window, "WM_CLASS") == wm_class
    pid = real_desktop.run("xdotool", "getwindowpid", target.window)
    assert pid and not Path(KITTY_SOCKET.format(pid=pid)).exists()
    assert clipboard(real_desktop).returncode != 0  # empty
    votype = votypes(real_desktop, trace=ExecTrace(tmp_path / "exec.txt"))

    dictation = votype.dictate("你好", arrived=(lambda: target.typed() == "你好") if paste_key == GUI else None)

    window = target.window
    allowed = {("xdotool", "getactivewindow"), ("xprop", "-id", window, "WM_CLASS"),
               ("xdotool", "getwindowpid", window), ("xdotool", "key", "--clearmodifiers", paste_key),
               ("xclip", "-selection", "clipboard", "-o"), ("xclip", "-selection", "clipboard")}
    calls = [call.argv for call in dictation.execs]
    assert set(calls) <= allowed, calls  # nothing else: no notify-send, no kitty
    assert [argv[-1] for argv in key_presses(dictation.execs)] == [paste_key]
    if paste_key == GUI:
        assert target.typed() == "你好"
    assert_nothing_reported(votype)
