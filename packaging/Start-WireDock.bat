@echo off
setlocal
rem WireDock launcher. WIREDOCK_ROOT tells the UI where .venv and src\ live.
set "WIREDOCK_ROOT=%~dp0"
if not exist "%WIREDOCK_ROOT%.venv\Scripts\python.exe" (
  echo WireDock is not set up yet.
  echo Please run Setup-WireDock.bat first ^(one time only^), then start again.
  pause
  exit /b 1
)
start "" "%WIREDOCK_ROOT%WireDock.Ui.exe"
endlocal
