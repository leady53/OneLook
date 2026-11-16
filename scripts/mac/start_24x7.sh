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

echo "[OneLook] Starting 24/7 macOS host with sleep guard (caffeinate) and scheduled batch syncs..."
exec caffeinate -i "$ROOT_DIR/.venv/bin/python" -m app.cli serve --host 127.0.0.1 --port 8000 --scheduled-sync
