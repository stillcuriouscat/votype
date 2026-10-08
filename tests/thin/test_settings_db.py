"""The settings store without defaults: everything read from settings.db, saved all at once.

Black-box: votype runs as a process (tests/votype_cmd.py), saves go through votype's own save paths
(`votype settings set`, the daemon's settings page), and settings.db is read and prepared with plain
sqlite3 (tests/settings_db.py). The save paths check every service that is on, so where a save is under
test the services that are on are fakes that pass their checks.
"""

import os
import socket
import sqlite3
import subprocess
import threading
import time
from pathlib import Path

import pytest

from tests import settings_db, votype_cmd
from tests.blackbox_daemon import daemons  # noqa: F401 - fixture
from tests.fake_http import LONG_PRIMARY, asr_reply, openai_endpoint
from tests.real_session import tone_wav, wait_for
from tests.settings_page_client import settings_page

SCHEMA = "CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL)"
# Every setting but the timeouts (no rows: their defaults), with service addresses nobody answers (only for
# states no save checks). As stored rows: {key: value} of the rows that exist.
FULL = {key: value for key, value in settings_db.full_rows({
    "primary-asr": "http://10.0.0.1:8040/v1",
    "secondary-asr": "http://10.0.0.2:8050/v1", "secondary-asr-state": "on",
    "polishing-endpoint": "http://10.0.0.3:8317/v1", "polish": "on",
    "polishing-model": "gpt-x", "api-key-file": "/keys/client_api_key",
    "phoneme-service": "http://10.0.0.4:8060/v1", "phoneme-service-state": "off",
    "single-asr": "primary-asr",
}).items() if value}


@pytest.fixture
def root(config_root) -> Path:
    return config_root


@pytest.fixture
def key_file(tmp_path) -> Path:
    path = tmp_path / "client_api_key"
    path.write_text("test-secret-key\n")
    return path


@pytest.fixture
def full_with_fakes(fake_service, key_file):
    """FULL with the services that are on replaced by fakes that pass their checks (gpt-x is offered, the
    key file is readable); the Phoneme service stays off at 10.0.0.4. Returns (rows, fake services)."""
    primary = fake_service(asr_reply(""))
    secondary = fake_service(asr_reply(""))
    polishing = fake_service(openai_endpoint("x", ["gpt-x", "other"]))
    rows = dict(FULL, **{"primary-asr": primary.base_url, "secondary-asr": secondary.base_url,
                         "polishing-endpoint": polishing.base_url, "api-key-file": str(key_file)})
    return rows, (primary, secondary, polishing)


def votype(root, *args, **run_args):
    return votype_cmd.run("--root", root, *args, **run_args)


def show(root) -> dict:
    result = votype(root, "settings", "show")
    assert result.returncode == 0, result.stderr
    return dict(line.split(" = ", 1) for line in result.stdout.splitlines())


def status_lines(root) -> list[str]:
    """`votype status` with no daemon on the root (it exits 1: not running)."""
    result = votype(root, "status")
    assert result.returncode == 1, (result.stdout, result.stderr)
    return result.stdout.splitlines()


def handwritten_db(root, rows: list[tuple[str, str]]) -> None:
    root.mkdir(parents=True)
    with sqlite3.connect(root / "settings.db") as db:
        db.execute(SCHEMA)
        db.executemany("INSERT INTO settings VALUES (?, ?, 'now')", rows)
    db.close()


def page_of(daemons, root):
    return settings_page(daemons(root))


def request_counts(services) -> list[int]:
    return [len(service.requests) for service in services]


def test_nothing_is_configured_without_a_database(root):
    assert "Polishing model: not set up" in status_lines(root)
    assert not root.exists()


# The addresses `votype setup` suggests (prompts only, never a fallback; tests/features/conftest.py).
SUGGESTED_PORTS = (8040, 8050, 8060, 8317)
URL_KEYS = ("primary-asr", "secondary-asr", "polishing-endpoint", "phoneme-service")
# Every command that ends by itself and needs no terminal (setup is left out: it suggests the addresses).
COMMANDS = (("--version",), ("--help",), ("status",), ("settings", "show"), ("settings", "asr"),
            ("settings", "models"), ("settings", "page"), ("settings", "set", "polish", "on"),
            ("settings", "set", "secondary-asr-state", "on"), ("settings", "set", "phoneme-service-state", "on"),
            ("start",), ("stop",), ("kill",))


