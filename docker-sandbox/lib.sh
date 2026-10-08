# Shared helpers for the Docker sandboxes. Source this file; do not execute it.
#
# Two sandboxes: sandbox_run (docker-sandbox/run-python.sh) and the systemd sandbox below, where the test
# suite runs (docker-sandbox/run-tests.sh; its differences are listed there). Both keep tests away from
# Production state (~/.config/voice-input, ~/.local/share/voice-input, the running daemon/socket):
#   - non-root user, read-only root filesystem, source mounted read-only
#   - no network (loopback only), all capabilities dropped, no-new-privileges
#   - no host home/config mounts; the only writable path is a tmpfs at /tmp (noexec; run-tests.sh adds
#     a second tmpfs, /exec, where the tests run an extracted .deb)
#   - an init process (--init) reaps orphaned children, so zombies never fill the process limit

SANDBOX_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SANDBOX_DIR/.." && pwd)"
SANDBOX_IMAGE_NAME="votype-test-sandbox"
RUST_BUILDER_DIR="$SANDBOX_DIR/rust-builder"
RUST_BUILDER_IMAGE_NAME="votype-rust-builder"

sandbox_die() {
    echo "sandbox: $*" >&2
    exit 1
}

sandbox_check_docker() {
    command -v docker >/dev/null 2>&1 || sandbox_die "docker is not installed"
    docker info >/dev/null 2>&1 \
        || sandbox_die "cannot reach the docker daemon (is it running, and is $(id -un) in the 'docker' group?)"
}

# Print the image tag, building it first if the Dockerfile, requirements or fake-opencc.c changed.
sandbox_image() {
    local hash image
    hash="$(cat "$SANDBOX_DIR/Dockerfile" "$SANDBOX_DIR/requirements.txt" "$SANDBOX_DIR/fake-opencc.c" \
        | sha256sum | cut -c1-12)"
    image="$SANDBOX_IMAGE_NAME:$hash"
    if ! docker image inspect "$image" >/dev/null 2>&1; then
        echo "sandbox: building $image" >&2
        docker build --quiet --tag "$image" "$SANDBOX_DIR" >&2 \
            || sandbox_die "image build failed"
    fi
    echo "$image"
}

# Run a command in the sandbox:
#   sandbox_run <image> [extra-docker-run-args...] -- <cmd...>
# Limits: SANDBOX_CPUS (default 2), SANDBOX_MEMORY (2g), SANDBOX_PIDS (256: processes plus threads),
# SANDBOX_TMP (512m: the size of the /tmp tmpfs; only the pages in use count toward SANDBOX_MEMORY).
# /tmp measured 2026-10-07, full suite, 8 workers: 139 MB at most (pytest removes a passed test's tmp_path,
# pytest.ini); the biggest single file is the one-hour Recording of test_long_recordings.py (115 MB), and the
# long-Recording tests that can run at once on different workers hold about 190 MB together. Before, with
# every test's files kept to the end, peaks were 181-220 MB and one run hit the old 256 MB size (ENOSPC).
sandbox_run() {
    local image="$1"
    shift
    local extra=()
    while [ "$#" -gt 0 ] && [ "$1" != "--" ]; do
        extra+=("$1")
        shift
    done
    [ "${1:-}" = "--" ] && shift
    docker run --rm \
        --init \
        --user sandbox \
        --network none \
        --cap-drop=ALL \
        --security-opt=no-new-privileges:true \
        --read-only \
        --tmpfs /tmp:rw,noexec,nosuid,size="${SANDBOX_TMP:-512m}" \
        --memory="${SANDBOX_MEMORY:-2g}" \
        --cpus="${SANDBOX_CPUS:-2}" \
        --pids-limit="${SANDBOX_PIDS:-256}" \
        --env PYTHONDONTWRITEBYTECODE=1 \
        --volume "$REPO_ROOT":/workspace:ro \
        --workdir /workspace \
        "${extra[@]}" \
        "$image" "$@"
}

