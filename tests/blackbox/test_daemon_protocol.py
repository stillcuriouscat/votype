"""tests/daemon_protocol.py, the test side's copy of the socket protocol, against the real daemon and CLI."""

import json
import os
import signal
import time

import pytest

from tests import daemon_protocol, votype_cmd


def printed_socket(root) -> str:
    """The socket name `votype status` prints on its first line (root=R socket=@NAME)."""
    first = votype_cmd.run("--root", root, "status").stdout.splitlines()[0]
    return first.split(" socket=", 1)[1]


def test_socket_name_is_the_one_votype_uses(tmp_path):
    root, link = tmp_path / "root", tmp_path / "link-to-root"
    root.mkdir()
    link.symlink_to(root)
    missing = tmp_path / "not-created-yet"

    for path in (root, link, missing):
        assert printed_socket(path) == "@" + daemon_protocol.socket_name(path)[1:]
    assert daemon_protocol.socket_name(link) == daemon_protocol.socket_name(root)  # realpath
    assert not missing.exists()


def test_a_real_daemon_answers_the_protocol(daemons, tmp_path):
    root = tmp_path / "root"
    daemon = daemons(root)

    reply = daemon_protocol.send(root, "status")

    assert reply["ok"] is True and reply["status"] == "idle"
    assert daemon_protocol.peer_pid(root) == daemon.process.pid
    assert daemon_protocol.socket_in_use(root)


def test_a_bad_request_gets_one_json_line_back(daemons, tmp_path):
    root = tmp_path / "root"
    daemons(root)

    received = daemon_protocol.raw_exchange(root, b"not json\n")

    assert received.endswith(b"\n") and received.count(b"\n") == 1
    assert json.loads(received)["ok"] is False


def test_no_daemon_is_not_running(tmp_path):
    with pytest.raises(daemon_protocol.DaemonNotRunning):
        daemon_protocol.send(tmp_path / "root", "status")
    assert not daemon_protocol.socket_in_use(tmp_path / "root")


def test_a_held_socket_never_answers(tmp_path):
    root = tmp_path / "root"
    with daemon_protocol.hold_socket(root) as held:
        assert daemon_protocol.peer_pid(root) == held.pid
        with pytest.raises(TimeoutError):
            daemon_protocol.send(root, "status", timeout=0.5)
        status = votype_cmd.run("--root", root, "status")
        assert status.returncode == 1 and "Daemon: not responding" in status.stdout
    daemon_protocol.wait_socket_free(root)


def test_a_held_socket_can_ignore_sigterm(tmp_path):
    root = tmp_path / "root"
    with daemon_protocol.hold_socket(root, ignore_sigterm=True) as held:
        os.kill(held.pid, signal.SIGTERM)
        time.sleep(0.3)
        assert held.process.poll() is None and daemon_protocol.socket_in_use(root)
    daemon_protocol.wait_socket_free(root)


def test_a_fake_daemon_answers_with_its_reply(tmp_path):
    root = tmp_path / "root"
    reply = {"ok": True, "status": "recording", "polishing_model": "old-model"}  # an older daemon: no version
    with daemon_protocol.bind_fake_daemon(root, reply, tmp_path / "requests.log") as fake:
        status = votype_cmd.run("--root", root, "status")

        assert status.returncode == 0 and "Daemon: recording" in status.stdout.splitlines()
        assert [json.loads(line) for line in fake.requests()] == [{"command": "status"}]


def test_a_fake_daemon_without_a_reply_hangs_up(tmp_path):
    root = tmp_path / "root"
    with daemon_protocol.bind_fake_daemon(root, None, tmp_path / "requests.log"):
        with pytest.raises(ConnectionError, match="hung up"):
            daemon_protocol.send(root, "toggle")
