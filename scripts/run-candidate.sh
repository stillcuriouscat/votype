#!/usr/bin/env bash
# Run a Candidate (a built .deb) in isolation, without installing it.
#
# Usage: scripts/run-candidate.sh DEB [votype-args...]
#   Extracts DEB into <dir>/<version>/root (replacing an earlier extraction) and
#   runs its own launcher with --root <dir>/<version>/config, so its settings and
#   Training data never mix with the default root's. With no votype-args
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

# The .deb's Depends must be satisfied, as dpkg -i would require: the Candidate runs on the system Python
# and tools. dpkg-checkbuilddeps (dpkg-dev) checks a relation string against the dpkg database with dpkg's
# own parser: "|" alternatives, version constraints, virtual packages. It ignores $DPKG_ADMINDIR, so it is
# passed on, as dpkg and dpkg-query honour it. Its messages differ between dpkg versions, so the unmet
# items are named by checking each comma-separated item on its own.
satisfied() {
    dpkg-checkbuilddeps --admindir="${DPKG_ADMINDIR:-/var/lib/dpkg}" -d "$1" /dev/null >/dev/null 2>&1
}

check_depends() {
    local depends items item missing=()
    command -v dpkg-checkbuilddeps >/dev/null || die "dpkg-checkbuilddeps not found (package dpkg-dev)"
    depends="$(dpkg-deb -f "$1" Depends | tr '\n' ' ')"
    satisfied "$depends" && return
    IFS=',' read -ra items <<< "$depends"
    for item in "${items[@]}"; do
        read -r item <<< "$item"  # trims the spaces around it
        satisfied "$item" || missing+=("$item")
    done
    [ "${#missing[@]}" -gt 0 ] || die "dpkg-checkbuilddeps rejects Depends: $depends"
    item="$(printf '%s, ' "${missing[@]}")"
    die "missing dependencies: ${item%, } (install them with apt)"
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
