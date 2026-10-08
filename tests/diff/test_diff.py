"""Every scenario of tests/diff/scenarios.py on build A and build B: the two observations must be equal.

A is the reference: its observation must also show that the scenario did what it is for (the witness).
"""

import json

import pytest

from tests.diff.conftest import FULL
from tests.diff.harness import check_witness, count_leaves, differences, observe, report
from tests.diff.scenarios import SCENARIOS

SELECTED = [s for s in SCENARIOS.values() if FULL or not s.full_only]


def compare(scenario, builds, session, base, record_property, private=False) -> None:
    build_a, build_b = builds
    a = observe(build_a, scenario, session, base)
    check_witness(a, scenario.expect, scenario.name)
    b = observe(build_b, scenario, session, base)
    found = differences(a, b)
    record_property("diff", json.dumps({"scenario": scenario.name, "fields": count_leaves(a),
                                        "differences": len(found), "a": str(build_a), "b": str(build_b)}))
    if found:
        pytest.fail(report(scenario.name, build_a, build_b, found, private), pytrace=False)


@pytest.mark.parametrize("scenario", [pytest.param(s, id=s.name, marks=pytest.mark.timeout(s.timeout_s))
                                      for s in SELECTED])
def test_both_builds_behave_the_same(scenario, builds, diff_session, diff_base, record_property):
    compare(scenario, builds, diff_session, diff_base, record_property)
