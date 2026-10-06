"""The Super+R hotkey every daemon adds on start (votype/hotkey.py), wherever its code lives.

Real `gsettings` with GNOME's media-keys schema, on GLib's keyfile backend in a private
XDG_CONFIG_HOME, so every read and write goes through the same tool and schema as on the desktop.
"""

import subprocess

import pytest

from votype import hotkey

USER_PATH = "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/custom0/"


@pytest.fixture(autouse=True)
def private_gsettings(tmp_path, monkeypatch):
    monkeypatch.setenv("GSETTINGS_BACKEND", "keyfile")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))


def gsettings(*args: str) -> str:
    return subprocess.run(["gsettings", *args], check=True, capture_output=True, text=True, timeout=10).stdout.strip()


def custom(path: str) -> str:
    return f"{hotkey.CUSTOM_SCHEMA}:{path}"


def binding_at(path: str) -> tuple[str, str, str]:
    return tuple(gsettings("get", custom(path), key) for key in ("name", "command", "binding"))


def keybinding_list() -> str:
    return gsettings("get", hotkey.MEDIA_KEYS, hotkey.CUSTOM_KEYBINDINGS)


def users_binding(name: str, command: str, binding: str) -> None:
    for key, value in (("name", name), ("command", command), ("binding", binding)):
        gsettings("set", custom(USER_PATH), key, value)
    gsettings("set", hotkey.MEDIA_KEYS, hotkey.CUSTOM_KEYBINDINGS, f"['{USER_PATH}']")


def test_binds_super_r_when_no_binding_exists():
    message = hotkey.ensure_toggle_hotkey()

    assert keybinding_list() == f"['{hotkey.VOTYPE_PATH}']"
    assert binding_at(hotkey.VOTYPE_PATH) == ("'Votype'", "'/usr/bin/votype toggle'", "'<Super>r'")
    assert message.startswith("hotkey set:")


def test_keeps_the_votype_binding_the_user_already_has():
    """The binding as the old Deploy script left it on the user's desktop."""
    users_binding("'voice input'", "'/usr/bin/votype toggle'", "'<Super>r'")

    message = hotkey.ensure_toggle_hotkey()

    assert keybinding_list() == f"['{USER_PATH}']"
    assert binding_at(USER_PATH) == ("'voice input'", "'/usr/bin/votype toggle'", "'<Super>r'")
    assert message.startswith("hotkey kept:")


def test_keeps_a_votype_binding_moved_to_another_key():
    users_binding("'dictate'", "'votype toggle'", "'<Primary><Alt>v'")

    hotkey.ensure_toggle_hotkey()

    assert keybinding_list() == f"['{USER_PATH}']"
    assert binding_at(USER_PATH) == ("'dictate'", "'votype toggle'", "'<Primary><Alt>v'")


def test_adds_beside_the_users_other_bindings():
    users_binding("'terminal'", "'kitty'", "'<Super>t'")

    hotkey.ensure_toggle_hotkey()

    assert keybinding_list() == f"['{USER_PATH}', '{hotkey.VOTYPE_PATH}']"
    assert binding_at(USER_PATH) == ("'terminal'", "'kitty'", "'<Super>t'")
    assert binding_at(hotkey.VOTYPE_PATH)[1:] == ("'/usr/bin/votype toggle'", "'<Super>r'")


def test_never_takes_super_r_from_another_command():
    users_binding("'run'", "'gnome-terminal'", "'<Super>R'")

    message = hotkey.ensure_toggle_hotkey()

    assert keybinding_list() == f"['{USER_PATH}']"
    assert binding_at(USER_PATH) == ("'run'", "'gnome-terminal'", "'<Super>R'")
    assert message.startswith("hotkey not set:") and "gnome-terminal" in message


def test_every_later_start_keeps_the_one_binding():
    hotkey.ensure_toggle_hotkey()

    message = hotkey.ensure_toggle_hotkey()

    assert keybinding_list() == f"['{hotkey.VOTYPE_PATH}']"
    assert message.startswith("hotkey kept:")


def test_without_gsettings_the_daemon_still_starts(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))

    message = hotkey.ensure_toggle_hotkey()

    assert message.startswith("hotkey not set:")


def test_a_daemon_run_from_the_source_checkout_binds_super_r_on_every_start(source_daemon, tmp_path):
    """One way to run (user decision 2026-10-06): the daemon ensures the binding on every start, as the
    installed daemon always did; the binding still runs the installed `/usr/bin/votype toggle`."""
    root = tmp_path / "root"
    first = source_daemon(root)

    assert keybinding_list() == f"['{hotkey.VOTYPE_PATH}']"
    assert binding_at(hotkey.VOTYPE_PATH) == ("'Votype'", "'/usr/bin/votype toggle'", "'<Super>r'")

    first.terminate()
    first.wait(timeout=10)
    gsettings("reset", hotkey.MEDIA_KEYS, hotkey.CUSTOM_KEYBINDINGS)  # the user removed it meanwhile
    source_daemon(root)

    assert keybinding_list() == f"['{hotkey.VOTYPE_PATH}']"  # the next start binds it again
