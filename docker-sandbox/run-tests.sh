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

# The project is its git-tracked files; the sandbox has no git (and a worktree's .git points outside
# the mount), so the list comes from the host. Read by tests/thin/test_install_script.py.
tracked="$(mktemp)"
trap 'rm -f "$tracked"' EXIT
git -C "$REPO_ROOT" ls-files -z > "$tracked"
chmod 0644 "$tracked"  # read by the sandbox user

sandbox_run "$image" \
    --volume "$tracked":/tracked-files:ro --env VOTYPE_TRACKED_FILES=/tracked-files -- \
    python -m pytest -p no:cacheprovider "$test_path" "$@"
