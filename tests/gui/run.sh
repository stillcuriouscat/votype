#!/usr/bin/env bash
# Run a Midscene GUI script on a private Xvfb display with a private D-Bus session bus,
# so nothing reaches the user's desktop, their accessibility bus or their notifications.
#
#   ./run.sh                       # settings-dialog.test.mjs
#   ./run.sh probe.mjs             # one model call, to check the endpoint first
#
# Env: VOTYPE_GUI_DISPLAY (default 94), VOTYPE_GUI_MODEL_BUDGET (model calls allowed in this run).
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCRIPT="${1:-settings-dialog.test.mjs}"
DISPLAY_NUM="${VOTYPE_GUI_DISPLAY:-94}"
RESOLUTION="1024x768x24"

if [ -e "/tmp/.X${DISPLAY_NUM}-lock" ] || [ -e "/tmp/.X11-unix/X${DISPLAY_NUM}" ]; then
    echo "run.sh: display :${DISPLAY_NUM} is already in use; set VOTYPE_GUI_DISPLAY" >&2
    exit 2
fi

WORK="$(mktemp -d "${TMPDIR:-/tmp}/votype-gui.XXXXXX")"
XVFB_PID=""
DBUS_PID=""

cleanup() {
    # Only the exact PIDs started here; never pattern-based kills.
    [ -n "$DBUS_PID" ] && kill "$DBUS_PID" 2>/dev/null || true
    [ -n "$XVFB_PID" ] && kill "$XVFB_PID" 2>/dev/null && wait "$XVFB_PID" 2>/dev/null || true
    rm -rf "$WORK"
}
trap cleanup EXIT INT TERM

Xvfb ":${DISPLAY_NUM}" -screen 0 "$RESOLUTION" -nolisten tcp -noreset >"$WORK/xvfb.log" 2>&1 &
XVFB_PID=$!
for _ in $(seq 50); do
    [ -e "/tmp/.X11-unix/X${DISPLAY_NUM}" ] && break
    sleep 0.1
done
[ -e "/tmp/.X11-unix/X${DISPLAY_NUM}" ] || { echo "run.sh: Xvfb did not start" >&2; cat "$WORK/xvfb.log" >&2; exit 1; }

DBUS_INFO="$(dbus-daemon --session --fork --print-address=1 --print-pid=1)"
DBUS_ADDRESS="$(sed -n 1p <<<"$DBUS_INFO")"
DBUS_PID="$(sed -n 2p <<<"$DBUS_INFO")"

cd "$HERE"
env -u WAYLAND_DISPLAY -u XAUTHORITY -u AT_SPI_BUS_ADDRESS \
    DISPLAY=":${DISPLAY_NUM}" \
    DBUS_SESSION_BUS_ADDRESS="$DBUS_ADDRESS" \
    NO_AT_BRIDGE=1 GTK_A11Y=none \
    VOTYPE_GUI_WORK="$WORK" \
    node "$SCRIPT"
