"""tests/conftest.py and the sandbox: the test lock that lets an `alone` test run while no other test runs, and
room in /tmp for the tests that run at once."""

import shutil
import tempfile

import pytest

from tests.conftest import held_lock

# The long-Recording WAVs that can be on /tmp at once (the one-hour one, 115 MB, and three shorter ones).
LONG_RECORDINGS_AT_ONCE_BYTES = 190 * 1024 * 1024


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


def test_the_sandbox_tmp_holds_the_long_recordings_that_run_at_once(request):
    """Regression (2026-10-07): test_long_recordings.py failed with "No space left on device". /tmp is a
    tmpfs; pytest kept every test's files to the end of the run (60-110 MB), and the long Recordings of the
    tests that run at once on different workers (the one-hour one is 115 MB) came on top, over the 256 MB.
    Now a passed test's tmp_path is removed at once, and /tmp holds twice what those tests need together."""
    assert request.config.getini("tmp_path_retention_policy") == "failed"
    assert shutil.disk_usage(tempfile.gettempdir()).total >= 2 * LONG_RECORDINGS_AT_ONCE_BYTES
