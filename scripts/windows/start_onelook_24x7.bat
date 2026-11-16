@echo off
cd /d "%~dp0\..\.."

if not exist ".venv\Scripts\python.exe" (
  echo [OneLook] Missing .venv. Run scripts\windows\setup_windows.bat first.
  exit /b 1
)

echo [OneLook] Starting 24/7 Windows host with quota-safe scheduled batch syncs...
.venv\Scripts\python.exe -m app.main --host 127.0.0.1 --port 8000 --scheduled-sync
