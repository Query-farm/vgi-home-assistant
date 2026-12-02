#!/usr/bin/env bash
# Run a command with the mock Home Assistant (test/mock_ha/server.py) up and the
# worker's environment pointed at it, e.g. so vgi-lint can execute the examples:
#
#   ci/with-mock-ha.sh vgi-lint lint .venv/bin/vgi-home-assistant-worker
#
# PYTHON (default: .venv/bin/python) must have aiohttp. Writes are enabled: the
# mock is disposable, and the call_service/fire_event examples must run too.
set -euo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
PYTHON="${PYTHON:-$REPO/.venv/bin/python}"
LOG="$(mktemp)"
$PYTHON "$REPO/test/mock_ha/server.py" > "$LOG" 2>&1 &
PID=$!
trap 'kill $PID 2>/dev/null || true; rm -f "$LOG"' EXIT
for _ in $(seq 1 60); do
  PORT="$(sed -n 's/^PORT:\([0-9][0-9]*\).*/\1/p' "$LOG" | head -1)"
  [ -n "$PORT" ] && break
  kill -0 "$PID" 2>/dev/null || { cat "$LOG"; exit 1; }
  sleep 0.25
done
[ -n "${PORT:-}" ] || { echo "mock Home Assistant never started"; cat "$LOG"; exit 1; }
export HA_URL="http://127.0.0.1:$PORT" HA_TOKEN=test-token HA_ALLOW_WRITES=1
"$@"
