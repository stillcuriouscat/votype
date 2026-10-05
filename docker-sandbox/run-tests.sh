#!/usr/bin/env bash
# Run the test suite inside the Docker sandbox (see lib.sh for the guarantees).
#
# Usage: docker-sandbox/run-tests.sh [pytest-args...]
#   VOTYPE_TEST_PATH  test path relative to the repo root (default: the testpaths in pytest.ini)
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

test_paths=()
if [ -n "${VOTYPE_TEST_PATH:-}" ]; then
    [ -e "$REPO_ROOT/$VOTYPE_TEST_PATH" ] || sandbox_die "test path not found: $VOTYPE_TEST_PATH"
    test_paths=("$VOTYPE_TEST_PATH")
fi

sandbox_check_docker
image="$(sandbox_image)"
sandbox_run "$image" -- \
    python -m pytest -p no:cacheprovider "${test_paths[@]}" "$@"
