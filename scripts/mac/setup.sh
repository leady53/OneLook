#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT_DIR"

PYTHON_BIN="python3"
if command -v /opt/homebrew/bin/python3.13 >/dev/null 2>&1; then
  PYTHON_BIN="/opt/homebrew/bin/python3.13"
elif command -v /opt/homebrew/bin/python3 >/dev/null 2>&1; then
  PYTHON_BIN="/opt/homebrew/bin/python3"
fi

echo "[OneLook] Creating virtual environment with $PYTHON_BIN ..."
"$PYTHON_BIN" -m venv "$ROOT_DIR/.venv"
"$ROOT_DIR/.venv/bin/python" -m pip install --upgrade pip
"$ROOT_DIR/.venv/bin/python" -m pip install -r requirements.txt

echo "[OneLook] Attempting optional Google Antigravity SDK install..."
"$ROOT_DIR/.venv/bin/python" -m pip install google-antigravity >/dev/null 2>&1 || \
  echo "[INFO] Skipped google-antigravity (install later with: \".venv/bin/python\" -m pip install google-antigravity)"

echo ""
"$ROOT_DIR/.venv/bin/python" -m app.cli doctor || true
echo ""
echo "[Next Steps]"
echo "  Store Beeper token : \".venv/bin/python\" -m app.cli secrets --set onelook-beeper-token"
echo "  One-pass run       : bash scripts/mac/consolidate_once.command"
echo "  Interactive WebApp : bash scripts/mac/start_webapp.command"
echo "  24/7 Daemon        : bash scripts/mac/register_launchagent.sh"
