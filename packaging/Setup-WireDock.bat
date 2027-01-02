@echo off
setlocal
rem One-time setup: create .venv with Python 3.12 and install dependencies.
cd /d "%~dp0"
where py >nul 2>nul
if %errorlevel%==0 (
  py -3.12 -m venv .venv
) else (
  python -m venv .venv
)
if not exist ".venv\Scripts\python.exe" (
  echo Could not create .venv. Please install Python 3.12 first:
  echo https://www.python.org/downloads/
  pause
  exit /b 1
)
".venv\Scripts\python.exe" -m pip install --upgrade pip
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if %errorlevel% neq 0 (
  echo Dependency installation failed. Check your network and try again.
  pause
  exit /b 1
)
echo Setup complete. You can now run Start-WireDock.bat.
pause
endlocal
