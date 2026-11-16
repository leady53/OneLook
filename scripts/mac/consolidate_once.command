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

echo "[OneLook] Running headless one-pass consolidation..."
"$ROOT_DIR/.venv/bin/python" -m app.cli consolidate --push-telegram
echo "[OneLook] Done."