# --- the systemd sandbox: where the test suite runs (docker-sandbox/run-tests.sh) ----------------------
#
# The same image plus systemd (docker-sandbox/systemd/), booted as a whole machine: systemd is PID 1,
# the test user `sandbox` (uid 10001) has a real systemd user manager, and a second real user `other`
# (uid 10002) exists. The tests run as `sandbox`, as a transient service of its user manager (like a
# program started from a terminal of a real desktop session). Compared with sandbox_run above:
#   - same: no network, source mounted read-only, read-only root filesystem, no host home/config
#     mounts, the CPU/memory/process limits, no-new-privileges, tests as the non-root user `sandbox`;
#   - an init process: systemd as PID 1 (reaps orphans as --init did) instead of docker's tini;
#   - capabilities: not all dropped. systemd keeps CHOWN, DAC_OVERRIDE, FOWNER, SETUID, SETGID and
#     SETPCAP (each one measured as needed to boot and to start user@10001.service); the tests run as
#     a non-root user under no-new-privileges, so they hold none of them;
#   - SYS_ADMIN and AppArmor unconfined only for PID 1's first step (the CMD of systemd/Dockerfile): it remounts
#     the cgroup2 read-write for systemd, then puts itself back under docker-default and drops SYS_ADMIN
#     from its bounding set before it execs systemd. Only `docker exec` processes still start unconfined
#     with SYS_ADMIN in their bounding set: the one exec here runs as `sandbox` (no capabilities) and
#     only hands the test command to the user manager (systemd-run);
#   - writable tmpfs mounts besides /tmp: /run, /run/lock, /var/lib/systemd, /var/log (journald),
#     /var/tmp and the test user's home (/home/sandbox, its user manager's state and the default root).
SYSTEMD_IMAGE_NAME="votype-test-systemd"
SYSTEMD_TEST_UID=10001
SYSTEMD_BOOT_TIMEOUT_S=30

# Print the systemd sandbox image tag for this sandbox image, building it first if needed.
systemd_sandbox_image() {
    local base="$1" hash image
    hash="$( (echo "$base" && cd "$SANDBOX_DIR/systemd" && find . -type f -print0 | sort -z | xargs -0 sha256sum) \
        | sha256sum | cut -c1-12)"
    image="$SYSTEMD_IMAGE_NAME:$hash"
    if ! docker image inspect "$image" >/dev/null 2>&1; then
        echo "sandbox: building $image" >&2
        docker build --quiet --build-arg SANDBOX_IMAGE="$base" --tag "$image" "$SANDBOX_DIR/systemd" >&2 \
            || sandbox_die "systemd image build failed"
    fi
    echo "$image"
}

# Boot the systemd sandbox and print its container ID once the test user's manager runs:
#   systemd_sandbox_start <image> [extra-docker-run-args...]
# Limits as sandbox_run. The caller removes the container (docker rm -f).
systemd_sandbox_start() {
    local image="$1" id
    shift
    id="$(docker run -d \
        --network none \
        --cap-drop=ALL \
        --cap-add=SYS_ADMIN --cap-add=SETPCAP --cap-add=SETUID --cap-add=SETGID \
        --cap-add=CHOWN --cap-add=DAC_OVERRIDE --cap-add=FOWNER \
        --security-opt=apparmor=unconfined \
        --security-opt=no-new-privileges:true \
        --read-only \
        --tmpfs /run:rw,nosuid,nodev,mode=0755 \
        --tmpfs /run/lock:rw,noexec,nosuid,nodev \
        --tmpfs /tmp:rw,noexec,nosuid,size="${SANDBOX_TMP:-512m}" \
        --tmpfs /var/lib/systemd:rw,noexec,nosuid,nodev \
        --tmpfs /var/log:rw,noexec,nosuid,nodev \
        --tmpfs /var/tmp:rw,noexec,nosuid,nodev \
        --tmpfs "/home/sandbox:rw,noexec,nosuid,nodev,uid=$SYSTEMD_TEST_UID,gid=$SYSTEMD_TEST_UID,mode=0700" \
        --memory="${SANDBOX_MEMORY:-2g}" \
        --cpus="${SANDBOX_CPUS:-2}" \
        --pids-limit="$(( ${SANDBOX_PIDS:-256} + 64 ))" \
        --volume "$REPO_ROOT":/workspace:ro \
        "$@" \
        "$image")" || sandbox_die "could not start the systemd sandbox"
    local deadline=$(( SECONDS + SYSTEMD_BOOT_TIMEOUT_S ))
    until docker exec -u sandbox "$id" test -S "/run/user/$SYSTEMD_TEST_UID/systemd/private" 2>/dev/null; do
        if [ "$SECONDS" -ge "$deadline" ] || [ "$(docker inspect -f '{{.State.Running}}' "$id" 2>/dev/null)" != true ]; then
            docker logs "$id" 2>&1 | tail -20 >&2
            docker rm -f "$id" >/dev/null 2>&1
            sandbox_die "the systemd sandbox did not start the test user's manager within ${SYSTEMD_BOOT_TIMEOUT_S} s"
        fi
        sleep 0.1
    done
    echo "$id"
}

