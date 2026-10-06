#!/usr/bin/env bash
# Run the test suite inside the Docker sandbox (see lib.sh for the guarantees).
#
# Usage: docker-sandbox/run-tests.sh [pytest-args...]
#   VOTYPE_TEST_PATH  test path relative to the repo root (default: the testpaths in pytest.ini)
#   VOTYPE_CMD        the votype command line the black-box tests run, as seen inside the sandbox
#                     (default: /usr/bin/python3 -m votype, from /workspace)
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

test_paths=()
if [ -n "${VOTYPE_TEST_PATH:-}" ]; then
    [ -e "$REPO_ROOT/$VOTYPE_TEST_PATH" ] || sandbox_die "test path not found: $VOTYPE_TEST_PATH"
    test_paths=("$VOTYPE_TEST_PATH")
fi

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

# The votype the black-box tests run (tests/votype_cmd.py): by default the package under the system Python,
# as the .deb runs it (python3-gi, so also with its tray).
sandbox_run "$image" \
    --volume "$git_files":/git-files:ro --env VOTYPE_GIT_FILES=/git-files \
    --env VOTYPE_CMD="${VOTYPE_CMD:-/usr/bin/python3 -m votype}" -- \
    python -m pytest -p no:cacheprovider "${test_paths[@]}" "$@"
