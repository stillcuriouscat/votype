#!/usr/bin/env bash
# Run the test suite inside the Docker sandbox (see lib.sh for the guarantees).
#
# Usage: docker-sandbox/run-tests.sh [pytest-args...]
#   VOTYPE_TEST_PATH  test path relative to the repo root (default: tests/thin)
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

test_path="${VOTYPE_TEST_PATH:-tests/thin}"
[ -e "$REPO_ROOT/$test_path" ] || sandbox_die "test path not found: $test_path"

sandbox_check_docker
image="$(sandbox_image)"
sandbox_run "$image" -- \
    python -m pytest -p no:cacheprovider "$test_path" "$@"
