"""The Super+R hotkey: a GNOME custom keybinding that runs the installed `votype toggle`.

The package never edits user configuration. The installed daemon adds the binding when it starts,
and only when the user has no custom keybinding for votype yet and Super+R is free; it never
changes an existing binding (the user may have moved votype to another key on purpose).
Settings are read and written with the `gsettings` command, so this needs no gi and no display.
"""

import ast
import os
import shlex
import subprocess

MEDIA_KEYS = "org.gnome.settings-daemon.plugins.media-keys"
CUSTOM_KEYBINDINGS = "custom-keybindings"
CUSTOM_SCHEMA = f"{MEDIA_KEYS}.custom-keybinding"
CUSTOM_DIR = "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/"
VOTYPE_PATH = f"{CUSTOM_DIR}votype/"
TOGGLE_COMMAND = "/usr/bin/votype toggle"
TOGGLE_BINDING = "<Super>r"
TOGGLE_NAME = "Votype"
GSETTINGS_TIMEOUT_S = 10


def _gsettings(*args: str) -> str:
    result = subprocess.run(["gsettings", *args], capture_output=True, text=True, timeout=GSETTINGS_TIMEOUT_S)
    if result.returncode != 0:
        raise OSError(f"gsettings {' '.join(args)}: {result.stderr.strip()}")
    return result.stdout.strip()


def _get(schema: str, key: str) -> str | list[str]:
    """A setting's value; gsettings prints GVariant text, which reads as a Python literal for strings and lists."""
    text = _gsettings("get", schema, key)
    return [] if text == "@as []" else ast.literal_eval(text)


def _gvariant_string(value: str) -> str:
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def _runs_votype(command: str) -> bool:
    try:
        words = shlex.split(command)
    except ValueError:
        return False
    return bool(words) and os.path.basename(words[0]) == "votype"


def ensure_toggle_hotkey() -> str:
    """Bind Super+R to `/usr/bin/votype toggle` unless a votype binding exists; return what was done."""
    try:
        paths = _get(MEDIA_KEYS, CUSTOM_KEYBINDINGS)
        for path in paths:
            schema = f"{CUSTOM_SCHEMA}:{path}"
            command, binding = _get(schema, "command"), _get(schema, "binding")
            if _runs_votype(command):
                return f"hotkey kept: {binding or 'no key'} -> {command} ({path})"
            if binding.lower() == TOGGLE_BINDING.lower():
                return f"hotkey not set: {TOGGLE_BINDING} already runs {command!r} ({path})"
        schema = f"{CUSTOM_SCHEMA}:{VOTYPE_PATH}"
        for key, value in (("name", TOGGLE_NAME), ("command", TOGGLE_COMMAND), ("binding", TOGGLE_BINDING)):
            _gsettings("set", schema, key, _gvariant_string(value))
        _gsettings("set", MEDIA_KEYS, CUSTOM_KEYBINDINGS,
                   "[" + ", ".join(_gvariant_string(p) for p in [*paths, VOTYPE_PATH]) + "]")
    except (OSError, ValueError, SyntaxError, subprocess.SubprocessError) as exc:
        return f"hotkey not set: {exc}"
    return f"hotkey set: {TOGGLE_BINDING} -> {TOGGLE_COMMAND} ({VOTYPE_PATH})"
