#!/usr/bin/env bash
# Usage: safe_recipe.sh <filename-query> <recipe.json|-> <preview.jpg>
# Runs recipe.py; if darktable hangs or has crashed, restarts it (waits until idle) and retries once.
# WARNING: restarting kills the running darktable GUI.
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$HERE/../.." && pwd)"
P="${DTMCP_PYTHON:-$REPO/.venv/bin/python}"
LOG="${DTMCP_DT_LOG:-${TMPDIR:-/tmp}/darktable-mcp-gui.log}"
img="$1"; rec="$2"; out="$3"
if [ "$rec" = "-" ]; then rec=$(mktemp); cat > "$rec"; fi

alive() { "$P" "$HERE/dt.py" dt_status 2>/dev/null | grep -q '"ok": true'; }

restart_dt() {
  pkill -TERM -x darktable
  for _ in 1 2 3 4 5; do pgrep -x darktable >/dev/null || break; sleep 2; done
  pkill -KILL -x darktable 2>/dev/null; sleep 1
  rm -f "${XDG_CONFIG_HOME:-$HOME/.config}"/darktable/*.lock
  (setsid darktable >>"$LOG" 2>&1 &)
  for _ in $(seq 1 20); do sleep 3; alive && break; done
  sleep 30   # let thumbnail generation settle; driving a busy GUI corrupts GTK state
}

for attempt in 1 2; do
  alive || restart_dt
  if timeout 150 "$P" "$HERE/recipe.py" "$img" "$rec" "$out" 2>&1 | tail -1 | grep -q '^preview'; then
    echo "ok $img -> $out"; exit 0
  fi
  echo "attempt $attempt failed for $img; restarting darktable"
  restart_dt
done
exit 1
