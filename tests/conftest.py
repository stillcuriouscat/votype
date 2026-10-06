"""Rules for every test run, on one or several pytest-xdist workers (docker-sandbox/run-tests.sh).

A test marked `alone` runs while no other test runs on any worker: it observes the whole sandbox
(for example every process in it), which the tests on the other workers would change. The other
tests run together. A readers-writer lock on files shared by the workers does it: each test holds
the lock shared, an `alone` test holds it exclusive. The turnstile in front of it makes new tests
wait while an `alone` test waits, so the `alone` test gets its turn after the tests that are running.
"""

import fcntl
from contextlib import ExitStack

import pytest

ALONE = "alone"


def pytest_configure(config):
    config.addinivalue_line(
        "markers", f"{ALONE}: runs while no other test runs on any worker (it observes the whole sandbox)")


def _locked(stack: ExitStack, path, operation: int) -> None:
    lock_file = stack.enter_context(open(path, "a"))
    fcntl.flock(lock_file, operation)  # closing the file releases it


@pytest.fixture(autouse=True)
def _alone_or_together(request, tmp_path_factory):
    shared = tmp_path_factory.getbasetemp().parent  # the same directory for every worker of this run
    alone = request.node.get_closest_marker(ALONE) is not None
    with ExitStack() as held:
        with ExitStack() as turnstile:
            _locked(turnstile, shared / "votype-turnstile.lock", fcntl.LOCK_EX)
            _locked(held, shared / "votype-tests.lock", fcntl.LOCK_EX if alone else fcntl.LOCK_SH)
            if alone:
                held.push(turnstile.pop_all())  # hold the turnstile too, until the test ends
        yield
