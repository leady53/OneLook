#!/usr/bin/env bash
set -euo pipefail

PLIST_PATH="$HOME/Library/LaunchAgents/com.onelook.assistant.plist"
GUI_DOMAIN="gui/$(id -u)"

if [ -f "$PLIST_PATH" ]; then
  launchctl bootout "$GUI_DOMAIN" "$PLIST_PATH" >/dev/null 2>&1 || launchctl unload "$PLIST_PATH" >/dev/null 2>&1 || true
  rm -f "$PLIST_PATH"
  echo "[OK] Unregistered macOS LaunchAgent ($PLIST_PATH)"
else
  echo "[INFO] No OneLook LaunchAgent found at $PLIST_PATH"
fi
