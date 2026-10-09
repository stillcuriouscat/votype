#!/usr/bin/env bash
# Build the Votype .deb (a Candidate) from this checkout: <out>/votype_<version>_<arch>.deb
#
# Usage: scripts/build-deb.sh [--version VERSION] [--out DIR] [--rust | --rust-binary FILE]
#   --version      package version. Default: <votype.__version__>~git<commit time UTC>.<short sha>,
#                  which needs git and no uncommitted changes in the packaged sources.
#   --out          output directory (default: dist/)
#   --rust         the Rust build (Architecture: this machine's, amd64): compiles this checkout's Rust
#                  votype first, offline in a container (docker-sandbox/lib.sh sandbox_build_rust; needs
#                  docker and the host's Rust toolchain)
#   --rust-binary  the Rust build around FILE, a Rust votype already compiled from this checkout (the
#                  binary of `VOTYPE_RUST=1 docker-sandbox/run-tests.sh`, or the /usr/bin/votype of a Rust
#                  .deb). Default: $VOTYPE_DEB_RUST_BINARY, which docker-sandbox/run-tests.sh sets when the
#                  tests run a compiled votype, so that tests/thin/test_package.py checks the Rust .deb.
#   Without --rust and --rust-binary: the Python build (Architecture: all).
#
# The last line of stdout is the path of the built .deb. The Python build needs only bash, coreutils,
# sed and dpkg-deb; the Rust build also grep and dpkg-shlibdeps (dpkg-dev). Nothing is installed and no
# root is needed.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PACKAGED_SOURCES=(votype packaging scripts/build-deb.sh)
RUST_SOURCES=(Cargo.toml Cargo.lock build.rs src)
# The Depends of packaging/control.in that only the Python build needs: the interpreter and the gi imports.
PYTHON_ONLY_DEPENDS=("python3 (>= 3.12)" python3-gi gir1.2-gtk-3.0 gir1.2-ayatanaappindicator3-0.1)
# The libraries the Rust build opens with dlopen, which dpkg-shlibdeps cannot see: the tray's libX11.so.6
# and libgio-2.0.so.0 (src/tray.rs). libopencc.so.1.1 (src/chinese.rs) is in the Depends of every build.
RUST_DLOPEN_DEPENDS=(libx11-6 libglib2.0-0t64)
# The version slot of the Rust binary (src/version.rs): the marker, then the version padded with NUL bytes.
RUST_VERSION_MARKER="votype-version-slot:"
RUST_VERSION_SLOT_LEN=64

die() {
    echo "build-deb: $*" >&2
    exit 1
}

base_version() {
    sed -n 's/^__version__ = "\([^"]*\)"$/\1/p' "$REPO_ROOT/votype/__init__.py"
}

# snapshot_version BASE SOURCES...: the version of a build of HEAD, whose SOURCES must be committed.
snapshot_version() {
    local base="$1" stamp sha
    shift
    command -v git >/dev/null 2>&1 || die "git not found; pass --version"
    [ -z "$(git -C "$REPO_ROOT" status --porcelain -- "$@")" ] \
        || die "uncommitted changes in $*; commit them first (or pass --version)"
    stamp="$(TZ=UTC0 git -C "$REPO_ROOT" log -1 --date=format-local:%Y%m%d%H%M%S --format=%cd)"
    sha="$(git -C "$REPO_ROOT" rev-parse --short=7 HEAD)"
    echo "${base}~git${stamp}.${sha}"
}

# Debian version without epoch or revision: starts with a digit; letters, digits, . + ~
valid_version() {
    [[ "$1" =~ ^[0-9][A-Za-z0-9.+~]*$ ]]
}

# Installed-Size in KiB, counted the way dpkg-gencontrol does: each file rounded up, 1 per other entry.
installed_size_kib() {
    find "$1" -mindepth 1 -printf '%y %s\n' \
        | awk '{ total += ($1 == "f") ? int(($2 + 1023) / 1024) : 1 } END { print total }'
}

# Native-package changelog required by Debian policy: one entry for this build.
write_changelog() {
    printf 'votype (%s) unstable; urgency=medium\n\n  * Build of votype %s.\n\n -- %s  %s\n' \
        "$1" "$1" "stillcuriouscat <stillcuriouscat@gmail.com>" "$(LC_ALL=C date -R)"
}

# What every build installs besides its program and copyright file: the user unit, the changelog, the
# man page and the maintainer scripts.
stage_common() {
    local pkg="$1" version="$2"
    install -d "$pkg/DEBIAN" "$pkg/usr/bin" "$pkg/usr/share/votype" \
        "$pkg/usr/lib/systemd/user" "$pkg/usr/share/doc/votype" "$pkg/usr/share/man/man1"
    install -m 0644 "$REPO_ROOT/packaging/votype.service" "$pkg/usr/lib/systemd/user/votype.service"
    write_changelog "$version" | gzip -9n > "$pkg/usr/share/doc/votype/changelog.gz"
    gzip -9n < "$REPO_ROOT/packaging/votype.1" > "$pkg/usr/share/man/man1/votype.1.gz"
    install -m 0755 "$REPO_ROOT/packaging/postinst" "$REPO_ROOT/packaging/prerm" "$REPO_ROOT/packaging/postrm" \
        "$pkg/DEBIAN/"
}