# Run a command as the test user, as a transient service of its user manager; returns its exit code.
#   systemd_sandbox_exec <container> [VAR=value...] -- <cmd...>
systemd_sandbox_exec() {
    local id="$1" setenv=()
    shift
    while [ "$#" -gt 0 ] && [ "$1" != "--" ]; do
        setenv+=("--setenv=$1")
        shift
    done
    [ "${1:-}" = "--" ] && shift
    docker exec -u sandbox -w /workspace -e XDG_RUNTIME_DIR="/run/user/$SYSTEMD_TEST_UID" "$id" \
        systemd-run --user --pipe --wait --quiet --collect --same-dir \
        --setenv=PYTHONDONTWRITEBYTECODE=1 "${setenv[@]}" -- "$@"
}

# Build the Rust votype from this checkout; prints the path of target/release/votype.
#   1. On the host, `cargo vendor` copies the crate sources Cargo.lock names into target/vendor (from the local
#      cargo cache; it downloads only what is missing and never runs code from the crates).
#   2. In a container of the rust-builder image (Ubuntu 24.04, the C linker and the system libraries), with no
#      network and the host's Rust toolchain mounted read-only: `cargo build --release --frozen` from target/vendor.
sandbox_build_rust() {
    local sysroot hash image
    sysroot="$(rustc --print sysroot)" || sandbox_die "rustc is not installed"
    [ -x "$sysroot/bin/cargo" ] || sandbox_die "no cargo in the Rust toolchain $sysroot"
    mkdir -p "$REPO_ROOT/target"
    ( cd "$REPO_ROOT" \
        && { "$sysroot/bin/cargo" vendor --locked --offline --versioned-dirs target/vendor >/dev/null 2>&1 \
             || "$sysroot/bin/cargo" vendor --locked --versioned-dirs target/vendor >/dev/null; } ) \
        || sandbox_die "cargo vendor failed"
    hash="$(sha256sum < "$RUST_BUILDER_DIR/Dockerfile" | cut -c1-12)"
    image="$RUST_BUILDER_IMAGE_NAME:$hash"
    if ! docker image inspect "$image" >/dev/null 2>&1; then
        echo "sandbox: building $image" >&2
        docker build --quiet --tag "$image" "$RUST_BUILDER_DIR" >&2 || sandbox_die "rust builder image build failed"
    fi
    docker run --rm \
        --network none \
        --user "$(id -u):$(id -g)" \
        --cap-drop=ALL \
        --security-opt=no-new-privileges:true \
        --read-only \
        --tmpfs /tmp:rw,exec,size=1g \
        --volume "$sysroot":/rust:ro \
        --volume "$REPO_ROOT":/workspace:ro \
        --volume "$REPO_ROOT/target":/workspace/target \
        --env CARGO_HOME=/tmp/cargo-home \
        --env PATH=/rust/bin:/usr/bin:/bin \
        --workdir /workspace \
        "$image" \
        cargo build --release --frozen \
            --config 'source.crates-io.replace-with="vendored"' \
            --config 'source.vendored.directory="/workspace/target/vendor"' >&2 \
        || sandbox_die "cargo build failed"
    echo "$REPO_ROOT/target/release/votype"
}
