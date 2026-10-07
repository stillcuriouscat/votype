# Shared helpers for the Docker test sandbox. Source this file; do not execute it.
#
# The sandbox guarantees tests cannot reach Production state
# (~/.config/voice-input, ~/.local/share/voice-input, the running daemon/socket):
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
