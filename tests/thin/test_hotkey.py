"""The Super+R hotkey every daemon adds on start, wherever its code lives (one way to run, 2026-10-06).

Black-box: each test starts the real `votype --root R daemon --no-tray` (tests/blackbox_daemon.py), lets it
answer `votype status`, stops it, then reads the binding with the real `gsettings` and GNOME's media-keys
schema, on GLib's keyfile backend in a private XDG_CONFIG_HOME: the same tool and schema as on the desktop.
The daemon logs what it did with the hotkey in exactly one line, "hotkey set: ", "hotkey kept: " or
"hotkey not set: "; that line proves the hotkey step ran (a binding left unchanged proves nothing alone).
"""

import os
import re
import subprocess

import pytest

from tests.blackbox_daemon import daemons  # noqa: F401 - fixture

MEDIA_KEYS = "org.gnome.settings-daemon.plugins.media-keys"
CUSTOM_KEYBINDINGS = "custom-keybindings"
CUSTOM_SCHEMA = f"{MEDIA_KEYS}.custom-keybinding"
VOTYPE_PATH = "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/votype/"
USER_PATH = "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/custom0/"
HOTKEY_LINE = re.compile(r"(^|\s)hotkey (set|kept|not set): ")


@pytest.fixture(autouse=True)
def private_gsettings(tmp_path, monkeypatch):
    monkeypatch.setenv("GSETTINGS_BACKEND", "keyfile")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))


def gsettings(*args: str) -> str:
    return subprocess.run(["gsettings", *args], check=True, capture_output=True, text=True, timeout=10).stdout.strip()


def custom(path: str) -> str:
    return f"{CUSTOM_SCHEMA}:{path}"


def binding_at(path: str) -> tuple[str, str, str]:
    return tuple(gsettings("get", custom(path), key) for key in ("name", "command", "binding"))


def keybinding_list() -> str:
    return gsettings("get", MEDIA_KEYS, CUSTOM_KEYBINDINGS)


def users_binding(name: str, command: str, binding: str) -> None:
    for key, value in (("name", name), ("command", command), ("binding", binding)):
        gsettings("set", custom(USER_PATH), key, value)
    gsettings("set", MEDIA_KEYS, CUSTOM_KEYBINDINGS, f"['{USER_PATH}']")


@pytest.fixture
def daemon_run(daemons, tmp_path):
    """Factory: daemon_run(**start_args) -> the one hotkey log line of a daemon on tmp_path/root that started,
    answered `votype status` and was stopped (exit 0)."""
    runs = []

    def run(**start_args) -> str:
        daemon = daemons(tmp_path / "root", out_dir=tmp_path / f"daemon-{len(runs)}", **start_args)
        runs.append(daemon)
        assert daemon.status() == "idle"
        assert daemon.stop() == 0
        daemon.assert_no_crash()
        lines = [line for line in (daemon.stdout() + daemon.stderr()).splitlines() if HOTKEY_LINE.search(line)]
        assert len(lines) == 1, f"expected one hotkey log line, got {lines}:\n{daemon.stderr()}"
        return lines[0]

    return run


def kind(line: str) -> str:
    return HOTKEY_LINE.search(line)[2]


def test_binds_super_r_when_no_binding_exists(daemon_run):
    line = daemon_run()

    assert keybinding_list() == f"['{VOTYPE_PATH}']"
    assert binding_at(VOTYPE_PATH) == ("'Votype'", "'/usr/bin/votype toggle'", "'<Super>r'")
    assert kind(line) == "set", line


def test_keeps_the_votype_binding_the_user_already_has(daemon_run):
    """The binding as the old Deploy script left it on the user's desktop."""
    users_binding("'voice input'", "'/usr/bin/votype toggle'", "'<Super>r'")

    line = daemon_run()

    assert keybinding_list() == f"['{USER_PATH}']"
    assert binding_at(USER_PATH) == ("'voice input'", "'/usr/bin/votype toggle'", "'<Super>r'")
    assert kind(line) == "kept", line


def test_keeps_a_votype_binding_moved_to_another_key(daemon_run):
    users_binding("'dictate'", "'votype toggle'", "'<Primary><Alt>v'")

    line = daemon_run()

    assert keybinding_list() == f"['{USER_PATH}']"
    assert binding_at(USER_PATH) == ("'dictate'", "'votype toggle'", "'<Primary><Alt>v'")
    assert kind(line) == "kept", line


def test_adds_beside_the_users_other_bindings(daemon_run):
    users_binding("'terminal'", "'kitty'", "'<Super>t'")

    line = daemon_run()

    assert keybinding_list() == f"['{USER_PATH}', '{VOTYPE_PATH}']"
    assert binding_at(USER_PATH) == ("'terminal'", "'kitty'", "'<Super>t'")
    assert binding_at(VOTYPE_PATH)[1:] == ("'/usr/bin/votype toggle'", "'<Super>r'")
    assert kind(line) == "set", line


def test_never_takes_super_r_from_another_command(daemon_run):
    users_binding("'run'", "'gnome-terminal'", "'<Super>R'")

    line = daemon_run()

    assert keybinding_list() == f"['{USER_PATH}']"
    assert binding_at(USER_PATH) == ("'run'", "'gnome-terminal'", "'<Super>R'")
    assert kind(line) == "not set" and "gnome-terminal" in line, line


def test_every_later_start_keeps_the_one_binding(daemon_run):
    first = daemon_run()

    second = daemon_run()

    assert keybinding_list() == f"['{VOTYPE_PATH}']"
    assert kind(first) == "set", first
    assert kind(second) == "kept", second


def test_without_gsettings_the_daemon_still_starts(daemon_run, tmp_path):
    empty = tmp_path / "empty-path"
    empty.mkdir()
    env = {**os.environ, "PATH": str(empty)}

    line = daemon_run(env=env)  # it answered `votype status` before it was stopped

    assert kind(line) == "not set", line


def test_a_daemon_run_from_the_source_checkout_binds_super_r_on_every_start(daemon_run):
    """One way to run (user decision 2026-10-06): the daemon ensures the binding on every start, as the
    installed daemon always did; the binding still runs the installed `/usr/bin/votype toggle`."""
    daemon_run()

    assert keybinding_list() == f"['{VOTYPE_PATH}']"
    assert binding_at(VOTYPE_PATH) == ("'Votype'", "'/usr/bin/votype toggle'", "'<Super>r'")

    gsettings("reset", MEDIA_KEYS, CUSTOM_KEYBINDINGS)  # the user removed it meanwhile
    daemon_run()

    assert keybinding_list() == f"['{VOTYPE_PATH}']"  # the next start binds it again
