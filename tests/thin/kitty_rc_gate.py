"""A Kitty remote control password script for the typing tests: it runs inside the Kitty under test.

    kitty -o allow_remote_control=password -o 'remote_control_password=pw /path/kitty_rc_gate.py' ...
    environment of that Kitty: RC_GATE_CUT_ON=ls          (or send-text)

Every command is allowed. On the first `ls` (or the first send-text command that carries text), it
deletes Kitty's own socket path /tmp/kitty-socket-<pid>: the connection that sent the command still
works, every later `kitty @ --to unix:...` really fails to connect ("no such file or directory").
"""

import os

CUT_ON = os.environ.get("RC_GATE_CUT_ON", "")
EMPTY_DATA = ("", "text:", "base64:")


def _carries_text(payload) -> bool:
    return isinstance(payload, dict) and payload.get("data", "") not in EMPTY_DATA


def is_cmd_allowed(pcmd, window, from_socket, extra_data):  # noqa: ARG001 - Kitty's interface
    command = pcmd.get("cmd")
    if command == CUT_ON and (command != "send-text" or _carries_text(pcmd.get("payload"))):
        try:
            os.unlink(f"/tmp/kitty-socket-{os.getpid()}")
        except FileNotFoundError:
            pass
    return True
