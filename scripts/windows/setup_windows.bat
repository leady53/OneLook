@echo off
setlocal enabledelayedexpansion
cd /d "%~dp0\..\.."

echo [OneLook] Setting up Windows virtual environment...
python -m venv .venv
if errorlevel 1 (
  echo [ERROR] Python 3.11+ was not found on PATH. Install Python from python.org first.
  pause
  exit /b 1
)

call .venv\Scripts\activate.bat
python -m pip install --upgrade pip
pip install -r requirements.txt

echo.
echo [Optional] Installing Google Antigravity SDK for Gemini AI Plus/Pro login...
pip install google-antigravity || echo [INFO] Skipped google-antigravity (install later with pip install google-antigravity)

echo.
echo [Next Steps]
echo 1. Store Beeper token securely in Windows Credential Manager:
echo    .venv\Scripts\python.exe -m app.cli_secrets --set onelook-beeper-token
echo 2. If migrating from MacBook, import your bundle:
echo    .venv\Scripts\python.exe scripts\migrate_bundle.py import migration_bundle_YYYYMMDD.zip
echo 3. Register 24/7 auto-start via PowerShell:
echo    powershell -ExecutionPolicy Bypass -File scripts\windows\register_startup_task.ps1
pause