fix_modes() {
    local pkg="$1"
    find "$pkg" -type d -exec chmod 0755 {} +
    find "$pkg/usr" -type f -exec chmod 0644 {} +
    chmod 0755 "$pkg/usr/bin/votype"
}

# The Python build: the votype package under /usr/share/votype, run by the launcher /usr/bin/votype.
stage_python() {
    local pkg="$1" version="$2" init
    stage_common "$pkg" "$version"
    cp -r "$REPO_ROOT/votype" "$pkg/usr/share/votype/"
    find "$pkg/usr/share/votype" \( -name __pycache__ -o -name '*.pyc' \) -prune -exec rm -rf {} +
    init="$pkg/usr/share/votype/votype/__init__.py"
    sed -i "s/^__version__ = \"[^\"]*\"$/__version__ = \"$version\"/" "$init"
    grep -qxF "__version__ = \"$version\"" "$init" || die "could not stamp the version into $init"
    install -m 0755 "$REPO_ROOT/packaging/votype" "$pkg/usr/bin/votype"
    install -m 0644 "$REPO_ROOT/packaging/copyright" "$pkg/usr/share/doc/votype/copyright"
    fix_modes "$pkg"
}

# Write VERSION into the version slot of the Rust binary BIN (src/version.rs), in place.
stamp_rust_version() {
    local bin="$1" version="$2" offsets start
    mapfile -t offsets < <(LC_ALL=C grep -obaF "$RUST_VERSION_MARKER" "$bin" | cut -d: -f1)
    [ "${#offsets[@]}" -eq 1 ] \
        || die "$bin has ${#offsets[@]} version slots (\"$RUST_VERSION_MARKER\"), not one: not a Rust votype"
    [ "${#version}" -le "$RUST_VERSION_SLOT_LEN" ] \
        || die "version $version is longer than the version slot of the binary ($RUST_VERSION_SLOT_LEN bytes)"
    start=$(( offsets[0] + ${#RUST_VERSION_MARKER} ))
    { printf '%s' "$version"; head -c "$(( RUST_VERSION_SLOT_LEN - ${#version} ))" /dev/zero; } \
        | dd of="$bin" bs=1 seek="$start" conv=notrunc status=none
    [ "$(dd if="$bin" bs=1 skip="$start" count="$RUST_VERSION_SLOT_LEN" status=none | tr -d '\0')" = "$version" ] \
        || die "could not stamp the version into $bin"
}

# The Rust build: the binary as /usr/bin/votype and the resource files under /usr/share/votype/resources,
# where the binary finds the tray icons (src/tray.rs). The prompts, the Term list, the settings page and the
# setup suggestions are built into the binary; they are installed all the same, as the Python build does.
stage_rust() {
    local pkg="$1" version="$2" binary="$3"
    stage_common "$pkg" "$version"
    install -m 0755 "$binary" "$pkg/usr/bin/votype"
    stamp_rust_version "$pkg/usr/bin/votype" "$version"
    cp -r "$REPO_ROOT/votype/resources" "$pkg/usr/share/votype/resources"
    find "$pkg/usr/share/votype/resources" \( -name __pycache__ -o -name '*.py' -o -name '*.pyc' \) -prune \
        -exec rm -rf {} +
    cat "$REPO_ROOT/packaging/copyright" "$REPO_ROOT/packaging/copyright-rust" \
        > "$pkg/usr/share/doc/votype/copyright"
    fix_modes "$pkg"
}

# The packages of the libraries the binary BIN links, as Depends items (dpkg-shlibdeps, which reads the
# debian/control of a throwaway source tree in WORKDIR).
shlib_depends() {
    local bin="$1" work="$2/shlibdeps" out
    command -v dpkg-shlibdeps >/dev/null 2>&1 || die "dpkg-shlibdeps not found (package dpkg-dev)"
    mkdir -p "$work/debian"
    printf 'Source: votype\n\nPackage: votype\nArchitecture: any\n' > "$work/debian/control"
    out="$(cd "$work" && dpkg-shlibdeps -O "-e$bin")" || die "dpkg-shlibdeps failed on $bin"
    out="${out#shlibs:Depends=}"
    [ -n "$out" ] || die "dpkg-shlibdeps found no libraries in $bin"
    echo "$out"
}

# The Depends of the Rust build: the libraries the binary links (SHLIBS), packaging/control.in's Depends
# without the Python-only ones, and the libraries the binary opens with dlopen.
rust_depends() {
    local shlibs="$1" common item python_only items=() kept=() dropped=0
    common="$(sed -n 's/^Depends: //p' "$REPO_ROOT/packaging/control.in")"
    IFS=',' read -ra items <<< "$common"
    for item in "${items[@]}"; do
        read -r item <<< "$item"  # trims the spaces around it
        for python_only in "${PYTHON_ONLY_DEPENDS[@]}"; do
            [ "$item" != "$python_only" ] || { dropped=$(( dropped + 1 )); continue 2; }
        done
        kept+=("$item")
    done
    [ "$dropped" -eq "${#PYTHON_ONLY_DEPENDS[@]}" ] \
        || die "packaging/control.in's Depends changed: it lacks some of ${PYTHON_ONLY_DEPENDS[*]}"
    printf '%s' "$shlibs"
    printf ', %s' "${kept[@]}" "${RUST_DLOPEN_DEPENDS[@]}"
}

# DEBIAN/control from packaging/control.in, with this build's Architecture and Depends ("": the template's).
write_control() {
    local pkg="$1" version="$2" arch="$3" depends="$4" size line
    size="$(installed_size_kib "$pkg/usr")"
    while IFS= read -r line; do
        case "$line" in
            "Architecture: "*) line="Architecture: $arch" ;;
            "Depends: "*) [ -z "$depends" ] || line="Depends: $depends" ;;
        esac
        line="${line//@VERSION@/$version}"
        printf '%s\n' "${line//@INSTALLED_SIZE@/$size}"
    done < "$REPO_ROOT/packaging/control.in" > "$pkg/DEBIAN/control"
    (cd "$pkg" && find usr -type f -print0 | sort -z | xargs -0 md5sum) > "$pkg/DEBIAN/md5sums"
    chmod 0644 "$pkg/DEBIAN/control" "$pkg/DEBIAN/md5sums"
}

# Compile this checkout's Rust votype offline in a container; prints the path of the binary.
compile_rust() {
    # shellcheck source=../docker-sandbox/lib.sh
    source "$REPO_ROOT/docker-sandbox/lib.sh"
    sandbox_check_docker
    sandbox_build_rust
}

main() {
    local version="" out="$REPO_ROOT/dist" rust="" binary="${VOTYPE_DEB_RUST_BINARY:-}" sources arch deb shlibs
    local depends
    while [ "$#" -gt 0 ]; do
        case "$1" in
            --version) [ "$#" -ge 2 ] || die "--version needs a value"; version="$2"; shift 2 ;;
            --out) [ "$#" -ge 2 ] || die "--out needs a value"; out="$2"; shift 2 ;;
            --rust) rust=compile; shift ;;
            --rust-binary) [ "$#" -ge 2 ] || die "--rust-binary needs a value"; binary="$2"; shift 2 ;;
            -h|--help) sed -n '2,/^[^#]/{/^#/p}' "${BASH_SOURCE[0]}"; exit 0 ;;
            *) die "unknown argument: $1" ;;
        esac
    done
    if [ -z "$rust" ] && [ -n "$binary" ]; then
        rust=binary
    fi
    command -v dpkg-deb >/dev/null 2>&1 || die "dpkg-deb not found"
    [ -n "$(base_version)" ] || die "no __version__ in votype/__init__.py"
    sources=("${PACKAGED_SOURCES[@]}")
    [ -z "$rust" ] || sources+=("${RUST_SOURCES[@]}")
    [ -n "$version" ] || version="$(snapshot_version "$(base_version)" "${sources[@]}")"
    valid_version "$version" || die "invalid package version: $version"
    if [ "$rust" = binary ]; then
        [ -f "$binary" ] && [ -r "$binary" ] || die "not a readable file: $binary"
    fi

    STAGING="$(mktemp -d)"
    trap 'rm -rf "$STAGING"' EXIT
    if [ -z "$rust" ]; then
        arch=all
        stage_python "$STAGING/pkg" "$version"
        write_control "$STAGING/pkg" "$version" "$arch" ""
    else
        [ "$rust" = binary ] || binary="$(compile_rust)"
        arch="$(dpkg --print-architecture)"
        stage_rust "$STAGING/pkg" "$version" "$binary"
        shlibs="$(shlib_depends "$STAGING/pkg/usr/bin/votype" "$STAGING")"
        depends="$(rust_depends "$shlibs")"
        write_control "$STAGING/pkg" "$version" "$arch" "$depends"
    fi

    mkdir -p "$out"
    deb="$(cd "$out" && pwd)/votype_${version}_${arch}.deb"
    dpkg-deb --root-owner-group -Zxz --build "$STAGING/pkg" "$deb" >&2
    echo "$deb"
}

main "$@"