class Listener:
    """A TCP listener on 127.0.0.1:port that accepts and counts every connection (it never answers)."""

    def __init__(self, port: int):
        self.port = port
        self.connections: list[tuple] = []
        self.socket = socket.create_server(("127.0.0.1", port))
        self.socket.settimeout(0.2)
        self.stopping = threading.Event()
        self.thread = threading.Thread(target=self._accept, daemon=True)
        self.thread.start()

    def _accept(self) -> None:
        while not self.stopping.is_set():
            try:
                connection, peer = self.socket.accept()
            except (TimeoutError, OSError):
                continue
            self.connections.append(peer)
            connection.close()

    def close(self) -> None:
        self.stopping.set()
        self.thread.join(timeout=5)
        self.socket.close()


@pytest.fixture
def suggested_ports():
    """Listeners on the four addresses `votype setup` suggests; each first proves it sees a connection."""
    listeners = [Listener(port) for port in SUGGESTED_PORTS]
    for listener in listeners:
        socket.create_connection(("127.0.0.1", listener.port), timeout=5).close()
        wait_for(lambda: len(listener.connections) == 1, timeout_s=5)  # noqa: B023 - called at once
        listener.connections.clear()
    yield listeners
    for listener in listeners:
        listener.close()


@pytest.mark.xdist_group("suggested-ports")  # the Setup scenarios run fake services on these ports too
def test_no_command_contacts_or_names_the_addresses_setup_suggests(root, real_desktop, daemons, fake_service,
                                                                  suggested_ports, tmp_path):
    """Settings live only in settings.db (R6): no built-in default address. On an empty root and on a root
    with only a primary ASR service, every command, the daemon with one dictation and its settings page
    neither contact the four addresses `votype setup` suggests nor name them (a default would show as a
    connection or in the output)."""
    recording = tone_wav(tmp_path / "tone.wav", 0.5, amplitude=3000)
    primary = fake_service(asr_reply(LONG_PRIMARY))
    outputs = []

    def run_all(env) -> None:
        for command in (*COMMANDS, ("transcribe", recording)):
            result = votype_cmd.run("--root", root, *command, env=env, timeout=60)
            outputs.append(result.stdout + result.stderr)
        daemon = daemons(root, env=env)
        page = settings_page(daemon)
        status, _headers, html = page.request("GET", f"/?token={page.token}", token=False)
        assert status == 200
        outputs.append(html.decode("utf-8", errors="replace") + repr(page.settings()))
        for _ in range(2):
            outputs.append(votype_cmd.run("--root", root, "toggle", env=env).stdout)
            if daemon.status() == "recording":
                real_desktop.play(recording, into=daemon.recording())
        daemon.wait_status("idle", timeout_s=30)
        assert daemon.stop() == 0
        outputs.append(daemon.stdout() + daemon.stderr() + daemon.errors_log())

    run_all(real_desktop.env)  # the empty root
    configured = votype_cmd.run("--root", root, "settings", "set", "primary-asr", primary.base_url,
                                env=real_desktop.env)
    assert configured.returncode == 0, configured.stderr
    rows = settings_db.read_rows(root)  # minimal: one service, nothing else with an address
    assert rows["primary-asr"] == primary.base_url and not [key for key in URL_KEYS if key != "primary-asr"
                                                             and rows.get(key)], rows
    run_all(real_desktop.env)

    assert primary.requests  # control: the commands did reach the configured service
    assert [(listener.port, listener.connections) for listener in suggested_ports] == [
        (port, []) for port in SUGGESTED_PORTS]
    notified = real_desktop.notifications_before_barrier()
    assert any("not set up" in n.body.lower() for n in notified), notified  # control: the empty root's toggle
    shown = "\n".join(outputs + [f"{n.summary}\n{n.body}" for n in notified])
    assert not [port for port in SUGGESTED_PORTS if f":{port}" in shown], shown


def test_a_database_without_the_primary_asr_url_is_not_configured(root):
    handwritten_db(root, [("polishing-model", "gpt-x")])

    lines = status_lines(root)

    assert "Polishing model: not set up" in lines  # configured, it would say gpt-x


def test_save_then_load_returns_exactly_what_was_saved(root, daemons, full_with_fakes):
    rows, _services = full_with_fakes
    page = page_of(daemons, root)

    status, reply = page.save(rows)

    assert (status, reply["ok"]) == (200, True), reply
    assert settings_db.read_rows(root) == rows
    assert show(root) == rows


