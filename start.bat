@echo off
chcp 65001 >nul
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo [ReelPorter] Python virtual environment not found.
  echo Run: python -m venv .venv
  echo Then: .venv\Scripts\python.exe -m pip install -r requirements.txt
  pause
  exit /b 1
)
if exist "tools\N_m3u8DL-RE.exe" set "PATH=%~dp0tools;%PATH%"
".venv\Scripts\python.exe" app.py --port 8765
if errorlevel 1 pause
