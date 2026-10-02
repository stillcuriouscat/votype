#!/usr/bin/env bash
# Run a Candidate (a built .deb) in isolation, without installing it.
#
# Usage: scripts/run-candidate.sh DEB [votype-args...]
#   Extracts DEB into <dir>/<version>/root (replacing an earlier extraction) and
#   runs its own launcher with --root <dir>/<version>/config, so its settings and
#   Training data never mix with Production or Development. With no votype-args
#   it only extracts and prints the paths.
#
#   <dir> is ~/.cache/votype-candidate (override with VOTYPE_CANDIDATE_DIR).
#
# Examples:
#   scripts/run-candidate.sh dist/votype_X_all.deb status
#   scripts/run-candidate.sh dist/votype_X_all.deb daemon --no-tray &
#   scripts/run-candidate.sh dist/votype_X_all.deb toggle
#   scripts/run-candidate.sh dist/votype_X_all.deb transcribe some-recording.wav
set -euo pipefail

die() {
    echo "run-candidate: $*" >&2
    exit 1
}

# Every package in the .deb's Depends must be installed: the Candidate runs on the system Python and tools.
check_depends() {
    local deb="$1" missing=() name
    for name in $(dpkg-deb -f "$deb" Depends | tr ',' '\n' | sed 's/(.*)//; s/[[:space:]]//g'); do
        dpkg-query -W -f='${Status}' "$name" 2>/dev/null | grep -q "install ok installed" || missing+=("$name")
    done
    [ "${#missing[@]}" -eq 0 ] || die "missing dependencies: ${missing[*]} (install them with apt)"
}

extract() {
    local deb="$1" root="$2"
    rm -rf "$root.new"
    mkdir -p "$root.new"
    dpkg-deb -x "$deb" "$root.new"
    rm -rf "$root"
    mv -f "$root.new" "$root"
}

main() {
    [ "$#" -ge 1 ] || die "usage: $0 DEB [votype-args...]"
    local deb="$1" version base
    shift
    [ -f "$deb" ] || die "no such file: $deb"
    version="$(dpkg-deb -f "$deb" Version)"
    [ -n "$version" ] || die "not a .deb with a Version: $deb"
    check_depends "$deb"

    base="${VOTYPE_CANDIDATE_DIR:-$HOME/.cache/votype-candidate}/$version"
    extract "$deb" "$base/root"
    mkdir -p "$base/config"
    echo "candidate: version=$version root=$base/root config=$base/config" >&2
    [ "$#" -gt 0 ] || exit 0
    exec "$base/root/usr/bin/votype" --root "$base/config" "$@"
}

main "$@"
