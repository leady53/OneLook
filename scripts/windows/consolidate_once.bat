@echo off
setlocal
cd /d "%~dp0\..\.."

if not exist ".venv\Scripts\python.exe" (
  call scripts\windows\setup.bat
)

echo [OneLook] Running headless one-pass consolidation...
".venv\Scripts\python.exe" -m app.cli consolidate --push-telegram
set EXIT_CODE=%errorlevel%
echo [OneLook] Done.
if /I not "%~1"=="--no-pause" (
  if /I not "%ONELOOK_NO_PAUSE%"=="1" pause
)
exit /b %EXIT_CODE%
