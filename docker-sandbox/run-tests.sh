#!/usr/bin/env bash
# Run the test suite inside the Docker sandbox (see lib.sh for the guarantees).
#
# Usage: docker-sandbox/run-tests.sh [pytest-args...]
#   VOTYPE_TEST_PATH  test path relative to the repo root (default: tests/thin)
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

test_path="${VOTYPE_TEST_PATH:-tests/thin}"
[ -e "$REPO_ROOT/$test_path" ] || sandbox_die "test path not found: $test_path"

# Stop conftest discovery at the test path so parent conftests (e.g. the
# legacy tests/conftest.py, which imports torch-era modules) are not loaded.
conftest_root="$test_path"
[ -d "$REPO_ROOT/$test_path" ] || conftest_root="$(dirname "$test_path")"

sandbox_check_docker
image="$(sandbox_image)"
sandbox_run "$image" -- \
    python -m pytest -p no:cacheprovider --confcutdir="$conftest_root" "$test_path" "$@"
