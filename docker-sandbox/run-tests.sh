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

# The project is the files in git's index. The sandbox has no git (and a worktree's .git points outside
# the mount), so the host exports them: `git cat-file --batch` of every index entry, each header naming
# its mode and path. Read by tests/thin/test_install_script.py, which so never reads the working tree.
git_files="$(mktemp)"
trap 'rm -f "$git_files"' EXIT
git -C "$REPO_ROOT" ls-files -s -z \
    | sed -z 's/^\([0-7]*\) \([0-9a-f]*\) [0-9]\t/\2 \1 /' | tr '\0' '\n' \
    | git -C "$REPO_ROOT" cat-file --batch='%(objectname) %(objecttype) %(objectsize) %(rest)' > "$git_files"
chmod 0644 "$git_files"  # read by the sandbox user

sandbox_run "$image" \
    --volume "$git_files":/git-files:ro --env VOTYPE_GIT_FILES=/git-files -- \
    python -m pytest -p no:cacheprovider "$test_path" "$@"
