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

# The project is its git-tracked files; the sandbox has no git (and a worktree's .git points outside
# the mount), so the list comes from the host. Read by tests/thin/test_install_script.py.
tracked="$(mktemp)"
trap 'rm -f "$tracked"' EXIT
git -C "$REPO_ROOT" ls-files -z > "$tracked"
chmod 0644 "$tracked"  # read by the sandbox user

sandbox_run "$image" \
    --volume "$tracked":/tracked-files:ro --env VOTYPE_TRACKED_FILES=/tracked-files -- \
    python -m pytest -p no:cacheprovider "${test_paths[@]}" "$@"
