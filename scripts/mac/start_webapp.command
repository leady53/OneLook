#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT_DIR"

if [ ! -x "$ROOT_DIR/.venv/bin/python" ]; then
  bash "$ROOT_DIR/scripts/mac/setup.sh"
fi

if [ -d "/Applications/Beeper Desktop.app" ]; then
  open -g -a "Beeper Desktop" || true
elif [ -d "/Applications/Beeper.app" ]; then
  open -g -a "Beeper" || true
fi

(sleep 2 && open "http://127.0.0.1:8000") &

echo "[OneLook] Starting interactive WebApp on http://127.0.0.1:8000 ..."
exec "$ROOT_DIR/.venv/bin/python" -m app.cli serve --host 127.0.0.1 --port 8000 --sync-on-start
