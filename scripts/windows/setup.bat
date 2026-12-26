@echo off
setlocal enabledelayedexpansion
cd /d "%~dp0\..\.."

echo [OneLook] Setting up Windows virtual environment...
where uv >nul 2>&1
if %errorlevel%==0 (
  echo [OneLook] Using uv to create .venv and install dependencies...
  uv venv --python 3.13 ".venv" || uv venv ".venv"
  if not exist ".venv\Scripts\python.exe" goto :fallback_py
  uv pip install --python ".venv\Scripts\python.exe" -r requirements.txt
  if errorlevel 1 goto :pip_failed
  goto :post_install
)

:fallback_py
where py >nul 2>&1
if %errorlevel%==0 (
  py -3 -m venv ".venv"
)
if not exist ".venv\Scripts\python.exe" (
  python -m venv ".venv"
)
if not exist ".venv\Scripts\python.exe" (
  echo [ERROR] Python 3.11+ was not found on PATH. Install Python from python.org or uv first.
  pause
  exit /b 1
)

".venv\Scripts\python.exe" -m pip install --upgrade pip
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 goto :pip_failed

:post_install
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
exit /b 0

:pip_failed
echo [ERROR] Dependency installation failed.
pause
exit /b 1
