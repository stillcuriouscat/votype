#!/usr/bin/env bash
# Run the test suite inside the Docker sandbox (see lib.sh for the guarantees).
#
# Usage: docker-sandbox/run-tests.sh [pytest-args...]
#   VOTYPE_TEST_PATH     test path relative to the repo root (default: the testpaths in pytest.ini)
#   VOTYPE_TEST_WORKERS  pytest-xdist worker processes (default: 8, at most one per CPU);
#                        0 runs every test in the one pytest process, in order (for debugging)
#   VOTYPE_CMD           the votype command line the black-box tests run, as seen inside the sandbox
#                        (default: /usr/bin/python3 -m votype, from /workspace)
#   VOTYPE_SANDBOX       "systemd": run in the systemd sandbox (lib.sh: a whole machine with systemd as PID 1,
#                        a real user manager and a second user), which also runs tests/systemd/;
#                        unset: the plain sandbox, which skips tests/systemd/ (it has no systemd)
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

sandbox_kind="${VOTYPE_SANDBOX:-plain}"
case "$sandbox_kind" in
    plain | systemd) ;;
    *) sandbox_die "VOTYPE_SANDBOX must be systemd or unset, got: $sandbox_kind" ;;
esac

test_paths=()
if [ -n "${VOTYPE_TEST_PATH:-}" ]; then
    [ -e "$REPO_ROOT/$VOTYPE_TEST_PATH" ] || sandbox_die "test path not found: $VOTYPE_TEST_PATH"
    test_paths=("$VOTYPE_TEST_PATH")
fi

# Measured 2026-10-06 (542 tests, 16-CPU host): 1 worker 225 s, 4 workers 67 s, 6 51 s, 8 43 s, 12 42 s.
# From 8 workers on, the one worker that runs the Setup scenarios (fixed ports, tests/features/test_setup.py)
# sets the time. Each worker gets one CPU, 512 MiB and 160 processes plus threads (peak per worker
# about 450 MiB and 110, most of it the worker's headless Chromium).
cpus="$(nproc)"
workers="${VOTYPE_TEST_WORKERS:-$(( cpus < 8 ? cpus : 8 ))}"
[[ "$workers" =~ ^[0-9]+$ ]] || sandbox_die "VOTYPE_TEST_WORKERS must be a number, got: $workers"
parallel=(-n 0)
if [ "$workers" -gt 0 ]; then
    parallel=(-n "$workers" --dist loadgroup)
    export SANDBOX_CPUS="$(( workers < cpus ? workers : cpus ))"
    export SANDBOX_MEMORY="$(( 1024 + 512 * workers ))m"
    export SANDBOX_PIDS="$(( 256 + 160 * workers ))"
fi

sandbox_check_docker
image="$(sandbox_image)"
if [ "$sandbox_kind" = systemd ]; then
    systemd_image="$(systemd_sandbox_image "$image")"
fi

# The project is the files in git's index. The sandbox has no git (and a worktree's .git points outside
# the mount), so the host exports them: `git cat-file --batch` of every index entry, each header naming
# its mode and path. Read by tests/thin/test_install_script.py, which so never reads the working tree.
git_files="$(mktemp)"
container=""
trap 'rm -f "$git_files"; [ -z "$container" ] || docker rm -f "$container" >/dev/null 2>&1' EXIT
git -C "$REPO_ROOT" ls-files -s -z \
    | sed -z 's/^\([0-7]*\) \([0-9a-f]*\) [0-9]\t/\2 \1 /' | tr '\0' '\n' \
    | git -C "$REPO_ROOT" cat-file --batch='%(objectname) %(objecttype) %(objectsize) %(rest)' > "$git_files"
chmod 0644 "$git_files"  # read by the sandbox user

# The votype the black-box tests run (tests/votype_cmd.py): by default the package under the system Python,
# as the .deb runs it (python3-gi, so also with its tray).
votype_cmd="${VOTYPE_CMD:-/usr/bin/python3 -m votype}"
if [ "$sandbox_kind" = plain ]; then
    # tests/systemd/ needs the systemd sandbox. Every other test path of pytest.ini, named on the command
    # line (pytest-xdist workers collect tests/systemd/ despite --ignore).
    if [ "${#test_paths[@]}" -eq 0 ]; then
        for path in $(sed -n 's/^testpaths *= *//p' "$REPO_ROOT/pytest.ini"); do
            [ "$path" = tests/systemd ] || test_paths+=("$path")
        done
    fi
    for path in "${test_paths[@]}"; do
        [[ "$path" != tests/systemd* ]] || sandbox_die "$path needs the systemd sandbox: set VOTYPE_SANDBOX=systemd"
    done
    sandbox_run "$image" \
        --volume "$git_files":/git-files:ro --env VOTYPE_GIT_FILES=/git-files \
        --env VOTYPE_CMD="$votype_cmd" -- \
        python -m pytest -p no:cacheprovider "${parallel[@]}" "${test_paths[@]}" "$@"
    exit
fi

boot_start="$(date +%s%N)"
container="$(systemd_sandbox_start "$systemd_image" --volume "$git_files":/git-files:ro)"
echo "sandbox: systemd sandbox ${container:0:12} booted in $(( ($(date +%s%N) - boot_start) / 1000000 )) ms" >&2
systemd_sandbox_exec "$container" VOTYPE_GIT_FILES=/git-files VOTYPE_CMD="$votype_cmd" -- \
    python -m pytest -p no:cacheprovider "${parallel[@]}" "${test_paths[@]}" "$@"
