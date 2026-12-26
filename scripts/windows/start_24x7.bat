@echo off
cd /d "%~dp0\..\.."

if not exist ".venv\Scripts\python.exe" (
  echo [OneLook] Missing .venv. Run scripts\windows\setup.bat first.
  exit /b 1
)

if exist "%LOCALAPPDATA%\Programs\BeeperTexts\Beeper.exe" (
  tasklist /FI "IMAGENAME eq Beeper.exe" 2>nul | find /I "Beeper.exe" >nul || start "" "%LOCALAPPDATA%\Programs\BeeperTexts\Beeper.exe"
)

echo [OneLook] Starting 24/7 Windows host with sleep guard and scheduled batch syncs...
".venv\Scripts\python.exe" -m app.cli serve --host 127.0.0.1 --port 8000 --scheduled-sync
