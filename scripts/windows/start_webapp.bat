@echo off
cd /d "%~dp0\..\.."

if not exist ".venv\Scripts\python.exe" (
  call scripts\windows\setup.bat
)

start "" "http://127.0.0.1:8000"
echo [OneLook] Starting interactive WebApp on http://127.0.0.1:8000 ...
".venv\Scripts\python.exe" -m app.cli serve --host 127.0.0.1 --port 8000 --sync-on-start
