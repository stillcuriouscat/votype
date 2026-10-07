#!/usr/bin/env python3
"""Write tests/durations.json from a full run's `--durations=0` report, so the workers take the longest tests
first (tests/conftest.py). Run it after a full run when tests were added or got much faster or slower:

    docker-sandbox/run-tests.sh --durations=0 | docker-sandbox/durations.py

Each test's setup + call + teardown seconds; tests under MIN_S are left out (they count as short).
"""

import json
import re
import sys
from pathlib import Path

OUT = Path(__file__).resolve().parents[1] / "tests" / "durations.json"
LINE = re.compile(r"^(\d+(?:\.\d+)?)s (?:setup|call|teardown) +(\S.*)$")
MIN_S = 1.0


def without_group(nodeid: str) -> str:
    """The test id without pytest-xdist's "@group" (as tests/conftest.py)."""
    return nodeid[:nodeid.rfind("@")] if nodeid.rfind("@") > nodeid.rfind("]") else nodeid


def main() -> int:
    seconds: dict[str, float] = {}
    for line in sys.stdin:
        found = LINE.match(line.rstrip("\n"))
        if found:
            nodeid = without_group(found[2])
            seconds[nodeid] = seconds.get(nodeid, 0.0) + float(found[1])
    if not seconds:
        print("durations.py: no `--durations=0` lines on stdin", file=sys.stderr)
        return 1
    kept = {nodeid: round(s, 1) for nodeid, s in sorted(seconds.items(), key=lambda kv: -kv[1]) if s >= MIN_S}
    OUT.write_text(json.dumps(kept, ensure_ascii=False, indent=0) + "\n", encoding="utf-8")
    print(f"durations.py: {len(kept)} of {len(seconds)} tests take {MIN_S} s or more; wrote {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
