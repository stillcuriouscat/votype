"""tests/conftest.py: the test lock that lets an `alone` test run while no other test runs."""

import pytest

from tests.conftest import held_lock


@pytest.fixture(scope="module")
def lock_at_module_setup():
    return held_lock()


def test_module_fixtures_are_set_up_under_the_test_lock(lock_at_module_setup):
    """Regression (2026-10-07): the lock was a function-scoped fixture, so module- and session-scoped
    fixtures (test_package.py builds the .deb in one) ran outside it, also while an `alone` test on
    another worker was watching every process in the sandbox."""
    assert lock_at_module_setup == "shared"
    assert held_lock() == "shared"


def test_all_workers_of_a_run_share_one_lock_directory(request):
    """The lock directory is named after pytest-xdist's run id; without it every worker would lock its own."""
    workerinput = getattr(request.config, "workerinput", None)  # None: a run without workers
    assert workerinput is None or workerinput.get("testrunuid")
