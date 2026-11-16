#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT_DIR"

if [ ! -d ".venv" ]; then
  echo "[OneLook] Virtual environment not found. Running scripts/mac/setup_mac.sh first..."
  bash scripts/mac/setup_mac.sh
fi

# Launch Beeper Desktop in the background if installed on this Mac
if [ -d "/Applications/Beeper Desktop.app" ]; then
  open -g -a "Beeper Desktop" || true
elif [ -d "/Applications/Beeper.app" ]; then
  open -g -a "Beeper" || true
fi

# Open OneLook dashboard shortly after server startup
(sleep 2 && open "http://127.0.0.1:8000") &

echo "[OneLook] Starting MacBook On-Demand Consolidation server on http://127.0.0.1:8000 ..."
exec "$ROOT_DIR/.venv/bin/python" -m app.main --host 127.0.0.1 --port 8000 --sync-on-start
