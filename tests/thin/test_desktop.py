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
