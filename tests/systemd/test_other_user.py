"""The daemon answers only its own user. Its socket is an abstract Unix socket, which has no file permissions:
any user of the machine can connect to it, so the daemon checks the client's uid itself (the kernel's
SO_PEERCRED). Here a second real user (tests/systemd/other_user.py) connects."""

import json

from tests import settings_db
from tests.fake_http import asr_reply
from tests.systemd.other_user import run_as_other
from tests.votype_cmd import REPO_ROOT

DAEMON_PROTOCOL = REPO_ROOT / "tests" / "daemon_protocol.py"


def exchange_as_other(root, command: str) -> dict:
    """{"received": what the daemon sent back, "ended": how} for a client of the second user."""
    result = run_as_other(["/usr/bin/python3", "-I", DAEMON_PROTOCOL, "exchange", root, command])
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def recordings(root) -> list:
    return sorted(path.name for path in root.glob("recording_*"))


def test_another_user_gets_no_reply_and_starts_no_recording(real_desktop, daemons, fake_service, tmp_path):
    root = tmp_path / "root"
    settings_db.write_rows(root, primary_asr=fake_service(asr_reply("不会用到")).base_url)
    daemon = daemons(root, env=real_desktop.env)

    for command in ("status", "toggle", "start"):
        exchange = exchange_as_other(root, command)
        assert exchange["received"] == "" and exchange["ended"] != "timeout", (command, exchange)  # hung up at once

    assert daemon.status() == "idle"
    assert daemon.recorder_pids() == []
    assert recordings(root) == []
    assert "another user" in daemon.stderr()  # the daemon says why it hung up
    # The same request from the daemon's own user does start a Recording.
    assert daemon.send("toggle")["ok"]
    assert daemon.status() == "recording" and len(daemon.recorder_pids()) == 1
