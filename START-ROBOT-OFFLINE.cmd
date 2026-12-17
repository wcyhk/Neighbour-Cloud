@echo off
setlocal EnableExtensions
chcp 65001 >nul

cd /d "%~dp0"
set "PYTHON_BIN=.venv\Scripts\python.exe"
set "EP_PYTHON=.runtime\ep-sdk\venv\Scripts\python.exe"
set "EP_SOURCE=.runtime\ep-sdk\source\src\robomaster\robot.py"
set "CONSOLE_URL=http://127.0.0.1:8000/robots"

if exist "%PYTHON_BIN%" goto check_sdk

echo [Neighbour Offline Console] Looking for Python 3.12 to create .venv ...
py -3.12 -c "import sys; raise SystemExit(0 if sys.version_info[:2]==(3,12) else 1)" >nul 2>&1
if not errorlevel 1 goto venv_py312

python -c "import sys; raise SystemExit(0 if sys.version_info[:2]==(3,12) else 1)" >nul 2>&1
if not errorlevel 1 goto venv_python

echo [Neighbour Offline Console] Python 3.12 was not found.
echo Please install Python 3.12 (check "Add python.exe to PATH"):
echo   https://www.python.org/downloads/release/python-31210/
echo Then double-click START-ROBOT-OFFLINE.cmd again.
pause
exit /b 1

:venv_py312
py -3.12 -m venv .venv
goto install_venv_deps

:venv_python
python -m venv .venv
goto install_venv_deps

:install_venv_deps
if not exist "%PYTHON_BIN%" (
  echo [Neighbour Offline Console] Failed to create .venv.
  pause
  exit /b 1
)
echo [Neighbour Offline Console] Installing offline console packages (fastapi / uvicorn / pydantic)...
"%PYTHON_BIN%" -m pip install --upgrade pip
"%PYTHON_BIN%" -m pip install fastapi==0.141.1 uvicorn==0.52.4 pydantic==2.13.4
if errorlevel 1 (
  echo [Neighbour Offline Console] Package installation failed. Please check internet connection.
  pause
  exit /b 1
)

:check_sdk
if not exist "%EP_PYTHON%" goto prepare_sdk
if not exist "%EP_SOURCE%" goto prepare_sdk
goto check_port

:prepare_sdk
echo [Neighbour Offline Console] First-time setup: preparing isolated RoboMaster EP SDK ...
"%PYTHON_BIN%" tools\prepare_ep_offline.py --root .
if errorlevel 1 (
  echo [Neighbour Offline Console] Offline EP SDK setup failed. Please check internet connection.
  pause
  exit /b 1
)

:check_port
"%PYTHON_BIN%" -c "import socket,sys; s=socket.socket(); s.settimeout(0.5); rc=s.connect_ex(('127.0.0.1',8000)); s.close(); sys.exit(0 if rc==0 else 1)" >nul 2>&1
if errorlevel 1 goto start_server

echo [Neighbour Offline Console] Console is already running on 127.0.0.1:8000. Opening browser...
start "" "%CONSOLE_URL%"
exit /b 0

:start_server
echo [Neighbour Offline Console] Starting offline robot console (%CONSOLE_URL%) ...
"%PYTHON_BIN%" -m edge_hub.hardware_agent --open-browser
pause
exit /b 0
