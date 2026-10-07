"""Fixtures of the differential harness (tests/diff): the two builds, one RealSession per worker, and the
report at the end of the run.

    VOTYPE_CMD_A, VOTYPE_CMD_B   the two builds (shlex-split, like VOTYPE_CMD); default: VOTYPE_CMD (the
                                 Python package), so the normal suite compares Python with itself: any
                                 difference is non-determinism the harness failed to normalise
    VOTYPE_DIFF_FULL=1           also the slow scenarios, many more generated examples, random seeds
    VOTYPE_DIFF_EXAMPLES=N       generated examples per property (default 12, full 200)
    VOTYPE_DIFF_MUTANTS=1|names  the mutation run: every mutant of votype must be caught (tests/diff/mutants.py)
    VOTYPE_DIFF_CORPUS=DIR       real Recordings (read-only) listed in DIR/transcriptions.csv
"""

import json
import os

import pytest

from tests.real_session import real_session

from tests.diff.harness import Build

FULL = os.environ.get("VOTYPE_DIFF_FULL") == "1"
# The opt-in runs are not collected unless asked for (instead of showing up as skipped tests).
collect_ignore = [name for name, wanted in (("test_mutants.py", "VOTYPE_DIFF_MUTANTS"), ("test_corpus.py", "VOTYPE_DIFF_CORPUS"))
                  if not os.environ.get(wanted)]


@pytest.fixture(scope="session")
def builds() -> tuple[Build, Build]:
    return Build.from_env("A"), Build.from_env("B")


@pytest.fixture(scope="session")
def diff_session(tmp_path_factory):
    """One RealSession for all diff tests of this worker: scenarios run one at a time, so the notifications
    after a scenario's start are its own."""
    with real_session(tmp_path_factory.mktemp("diff-session")) as session:
        yield session


@pytest.fixture(scope="session")
def diff_base(tmp_path_factory):
    return tmp_path_factory.mktemp("diff-runs")


def pytest_terminal_summary(terminalreporter):
    """The differential report: per scenario the leaves compared and the differences; the mutation kill table."""
    rows = {"diff": [], "kills": []}
    for reports in terminalreporter.stats.values():
        for report in reports:
            for name, value in getattr(report, "user_properties", ()):
                if name in rows and getattr(report, "when", "call") == "call":
                    rows[name].append(json.loads(value))
    if rows["diff"]:
        terminalreporter.section("votype differential report")
        terminalreporter.line(f"A = {rows['diff'][0]['a']}")
        terminalreporter.line(f"B = {rows['diff'][0]['b']}")
        for row in sorted(rows["diff"], key=lambda r: r["scenario"]):
            terminalreporter.line(f"{row['scenario']:<58} {row['fields']:>6} values  {row['differences']:>4} differences")
        terminalreporter.line(f"total: {len(rows['diff'])} scenarios, {sum(r['fields'] for r in rows['diff'])} values "
                              f"compared, {sum(r['differences'] for r in rows['diff'])} differences")
    if rows["kills"]:
        terminalreporter.section("mutation kill table")
        for row in sorted(rows["kills"], key=lambda r: (r["kind"], r["mutant"])):
            verdict = "CAUGHT" if row["killed_by"] else "not caught"
            if row["kind"] == "equivalent":
                verdict = "no difference (right)" if not row["killed_by"] else "FLAGGED (wrong)"
            terminalreporter.line(f"{row['kind']:<10} {row['mutant']:<34} {verdict:<22} "
                                  f"{len(row['killed_by'])}/{row['scenarios']} scenarios: "
                                  f"{', '.join(row['killed_by'][:6])}{' ...' if len(row['killed_by']) > 6 else ''}")
