"""Typing target selection: the Kitty window inside the X-focused OS window, never another one."""

from votype.desktop import kitty_window_for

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
    import json
    import socket

    from votype import desktop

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
