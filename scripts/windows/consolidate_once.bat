@echo off
cd /d "%~dp0\..\.."

if not exist ".venv\Scripts\python.exe" (
  call scripts\windows\setup.bat
)

echo [OneLook] Running headless one-pass consolidation...
".venv\Scripts\python.exe" -m app.cli consolidate --push-telegram
echo [OneLook] Done.
pause