def test_settings_that_are_not_set_have_no_row(root, daemons, full_with_fakes):
    rows, _services = full_with_fakes
    page = page_of(daemons, root)
    assert page.save(rows)[1]["ok"]

    status, reply = page.save(dict(rows, **{"phoneme-service": "", "api-key-file": "", "polish": "off"}))

    assert (status, reply["ok"]) == (200, True), reply
    stored = settings_db.read_rows(root)
    assert "phoneme-service" not in stored and "api-key-file" not in stored
    assert stored["polish"] == "off" and stored["phoneme-service-state"] == "off"


def test_save_is_all_or_nothing(root, daemons, full_with_fakes):
    """A failure in the middle of a save leaves the previous Settings intact (one transaction)."""
    rows, _services = full_with_fakes
    settings_db.write_rows(root, FULL)  # 10 rows
    changed = dict(rows, **{"polish": "off", "polishing-model": "other", "phoneme-service": "http://10.0.0.5:8060/v1",
                            "single-asr": "secondary-asr"})
    assert sum(changed[key] != FULL[key] for key in FULL) >= 8
    settings_db.inject_write_failure(root, 9)  # the 10th row write of a save fails: its last one
    page = page_of(daemons, root)

    status, reply = page.save(changed)

    assert status == 500 and reply["ok"] is False, (status, reply)
    assert settings_db.read_rows(root) == FULL


def test_a_missing_switch_row_is_on_when_the_service_has_a_url(root):
    """Databases written before the switches existed held only URLs, and every URL was used."""
    handwritten_db(root, [("primary-asr", "http://a:1/v1"), ("secondary-asr", "http://b:1/v1")])

    shown = show(root)

    assert shown["secondary-asr-state"] == "on"
    assert shown["polish"] == "off" and shown["phoneme-service-state"] == "off"
    assert shown["polishing-endpoint"] == shown["polishing-model"] == shown["api-key-file"] == "(not set)"


def test_unknown_stored_values_are_ignored(root):
    settings_db.write_rows(root, FULL)
    settings_db.update_rows(root, {"secondary-asr-state": "later", "single-asr": "tertiary-asr"})

    shown = show(root)

    assert shown["secondary-asr-state"] == "on"  # unknown switch value: decided by the stored URL
    assert shown["single-asr"] == "primary-asr"


@pytest.mark.parametrize("change,problem", [
    ({"secondary-asr": "", "secondary-asr-state": "on"}, "secondary ASR service is on but has no URL"),
    ({"phoneme-service": "localhost:8060"}, "Phoneme service: invalid URL"),
    ({"polishing-model": ""}, "no Polishing model"),
    ({"api-key-file": ""}, "no API key file"),
    ({"polish": "off", "single-asr": "secondary-asr", "secondary-asr-state": "off"},
     "single ASR (secondary-asr) is off"),
])
def test_problems_name_what_is_missing(root, daemons, change, problem):
    settings_db.write_rows(root, FULL)
    page = page_of(daemons, root)

    status, reply = page.save(dict(FULL, **change))

    assert status == 200 and reply["ok"] is False, reply
    assert any(problem in found for found in reply["errors"]), reply["errors"]
    assert settings_db.read_rows(root) == FULL


def test_complete_settings_have_no_problems(root, daemons, full_with_fakes):
    rows, (primary, _secondary, _polishing) = full_with_fakes
    page = page_of(daemons, root)

    status, reply = page.save(rows)
    assert (status, reply["ok"]) == (200, True), reply  # problems are found first and would block the save

    status, reply = page.save({"primary-asr": primary.base_url})
    assert (status, reply["ok"]) == (200, True), reply


def test_with_value_rejects_a_url_for_a_setting_that_is_not_a_url(root, daemons, full_with_fakes):
    rows, services = full_with_fakes
    settings_db.write_rows(root, rows)
    for key in ("polish", "single-asr", "secondary-asr-state"):
        before = request_counts(services)

        result = votype(root, "settings", "set", key, "http://127.0.0.1:1/v1")

        assert result.returncode == 1
        assert f"invalid {key}" in result.stderr
        assert settings_db.read_rows(root) == rows
        assert request_counts(services) == before, key  # rejected before any service is checked
    result = votype(root, "settings", "set", "tertiary-asr", "http://127.0.0.1:1/v1")
    assert result.returncode == 2 and "tertiary-asr" in result.stderr

    status, reply = page_of(daemons, root).save(dict(rows, **{"tertiary-asr": "http://127.0.0.1:1/v1"}))

    assert reply["ok"] is False and "unknown setting" in reply["errors"][0], (status, reply)
    assert settings_db.read_rows(root) == rows


