#!/usr/bin/env bash
# Build the Votype .deb (a Candidate) from this checkout: <out>/votype_<version>_all.deb
#
# Usage: scripts/build-deb.sh [--version VERSION] [--out DIR]
#   --version  package version. Default: <votype.__version__>~git<commit time UTC>.<short sha>,
#              which needs git and no uncommitted changes in the packaged sources.
#   --out      output directory (default: dist/)
#
# The last line of stdout is the path of the built .deb. Needs only bash,
# coreutils, sed and dpkg-deb; nothing is installed and no root is needed.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PACKAGED_SOURCES=(votype packaging scripts/build-deb.sh)

die() {
    echo "build-deb: $*" >&2
    exit 1
}

base_version() {
    sed -n 's/^__version__ = "\([^"]*\)"$/\1/p' "$REPO_ROOT/votype/__init__.py"
}

snapshot_version() {
    local base="$1" stamp sha
    command -v git >/dev/null 2>&1 || die "git not found; pass --version"
    [ -z "$(git -C "$REPO_ROOT" status --porcelain -- "${PACKAGED_SOURCES[@]}")" ] \
        || die "uncommitted changes in ${PACKAGED_SOURCES[*]}; commit them first (or pass --version)"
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

stage_package() {
    local pkg="$1" version="$2" init
    install -d "$pkg/DEBIAN" "$pkg/usr/bin" "$pkg/usr/share/votype" \
        "$pkg/usr/lib/systemd/user" "$pkg/usr/share/doc/votype" "$pkg/usr/share/man/man1"
    cp -r "$REPO_ROOT/votype" "$pkg/usr/share/votype/"
    find "$pkg/usr/share/votype" \( -name __pycache__ -o -name '*.pyc' \) -prune -exec rm -rf {} +
    init="$pkg/usr/share/votype/votype/__init__.py"
    sed -i "s/^__version__ = \"[^\"]*\"$/__version__ = \"$version\"/" "$init"
    grep -qxF "__version__ = \"$version\"" "$init" || die "could not stamp the version into $init"
    install -m 0755 "$REPO_ROOT/packaging/votype" "$pkg/usr/bin/votype"
    install -m 0644 "$REPO_ROOT/packaging/votype.service" "$pkg/usr/lib/systemd/user/votype.service"
    install -m 0644 "$REPO_ROOT/packaging/copyright" "$pkg/usr/share/doc/votype/copyright"
    write_changelog "$version" | gzip -9n > "$pkg/usr/share/doc/votype/changelog.gz"
    gzip -9n < "$REPO_ROOT/packaging/votype.1" > "$pkg/usr/share/man/man1/votype.1.gz"
    install -m 0755 "$REPO_ROOT/packaging/postinst" "$REPO_ROOT/packaging/prerm" "$REPO_ROOT/packaging/postrm" \
        "$pkg/DEBIAN/"
    find "$pkg" -type d -exec chmod 0755 {} +
    find "$pkg/usr" -type f -exec chmod 0644 {} +
    chmod 0755 "$pkg/usr/bin/votype"
}

write_control() {
    local pkg="$1" version="$2" size
    size="$(installed_size_kib "$pkg/usr")"
    sed -e "s/@VERSION@/$version/" -e "s/@INSTALLED_SIZE@/$size/" \
        "$REPO_ROOT/packaging/control.in" > "$pkg/DEBIAN/control"
    (cd "$pkg" && find usr -type f -print0 | sort -z | xargs -0 md5sum) > "$pkg/DEBIAN/md5sums"
    chmod 0644 "$pkg/DEBIAN/control" "$pkg/DEBIAN/md5sums"
}

main() {
    local version="" out="$REPO_ROOT/dist" deb
    while [ "$#" -gt 0 ]; do
        case "$1" in
            --version) [ "$#" -ge 2 ] || die "--version needs a value"; version="$2"; shift 2 ;;
            --out) [ "$#" -ge 2 ] || die "--out needs a value"; out="$2"; shift 2 ;;
            -h|--help) sed -n '2,10p' "${BASH_SOURCE[0]}"; exit 0 ;;
            *) die "unknown argument: $1" ;;
        esac
    done
    command -v dpkg-deb >/dev/null 2>&1 || die "dpkg-deb not found"
    [ -n "$(base_version)" ] || die "no __version__ in votype/__init__.py"
    [ -n "$version" ] || version="$(snapshot_version "$(base_version)")"
    valid_version "$version" || die "invalid package version: $version"

    STAGING="$(mktemp -d)"
    trap 'rm -rf "$STAGING"' EXIT
    stage_package "$STAGING/pkg" "$version"
    write_control "$STAGING/pkg" "$version"

    mkdir -p "$out"
    deb="$(cd "$out" && pwd)/votype_${version}_all.deb"
    dpkg-deb --root-owner-group -Zxz --build "$STAGING/pkg" "$deb" >&2
    echo "$deb"
}

main "$@"
