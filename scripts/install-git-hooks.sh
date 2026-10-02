#!/usr/bin/env bash
# Install (or update) a pre-push hook that runs the sandboxed test suite.
#
# The block is inserted between markers into the active pre-push hook
# (honouring core.hooksPath), so hooks managed by other tools are preserved.
# Re-running is idempotent. Bypass for a single push: git push --no-verify
#
# Usage: scripts/install-git-hooks.sh [--hooks-dir DIR]
set -euo pipefail

BEGIN_MARKER="# --- BEGIN VOTYPE SANDBOX TESTS ---"
END_MARKER="# --- END VOTYPE SANDBOX TESTS ---"

if [ "${1:-}" = "--hooks-dir" ] && [ -n "${2:-}" ]; then
    hooks_dir="$2"
else
    hooks_dir="$(git rev-parse --path-format=absolute --git-path hooks)"
fi
hook="$hooks_dir/pre-push"

block="$(cat <<EOF
$BEGIN_MARKER
# Installed by scripts/install-git-hooks.sh. Blocks the push if tests fail.
_votype_root="\$(git rev-parse --show-toplevel)"
# Older checkouts without docker-sandbox/lib.sh predate the sandbox runner.
if [ -f "\$_votype_root/docker-sandbox/lib.sh" ]; then
  "\$_votype_root/docker-sandbox/run-tests.sh" </dev/null || {
    echo "pre-push: sandbox tests failed, push blocked (bypass: git push --no-verify)" >&2
    exit 1
  }
fi
$END_MARKER
EOF
)"

mkdir -p "$hooks_dir"
if [ ! -f "$hook" ]; then
    printf '#!/usr/bin/env sh\n' >"$hook"
fi

# Drop any previous copy of our block, then append the current one.
tmp="$(mktemp)"
trap 'rm -f "$tmp"' EXIT
awk -v b="$BEGIN_MARKER" -v e="$END_MARKER" '
    $0 == b { skip = 1; next }
    $0 == e { skip = 0; next }
    !skip
' "$hook" >"$tmp"
printf '%s\n' "$block" >>"$tmp"
cat "$tmp" >"$hook"
chmod +x "$hook"

echo "Installed sandbox test block into $hook"
