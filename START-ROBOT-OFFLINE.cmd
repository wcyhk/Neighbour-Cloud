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
call :find_py312
if defined FOUND_PY goto make_venv

where py >nul 2>&1
if errorlevel 1 goto missing_py312

echo [Neighbour Offline Console] Python 3.12 runtime not registered. Running "py install 3.12" ...
py install 3.12
call :find_py312
if defined FOUND_PY goto make_venv

:missing_py312
echo [Neighbour Offline Console] Python 3.12 was not found.
echo Please install Python 3.12 (check "Add python.exe to PATH"):
echo   https://www.python.org/downloads/release/python-31210/
echo Or run in Command Prompt: py install 3.12
echo Then double-click START-ROBOT-OFFLINE.cmd again.
pause
exit /b 1

:make_venv
echo [Neighbour Offline Console] Creating .venv using "%FOUND_PY%" %FOUND_PY_ARG% ...
"%FOUND_PY%" %FOUND_PY_ARG% -m venv .venv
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
if errorlevel 0 if not errorlevel 1 goto already_running

echo [Neighbour Offline Console] Starting offline robot console (%CONSOLE_URL%) ...
"%PYTHON_BIN%" -m edge_hub.hardware_agent --open-browser
pause
exit /b 0

:already_running
echo [Neighbour Offline Console] Console is already running on 127.0.0.1:8000. Opening browser...
start "" "%CONSOLE_URL%"
exit /b 0

:find_py312
set "FOUND_PY="
set "FOUND_PY_ARG="
py -3.12 -c "import sys; raise SystemExit(0 if sys.version_info[:2]==(3,12) else 1)" >nul 2>&1
if errorlevel 0 if not errorlevel 1 (
  set "FOUND_PY=py"
  set "FOUND_PY_ARG=-3.12"
  goto :eof
)
call :check_exe "python"
if defined FOUND_PY goto :eof
if exist "%LocalAppData%\Programs\Python\Python312\python.exe" call :check_exe "%LocalAppData%\Programs\Python\Python312\python.exe"
if defined FOUND_PY goto :eof
if exist "%LocalAppData%\Python\pythoncore-3.12-64\python.exe" call :check_exe "%LocalAppData%\Python\pythoncore-3.12-64\python.exe"
if defined FOUND_PY goto :eof
if exist "%ProgramFiles%\Python312\python.exe" call :check_exe "%ProgramFiles%\Python312\python.exe"
goto :eof

:check_exe
"%~1" -c "import sys; raise SystemExit(0 if sys.version_info[:2]==(3,12) else 1)" >nul 2>&1
if errorlevel 0 if not errorlevel 1 (
  set "FOUND_PY=%~1"
  set "FOUND_PY_ARG="
)
goto :eof
