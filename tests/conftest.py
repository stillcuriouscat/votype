"""Rules for every test run, on one or several pytest-xdist workers (docker-sandbox/run-tests.sh).

Every run first checks that the votype under test runs at all (`votype --version`), and every test gets a
session bus address nobody listens on (a RealSession sets its own).

A test marked `alone` runs while no other test runs on any worker: it observes the whole sandbox
(for example every process in it), which the tests on the other workers would change. The other
tests run together. A readers-writer lock on files shared by the workers does it: each test holds
the lock shared, an `alone` test holds it exclusive. The turnstile in front of it makes new tests
wait while an `alone` test waits, so the `alone` test gets its turn after the tests that are running.

The lock covers a test's whole run (pytest_runtest_protocol): the setup and teardown of all its
fixtures, also module- and session-scoped ones (a module fixture builds the .deb, for example), not
only the test function and its function-scoped fixtures.

The workers take the tests longest first (durations.json, measured; a test not in it counts as short), so
no long test starts near the end while the other workers have nothing left to do; an xdist group counts as
its tests together. The `alone` tests come last: by then the tests still running are short ones, so the
wait for them is short too (taken in the middle of a run, each `alone` test kept every worker idle until
the longest test then running had ended).
"""

import fcntl
import json
import os
import tempfile
from contextlib import ExitStack
from pathlib import Path

import pytest

from tests import votype_cmd

ALONE = "alone"
NO_SESSION_BUS = "unix:path=/nonexistent/votype-test-no-session-bus"
DURATIONS = Path(__file__).with_name("durations.json")  # written by docker-sandbox/durations.py
_held: str | None = None  # "shared" or "exclusive" while this process runs a test under the lock


def pytest_configure(config):
    config.addinivalue_line(
        "markers", f"{ALONE}: runs while no other test runs on any worker (it observes the whole sandbox)")


def without_group(nodeid: str) -> str:
    """The test id without the "@group" pytest-xdist appends (an "@" inside the [parameters] stays)."""
    return nodeid[:nodeid.rfind("@")] if nodeid.rfind("@") > nodeid.rfind("]") else nodeid


def _group(item) -> str | None:
    mark = item.get_closest_marker("xdist_group")
    return (mark.args[0] if mark.args else mark.kwargs.get("name")) if mark else None


def pytest_collection_modifyitems(config, items):
    """Longest first, `alone` tests last (see the module doc). The same order on every worker."""
    durations = json.loads(DURATIONS.read_text(encoding="utf-8")) if DURATIONS.exists() else {}
    seconds = {item: durations.get(without_group(item.nodeid), 0.0) for item in items}
    groups: dict[str, float] = {}
    for item in items:
        if _group(item) is not None:
            groups[_group(item)] = groups.get(_group(item), 0.0) + seconds[item]
    items.sort(key=lambda item: (item.get_closest_marker(ALONE) is not None,
                                 -groups.get(_group(item), seconds[item])))


def held_lock() -> str | None:
    """How this process holds the test lock right now: "shared", "exclusive", or None."""
    return _held


def _lock_dir(config) -> Path:
    """One directory for all workers of this run: pytest-xdist's run id, or this process without workers."""
    run = getattr(config, "workerinput", {}).get("testrunuid") or f"pid-{os.getpid()}"
    path = Path(tempfile.gettempdir()) / f"votype-test-locks-{run}"
    path.mkdir(exist_ok=True)
    return path


def _locked(stack: ExitStack, path: Path, operation: int) -> None:
    lock_file = stack.enter_context(open(path, "a"))
    fcntl.flock(lock_file, operation)  # closing the file releases it


@pytest.hookimpl(wrapper=True)
def pytest_runtest_protocol(item, nextitem):
    global _held
    directory = _lock_dir(item.config)
    alone = item.get_closest_marker(ALONE) is not None
    with ExitStack() as held:
        with ExitStack() as turnstile:
            _locked(turnstile, directory / "turnstile.lock", fcntl.LOCK_EX)
            _locked(held, directory / "tests.lock", fcntl.LOCK_EX if alone else fcntl.LOCK_SH)
            if alone:
                held.push(turnstile.pop_all())  # hold the turnstile too, until the test ends
        _held = "exclusive" if alone else "shared"
        try:
            return (yield)
        finally:
            _held = None


@pytest.fixture(scope="session", autouse=True)
def votype_starts():
    """The votype under test runs at all: `votype --version` exits 0. Without this, a check that votype
    failed ("exit code != 0") would pass when it cannot even start."""
    result = votype_cmd.run("--version")
    assert result.returncode == 0 and result.stdout.startswith("votype "), (result.stdout, result.stderr)


@pytest.fixture(autouse=True)
def no_session_bus(monkeypatch):
    """A session bus address nobody listens on: a real notify-send outside a RealSession fails at once.

    With no address at all, libdbus autolaunches a bus (a dbus-daemon left running when DISPLAY is set)
    and GLib creates $HOME/.cache. Tests that want notifications start a real bus (real_session.py).
    """
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", NO_SESSION_BUS)