def test_with_value_parses_the_command_line_forms(root, full_with_fakes, tmp_path):
    rows, _services = full_with_fakes
    settings_db.write_rows(root, rows)
    home = tmp_path / "home"
    home.mkdir()
    (home / "k").write_text("home-key\n")
    env = dict(os.environ, HOME=str(home))

    assert votype(root, "settings", "set", "secondary-asr-state", "off", env=env).returncode == 0
    assert settings_db.read_rows(root)["secondary-asr-state"] == "off"
    assert votype(root, "settings", "set", "api-key-file", "~/k", env=env).returncode == 0  # no shell: a literal ~
    assert settings_db.read_rows(root)["api-key-file"] == str(home / "k")
    assert votype(root, "settings", "set", "polish", "maybe", env=env).returncode == 1
    empty = tmp_path / "empty-root"
    result = votype(empty, "settings", "set", "polish", "on", env=env)
    assert result.returncode == 1 and "votype setup" in result.stderr


def test_load_reads_fresh_after_another_process_writes(root, daemons, full_with_fakes, fake_service):
    """A long-lived process (the daemon) sees another process's save on its next load, with no restart."""
    rows, _services = full_with_fakes
    settings_db.write_rows(root, rows)
    page = page_of(daemons, root)
    assert page.settings()["rows"]["primary-asr"] == rows["primary-asr"]
    other_primary = fake_service(asr_reply(""))

    assert votype(root, "settings", "set", "primary-asr", other_primary.base_url).returncode == 0

    assert page.settings()["rows"]["primary-asr"] == other_primary.base_url


def finish_times(processes: list[subprocess.Popen]) -> list:
    """Wait for each process in its own thread; [(exit code, stderr, time.monotonic() at its exit)]."""
    results = [None] * len(processes)

    def wait(i, process):
        _out, err = process.communicate(timeout=60)
        results[i] = (process.returncode, err, time.monotonic())

    threads = [threading.Thread(target=wait, args=(i, p)) for i, p in enumerate(processes)]
    for thread in threads:
        thread.start()
    return results, threads


@pytest.mark.timeout(300)
def test_concurrent_writers_and_readers_do_not_fail(root, fake_service):
    """Several processes writing and reading at once: no 'database is locked' errors, last write wins."""
    services = [fake_service(asr_reply("")) for _ in range(40)]
    failures = []

    def writer():
        for service in services:
            for args in (("settings", "set", "primary-asr", service.base_url), ("settings", "show")):
                result = votype(root, *args, timeout=60)
                if result.returncode != 0:
                    failures.append((args, result.returncode, result.stderr))

    threads = [threading.Thread(target=writer) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert failures == []
    assert settings_db.read_rows(root)["primary-asr"] == services[-1].base_url

    # A writer holding the database: votype waits for it instead of failing at once.
    with sqlite3.connect(root / "settings.db", isolation_level=None) as holder:
        holder.execute("BEGIN EXCLUSIVE")
        locked_at = time.monotonic()
        processes = [votype_cmd.popen("--root", root, "settings", "set", "primary-asr", services[0].base_url,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True),
                     votype_cmd.popen("--root", root, "settings", "show",
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)]
        results, waiters = finish_times(processes)
        time.sleep(max(0.0, locked_at + 2.0 - time.monotonic()))
        holder.execute("ROLLBACK")
    holder.close()
    for waiter in waiters:
        waiter.join()

    for code, err, finished_at in results:
        votype_cmd.assert_no_crash(code, err)
        assert code == 0, err
        assert finished_at - locked_at >= 1.5, "votype finished while the database was locked"


def test_newer_schema_with_extra_keys_and_columns_still_loads(root, full_with_fakes, fake_service):
    """Downgrade safety: a database written by a newer version (extra rows, extra columns) still works."""
    rows, _services = full_with_fakes
    settings_db.write_rows(root, rows)
    with sqlite3.connect(root / "settings.db") as db:
        db.execute("ALTER TABLE settings ADD COLUMN future_column TEXT")
        db.execute("INSERT INTO settings (key, value, updated_at, future_column) "
                   "VALUES ('future-setting', 'x', 'now', 'y')")
        db.execute("CREATE TABLE future_table (id INTEGER)")
    db.close()
    other_secondary = fake_service(asr_reply(""))

    assert votype(root, "settings", "set", "secondary-asr", other_secondary.base_url).returncode == 0

    stored = settings_db.read_rows(root)
    assert (stored["primary-asr"], stored["secondary-asr"]) == (rows["primary-asr"], other_secondary.base_url)
    assert stored["future-setting"] == "x"
