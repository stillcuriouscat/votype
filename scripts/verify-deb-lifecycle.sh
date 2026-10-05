#!/usr/bin/env bash
# Verify the .deb lifecycle in a clean ubuntu:24.04 container:
# install A -> upgrade to B -> downgrade to A -> remove -> purge, then an install
# on a machine with ALSA but no PipeWire, plus the Production-root guard for
# source and Candidate runs. Nothing touches the host.
#
# Usage: scripts/verify-deb-lifecycle.sh
#   Builds two versions of this checkout (2.0.0~verify1 and 2.0.0~verify2) into a
#   temp dir. The container needs network access for apt to fetch the Depends.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
IMAGE="ubuntu:24.04"
VERSION_A="2.0.0~verify1"
VERSION_B="2.0.0~verify2"

debs="$(mktemp -d)"
trap 'rm -rf "$debs"' EXIT
chmod 0755 "$debs"  # the container reads it as root and as an unprivileged user
"$REPO_ROOT/scripts/build-deb.sh" --version "$VERSION_A" --out "$debs" >/dev/null 2>&1
"$REPO_ROOT/scripts/build-deb.sh" --version "$VERSION_B" --out "$debs" >/dev/null 2>&1

docker run --rm \
    --volume "$debs":/debs:ro \
    --volume "$REPO_ROOT":/src:ro \
    --env VERSION_A="$VERSION_A" --env VERSION_B="$VERSION_B" \
    "$IMAGE" bash -euo pipefail -c '
A=/debs/votype_${VERSION_A}_all.deb
B=/debs/votype_${VERSION_B}_all.deb
HOME_T=/home/tester
PROD=$HOME_T/.config/voice-input
CSV=$PROD/transcriptions.csv

pass() { echo "PASS  $*"; }
fail() { echo "FAIL  $*"; exit 1; }
as_tester() { su tester -s /bin/bash -c "$1"; }

check_installed() {
    local version="$1" step="$2" first
    [ "$(dpkg-query -W -f="\${Version}" votype)" = "$version" ] || fail "$step: dpkg version"
    [ "$(as_tester "votype --version")" = "votype $version" ] || fail "$step: votype --version"
    for f in /usr/bin/votype /usr/share/votype/votype/cli.py /usr/share/votype/votype/resources/polish-system.txt \
             /usr/lib/systemd/user/votype.service /usr/share/doc/votype/copyright; do
        dpkg -L votype | grep -qx "$f" || fail "$step: dpkg -L lacks $f"
        [ -e "$f" ] || fail "$step: $f missing on disk"
    done
    first="$(as_tester "votype status" | head -1 || true)"
    case "$first" in
        "root=$PROD channel=production socket=@votype-"*) ;;
        *) fail "$step: status first line: $first" ;;
    esac
    [ "$(as_tester "cd /src && votype --version")" = "votype $version" ] \
        || fail "$step: a source checkout in the cwd shadowed the installed code"
    [ -L /etc/systemd/user/graphical-session.target.wants/votype.service ] || fail "$step: unit not enabled by postinst"
    [ "$(sha256sum < "$CSV")" = "$CSV_SUM" ] || fail "$step: transcriptions.csv changed"
    pass "$step: version $version, files listed by dpkg -L, status=production, unit enabled, CSV unchanged"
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
as_tester "PYTHONPATH=/usr/share/votype python3 -s -P -c \"import votype.tray, votype.settings_page\"" 2>/dev/null \
    || fail "Depends do not provide the tray/settings page imports (gi, Gtk 3, Gio, AyatanaAppIndicator3)"
for tool in pw-record xdotool xprop xclip notify-send; do command -v "$tool" >/dev/null || fail "Depends lack $tool"; done
pass "Depends provide gi + Gtk 3 + AyatanaAppIndicator3 imports and pw-record, xdotool, xprop, xclip, notify-send"

apt-get install -y -qq "$B" >/dev/null 2>&1 || fail "upgrade to B"
check_installed "$VERSION_B" "upgrade to B"

apt-get install -y -qq --allow-downgrades "$A" >/dev/null 2>&1 || fail "downgrade to A"
check_installed "$VERSION_A" "downgrade to A"

as_tester "dpkg-deb -x $B /tmp/candidate"
out="$(as_tester "VOTYPE_ROOT=$PROD /tmp/candidate/usr/bin/votype status 2>&1")" && fail "guard (Candidate): started"
echo "$out" | grep -q "Production" || fail "guard (Candidate): message: $out"
out="$(as_tester "cd /src && VOTYPE_ROOT=$PROD python3 -m votype status 2>&1")" && fail "guard (source): started"
echo "$out" | grep -q "Production" || fail "guard (source): message: $out"
out="$(as_tester "/tmp/candidate/usr/bin/votype --root $PROD/sub settings show 2>&1")" && fail "guard (subdir): started"
first="$(as_tester "/tmp/candidate/usr/bin/votype --root /tmp/candidate-config status" | head -1 || true)"
case "$first" in
    "root=/tmp/candidate-config channel=development socket=@votype-"*) ;;
    *) fail "Candidate on its own root: $first" ;;
esac
[ "$(as_tester "/tmp/candidate/usr/bin/votype --version")" = "votype $VERSION_B" ] || fail "Candidate version"
[ ! -e "$PROD/sub" ] && [ "$(ls -A "$PROD")" = "transcriptions.csv" ] || fail "guard: Production root was written"
pass "guard: Candidate and source refuse VOTYPE_ROOT=Production (and a subdir); Candidate on its own root is development"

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
