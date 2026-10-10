#!/usr/bin/env bash
# Verify the .deb lifecycle in a clean ubuntu:24.04 container:
# install A -> upgrade to B -> downgrade to A -> remove -> purge, then an install
# on a machine with ALSA but no PipeWire, plus a Candidate run on a root of its
# own. Nothing touches the host.
#
# Usage: scripts/verify-deb-lifecycle.sh [BUILD-OPTIONS]
#   Builds two versions of this checkout (2.0.0~verify1 and 2.0.0~verify2) into a
#   temp dir. The container needs network access for apt to fetch the Depends.
#   BUILD-OPTIONS go to scripts/build-deb.sh: none for the Python build, --rust or
#   --rust-binary FILE for the Rust build.
#
# Most checks hold for any build. The rest depend on the build, told by the .deb's Architecture:
#   python (all)    the package under /usr/share/votype/votype, a source checkout in the cwd cannot shadow
#                   it, and the Depends provide the tray and settings page imports;
#   rust (other)    /usr/bin/votype is an ELF binary whose libraries are all found (ldd), its resource
#                   files are listed by dpkg -L, and its daemon (--no-tray: no display here) goes idle.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
IMAGE="ubuntu:24.04"
VERSION_A="2.0.0~verify1"
VERSION_B="2.0.0~verify2"

debs="$(mktemp -d)"
trap 'rm -rf "$debs"' EXIT
chmod 0755 "$debs"  # the container reads it as root and as an unprivileged user
"$REPO_ROOT/scripts/build-deb.sh" --version "$VERSION_A" --out "$debs" "$@" >/dev/null 2>&1
"$REPO_ROOT/scripts/build-deb.sh" --version "$VERSION_B" --out "$debs" "$@" >/dev/null 2>&1
deb_a="$(ls "$debs"/votype_"$VERSION_A"_*.deb)"
deb_b="$(ls "$debs"/votype_"$VERSION_B"_*.deb)"
arch="$(dpkg-deb -f "$deb_a" Architecture)"
[ "$(dpkg-deb -f "$deb_b" Architecture)" = "$arch" ] || { echo "A and B have different Architectures" >&2; exit 1; }
build=rust
[ "$arch" = all ] && build=python

docker run --rm \
    --volume "$debs":/debs:ro \
    --volume "$REPO_ROOT":/src:ro \
    --env VERSION_A="$VERSION_A" --env VERSION_B="$VERSION_B" --env BUILD="$build" \
    --env A="/debs/$(basename "$deb_a")" --env B="/debs/$(basename "$deb_b")" \
    "$IMAGE" bash -euo pipefail -c '
HOME_T=/home/tester
PROD=$HOME_T/.config/voice-input
CSV=$PROD/transcriptions.csv

# The resource files of the Rust .deb (scripts/build-deb.sh stage_rust).
RUST_RESOURCES=(/usr/share/votype/resources/polish-system.txt /usr/share/votype/resources/terms.txt
    /usr/share/votype/resources/polish-phonemes.txt /usr/share/votype/resources/settings-page.html
    /usr/share/votype/resources/setup-suggestions.json /usr/share/votype/resources/icons/mic-idle.svg)

pass() { echo "PASS  $*"; }
fail() { echo "FAIL  $*"; exit 1; }
as_tester() { su tester -s /bin/bash -c "$1"; }

check_installed() {
    local version="$1" step="$2" first
    [ "$(dpkg-query -W -f="\${Version}" votype)" = "$version" ] || fail "$step: dpkg version"
    [ "$(as_tester "votype --version")" = "votype $version" ] || fail "$step: votype --version"
    local files=(/usr/bin/votype /usr/lib/systemd/user/votype.service /usr/share/doc/votype/copyright)
    if [ "$BUILD" = python ]; then
        files+=(/usr/share/votype/votype/cli.py /usr/share/votype/votype/resources/polish-system.txt)
    else
        [ "${#RUST_RESOURCES[@]}" -gt 0 ] || fail "$step: no Rust resource files listed (RUST_RESOURCES)"
        files+=("${RUST_RESOURCES[@]}")
    fi
    for f in "${files[@]}"; do
        dpkg -L votype | grep -qx "$f" || fail "$step: dpkg -L lacks $f"
        [ -e "$f" ] || fail "$step: $f missing on disk"
    done
    first="$(as_tester "votype status" | head -1 || true)"
    case "$first" in
        "root=$PROD socket=@votype-"*) ;;
        *) fail "$step: status first line: $first" ;;
    esac
    if [ "$BUILD" = python ]; then
        [ "$(as_tester "cd /src && votype --version")" = "votype $version" ] \
            || fail "$step: a source checkout in the cwd shadowed the installed code"
    else
        [ "$(head -c 4 /usr/bin/votype | od -An -c | tr -d " ")" = "177ELF" ] || fail "$step: /usr/bin/votype is not ELF"
    fi
    [ -L /etc/systemd/user/graphical-session.target.wants/votype.service ] || fail "$step: unit not enabled by postinst"
    [ "$(sha256sum < "$CSV")" = "$CSV_SUM" ] || fail "$step: transcriptions.csv changed"
    pass "$step ($BUILD): version $version, files listed by dpkg -L, status on $PROD, unit enabled, CSV unchanged"
}

