@echo off
setlocal enabledelayedexpansion
cd /d "%~dp0\..\.."

echo [OneLook] Setting up Windows virtual environment...
python -m venv ".venv"
if errorlevel 1 (
  echo [ERROR] Python 3.11+ was not found on PATH. Install Python from python.org or uv first.
  pause
  exit /b 1
)

".venv\Scripts\python.exe" -m pip install --upgrade pip
".venv\Scripts\python.exe" -m pip install -r requirements.txt

where agy >nul 2>&1
if %errorlevel%==0 (
  echo [OneLook] Found Antigravity CLI ^(agy^) — headless subscription triage is available.
) else (
  echo [INFO] Antigravity CLI ^(agy^) not found on PATH. You can still run subscription consolidation directly from Antigravity Desktop / Antigravity Remote.
)

echo.
".venv\Scripts\python.exe" -m app.cli doctor
echo.
echo [Next Steps]
echo   Store Beeper token : ".venv\Scripts\python.exe" -m app.cli secrets --set onelook-beeper-token
echo   Antigravity Remote : Ask Antigravity on iPhone to consolidate OneLook chats
echo   One-pass run       : scripts\windows\consolidate_once.bat
echo   Interactive WebApp : scripts\windows\start_webapp.bat
echo   24/7 Service       : powershell -ExecutionPolicy Bypass -File scripts\windows\register_startup_task.ps1
pause
