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

echo ""
echo "[Optional] Install Google Antigravity SDK for Gemini AI Plus/Pro login?"
echo "Run manually if desired: \".venv/bin/python\" -m pip install google-antigravity"
echo ""
echo "[Secrets] Store Beeper Desktop API token in macOS Keychain (never in .env):"
echo "  .venv/bin/python -m app.cli_secrets --set onelook-beeper-token"
echo ""
echo "[Launch] Double-click scripts/mac/OneLook Consolidate.command or run:"
echo "  .venv/bin/python -m app.main --sync-on-start"