check_absent() {
    local step="$1"
    dpkg-query -W -f="\${Status}" votype 2>/dev/null | grep -q "install ok installed" && fail "$step: still installed"
    [ ! -e /usr/bin/votype ] && [ ! -e /usr/share/votype ] || fail "$step: files left behind"
    [ "$(sha256sum < "$CSV")" = "$CSV_SUM" ] || fail "$step: transcriptions.csv changed"
    pass "$step: package gone, /usr/bin/votype and /usr/share/votype removed, CSV unchanged"
}

export DEBIAN_FRONTEND=noninteractive
apt-get update -qq >/dev/null
useradd --create-home tester
install -d -o tester -g tester "$HOME_T/.config" "$PROD"
printf "timestamp,audio_path,primary_asr,secondary_asr,polished,post_processor\n2026-10-01T10:00:00,$PROD/recording_x.wav,a,b,c,gemini-merge\n" > "$CSV"
chown tester:tester "$CSV"
CSV_SUM="$(sha256sum < "$CSV")"

apt-get install -y -qq "$A" >/dev/null 2>&1 || fail "install A"
check_installed "$VERSION_A" "install A"
for tool in pw-record xdotool xprop xclip notify-send; do command -v "$tool" >/dev/null || fail "Depends lack $tool"; done
if [ "$BUILD" = python ]; then
    as_tester "PYTHONPATH=/usr/share/votype python3 -s -P -c \"import votype.tray, votype.settings_page\"" 2>/dev/null \
        || fail "Depends do not provide the tray/settings page imports (gi, Gtk 3, Gio, AyatanaAppIndicator3)"
    pass "Depends provide gi + Gtk 3 + AyatanaAppIndicator3 imports and pw-record, xdotool, xprop, xclip, notify-send"
else
    ! ldd /usr/bin/votype | grep -q "not found" || fail "Depends lack libraries of /usr/bin/votype"
    daemon="$(as_tester "votype --root /tmp/lc daemon --no-tray >/tmp/lc-daemon.log 2>&1 & echo \$!")"
    idle=""
    for _ in $(seq 50); do
        as_tester "votype --root /tmp/lc status" 2>/dev/null | grep -qx "Daemon: idle" && { idle=yes; break; }
        sleep 0.2
    done
    kill "$daemon" 2>/dev/null || true
    [ -n "$idle" ] || fail "the daemon (--no-tray) was not idle within 10 s: $(cat /tmp/lc-daemon.log)"
    pass "Depends provide every library of /usr/bin/votype and pw-record, xdotool, xprop, xclip, notify-send; the daemon goes idle"
fi

apt-get install -y -qq "$B" >/dev/null 2>&1 || fail "upgrade to B"
check_installed "$VERSION_B" "upgrade to B"

apt-get install -y -qq --allow-downgrades "$A" >/dev/null 2>&1 || fail "downgrade to A"
check_installed "$VERSION_A" "downgrade to A"

as_tester "dpkg-deb -x $B /tmp/candidate"
first="$(as_tester "/tmp/candidate/usr/bin/votype --root /tmp/candidate-config status" | head -1 || true)"
case "$first" in
    "root=/tmp/candidate-config socket=@votype-"*) ;;
    *) fail "Candidate on its own root: $first" ;;
esac
[ "$(as_tester "/tmp/candidate/usr/bin/votype --version")" = "votype $VERSION_B" ] || fail "Candidate version"
[ "$(ls -A "$PROD")" = "transcriptions.csv" ] || fail "Candidate on its own root: the default root was written"
pass "Candidate runs on its own root and leaves the default root alone"

apt-get remove -y -qq votype >/dev/null 2>&1 || fail "remove"
check_absent "remove"
apt-get install -y -qq "$A" >/dev/null 2>&1 && apt-get purge -y -qq votype >/dev/null 2>&1 || fail "purge"
[ ! -e /etc/systemd/user/graphical-session.target.wants/votype.service ] \
    && [ ! -L /etc/systemd/user/graphical-session.target.wants/votype.service ] || fail "purge: enable link left"
check_absent "purge"

# Depends: pipewire-bin | alsa-utils. Without PipeWire the recorder falls back to arecord.
apt-get purge -y -qq pipewire-bin >/dev/null 2>&1 || fail "alsa-only: purge pipewire-bin"
apt-get install -y -qq --no-install-recommends alsa-utils >/dev/null 2>&1 || fail "alsa-only: install alsa-utils"
apt-get install -y -qq "$A" >/dev/null 2>&1 || fail "alsa-only: install A (Depends must accept alsa-utils)"
check_installed "$VERSION_A" "alsa-only install"
! command -v pw-record >/dev/null || fail "alsa-only: the install pulled in pw-record"
command -v arecord >/dev/null || fail "alsa-only: arecord missing"
pass "alsa-only: installs with arecord and without pw-record"
'
