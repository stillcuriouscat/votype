# Build image for the Rust votype (docker-sandbox/lib.sh: sandbox_build_rust): only the C linker driver and the
# system libraries the binary links against, on the system the .deb targets (Ubuntu 24.04). The Rust toolchain is
# not in the image: the host's is mounted read-only, and the crate sources come from `cargo vendor` on the host,
# so the build runs with no network and runs no code fetched at build time.
FROM ubuntu:24.04
RUN --mount=type=cache,id=votype-apt-ubuntu-archives,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,id=votype-apt-ubuntu-lists,target=/var/lib/apt/lists,sharing=locked \
    rm -f /etc/apt/apt.conf.d/docker-clean \
    && apt-get update \
    && apt-get install -y --no-install-recommends gcc libc6-dev libsqlite3-dev libreadline-dev
