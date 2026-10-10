#!/usr/bin/env bash
# Run the test suite inside the Docker sandbox: a whole machine with systemd as PID 1, a real systemd user
# manager for the test user and a second real user (see lib.sh for the guarantees).
#
# Usage: docker-sandbox/run-tests.sh [pytest-args...]
#   VOTYPE_TEST_PATH     test path relative to the repo root (default: the testpaths in pytest.ini)
#   VOTYPE_TEST_WORKERS  pytest-xdist worker processes (default: 12, at most one per CPU);
#                        0 runs every test in the one pytest process, in order (for debugging)
#   VOTYPE_CMD           the votype command line the black-box tests run, as seen inside the sandbox
#                        (default: /usr/bin/python3 -m votype, from /workspace)
#   VOTYPE_CMD_FILE      a votype executable on the host (a Rust Candidate's /usr/bin/votype, extracted
#                        by scripts/pre-release-check): run as VOTYPE_CMD (VOTYPE_CMD must then be unset) from
#                        an installed layout, read-only, as /usr/bin/votype is installed: the file at
#                        /opt/votype-under-test/bin/votype and its resource files at
#                        /opt/votype-under-test/share/votype/resources, taken from <its dir>/../share/votype/resources
#                        when that exists (an extracted .deb), else from this checkout's votype/resources (a fresh
#                        build). It is a compiled (Rust) votype: the .deb that tests/thin/test_package.py builds
#                        is the Rust build around it (scripts/build-deb.sh, VOTYPE_DEB_RUST_BINARY)
#   VOTYPE_CMD_A, VOTYPE_CMD_B  the two builds the differential harness compares (tests/diff; default VOTYPE_CMD);
#                        VOTYPE_DIFF_FULL=1, VOTYPE_DIFF_EXAMPLES, VOTYPE_DIFF_MUTANTS, VOTYPE_DIFF_CORPUS_DIR,
#                        VOTYPE_DIFF_CORPUS_LIMIT: see tests/diff/conftest.py
#   VOTYPE_RUST=1        build the Rust votype of this checkout first (lib.sh sandbox_build_rust, no network) and
#                        run the tests on it (as VOTYPE_CMD_FILE; its version is votype/__init__.py's)
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

if [ "${VOTYPE_RUST:-}" = 1 ]; then
    [ -z "${VOTYPE_CMD:-}${VOTYPE_CMD_FILE:-}" ] || sandbox_die "VOTYPE_RUST=1 builds the binary: unset VOTYPE_CMD and VOTYPE_CMD_FILE"
    sandbox_check_docker
    VOTYPE_CMD_FILE="$(sandbox_build_rust)"
    VOTYPE_EXPECTED_VERSION="${VOTYPE_EXPECTED_VERSION:-$(sed -n 's/^__version__ = "\([^"]*\)"$/\1/p' "$REPO_ROOT/votype/__init__.py")}"
fi
votype_cmd="${VOTYPE_CMD:-/usr/bin/python3 -m votype}"
votype_mount=()
deb_env=()
if [ -n "${VOTYPE_CMD_FILE:-}" ]; then
    [ -z "${VOTYPE_CMD:-}" ] || sandbox_die "set VOTYPE_CMD or VOTYPE_CMD_FILE, not both"
    [ -f "$VOTYPE_CMD_FILE" ] && [ -x "$VOTYPE_CMD_FILE" ] || sandbox_die "not an executable file: $VOTYPE_CMD_FILE"
    votype_cmd=/opt/votype-under-test/bin/votype
    votype_file="$(realpath "$VOTYPE_CMD_FILE")"
    votype_resources="$(dirname "$votype_file")/../share/votype/resources"
    [ -d "$votype_resources" ] || votype_resources="$REPO_ROOT/votype/resources"
    votype_mount=(--volume "$votype_file":"$votype_cmd":ro
                  --volume "$(realpath "$votype_resources")":/opt/votype-under-test/share/votype/resources:ro)
    deb_env=(VOTYPE_DEB_RUST_BINARY="$votype_cmd")
fi

test_paths=()
if [ -n "${VOTYPE_TEST_PATH:-}" ]; then
    [ -e "$REPO_ROOT/$VOTYPE_TEST_PATH" ] || sandbox_die "test path not found: $VOTYPE_TEST_PATH"
    test_paths=("$VOTYPE_TEST_PATH")
fi

# Measured 2026-10-07 (670 tests, 16-CPU host, tests ordered longest first by tests/conftest.py): 8 workers
# 131-144 s, 12 workers 88-90 s. The tests mostly wait (for real audio, timeouts, retry delays, process starts):
# with 12 workers the container used 5.3-5.5 CPUs on average, at most 5.2 GB and 1350 processes plus threads.
# Each worker gets one CPU, 512 MiB and 160 processes plus threads (most of it the worker's headless Chromium).
cpus="$(nproc)"
workers="${VOTYPE_TEST_WORKERS:-$(( cpus < 12 ? cpus : 12 ))}"
[[ "$workers" =~ ^[0-9]+$ ]] || sandbox_die "VOTYPE_TEST_WORKERS must be a number, got: $workers"
parallel=(-n 0)
if [ "$workers" -gt 0 ]; then
    parallel=(-n "$workers" --dist loadgroup)
    export SANDBOX_CPUS="$(( workers < cpus ? workers : cpus ))"
    export SANDBOX_MEMORY="$(( 1024 + 512 * workers ))m"
    export SANDBOX_PIDS="$(( 256 + 160 * workers ))"
fi

sandbox_check_docker
image="$(systemd_sandbox_image "$(sandbox_image)")"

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

# The version `votype --version` must print (tests/thin/test_config_root.py), declared by the build under test.
# For the default VOTYPE_CMD (this checkout) it is __version__ in votype/__init__.py, read as scripts/build-deb.sh
# reads it; with another VOTYPE_CMD (an extracted .deb, a Rust binary) set VOTYPE_EXPECTED_VERSION as well.
expected_version="${VOTYPE_EXPECTED_VERSION:-}"
if [ -z "$expected_version" ] && [ -z "${VOTYPE_CMD:-}" ] && [ -z "${VOTYPE_CMD_FILE:-}" ]; then
    expected_version="$(sed -n 's/^__version__ = "\([^"]*\)"$/\1/p' "$REPO_ROOT/votype/__init__.py")"
fi

# The differential harness (tests/diff/conftest.py): its two builds and options, passed on when set. The
# tests run as a service of the test user's manager, so the variables go to systemd-run (diff_env) and only
# the mount goes to docker run (diff_mounts).
diff_env=()
diff_mounts=()
for name in VOTYPE_CMD_A VOTYPE_CMD_B VOTYPE_DIFF_FULL VOTYPE_DIFF_EXAMPLES VOTYPE_DIFF_MUTANTS VOTYPE_DIFF_CORPUS_LIMIT; do
    [ -n "${!name:-}" ] && diff_env+=("$name=${!name}")
done
# Opt-in only: real Recordings as inputs. VOTYPE_DIFF_CORPUS_DIR names a host directory holding
# transcriptions.csv and the Recordings it lists (the Training data, ~/.config/voice-input). It is mounted
# read-only at /corpus: the one exception to "no host home/config mounts" (lib.sh), and only when asked for.
# The harness reads the CSV and the WAVs it lists, never prints a transcript, and has no network.
if [ -n "${VOTYPE_DIFF_CORPUS_DIR:-}" ]; then
    [ -f "$VOTYPE_DIFF_CORPUS_DIR/transcriptions.csv" ] \
        || sandbox_die "VOTYPE_DIFF_CORPUS_DIR has no transcriptions.csv: $VOTYPE_DIFF_CORPUS_DIR"
    diff_mounts+=(--volume "$(cd "$VOTYPE_DIFF_CORPUS_DIR" && pwd)":/corpus:ro)
    diff_env+=(VOTYPE_DIFF_CORPUS=/corpus)
fi

# The votype the black-box tests run (tests/votype_cmd.py): by default the package under the system Python,
# as the .deb runs it (python3-gi, so also with its tray).
# /tmp is noexec: an extracted .deb runs from a second tmpfs that allows exec (tests/thin/test_package.py).
boot_start="$(date +%s%N)"
container="$(systemd_sandbox_start "$image" \
    --tmpfs /exec:rw,exec,nosuid,nodev,size=64m,mode=1777 \
    --volume "$git_files":/git-files:ro "${votype_mount[@]}" "${diff_mounts[@]}")"
echo "sandbox: systemd sandbox ${container:0:12} booted in $(( ($(date +%s%N) - boot_start) / 1000000 )) ms" >&2
systemd_sandbox_exec "$container" VOTYPE_TEST_EXEC_DIR=/exec VOTYPE_GIT_FILES=/git-files \
    VOTYPE_EXPECTED_VERSION="$expected_version" VOTYPE_CMD="$votype_cmd" "${deb_env[@]}" "${diff_env[@]}" -- \
    python -m pytest -p no:cacheprovider "${parallel[@]}" "${test_paths[@]}" "$@"
