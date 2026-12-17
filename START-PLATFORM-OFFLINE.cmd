@echo off
setlocal EnableExtensions
chcp 65001 >nul

cd /d "%~dp0"
set "PYTHON_BIN=.venv\Scripts\python.exe"
set "PLATFORM_URL=http://127.0.0.1:8080/"

if exist "%PYTHON_BIN%" goto check_deps

echo [Neighbour Offline Platform] Looking for Python 3.12 to create .venv ...
call :find_py312
if defined FOUND_PY goto make_venv

where py >nul 2>&1
if errorlevel 1 goto missing_py312

echo [Neighbour Offline Platform] Python 3.12 runtime not registered. Running "py install 3.12" ...
py install 3.12
call :find_py312
if defined FOUND_PY goto make_venv

:missing_py312
echo [Neighbour Offline Platform] Python 3.12 was not found.
echo Please install Python 3.12 (check "Add python.exe to PATH"):
echo   https://www.python.org/downloads/release/python-31210/
echo Or run in Command Prompt: py install 3.12
echo Then double-click START-PLATFORM-OFFLINE.cmd again.
pause
exit /b 1

:make_venv
echo [Neighbour Offline Platform] Creating .venv using "%FOUND_PY%" %FOUND_PY_ARG% ...
"%FOUND_PY%" %FOUND_PY_ARG% -m venv .venv
if not exist "%PYTHON_BIN%" (
  echo [Neighbour Offline Platform] Failed to create .venv.
  pause
  exit /b 1
)

:check_deps
"%PYTHON_BIN%" -c "import fastapi,uvicorn,pydantic,httpx,bm25s,numpy,PIL,jwt,cryptography,pywebpush" >nul 2>&1
if errorlevel 0 if not errorlevel 1 goto check_port

echo [Neighbour Offline Platform] Installing offline platform packages (one-time setup)...
"%PYTHON_BIN%" -m pip install --upgrade pip
"%PYTHON_BIN%" -m pip install fastapi==0.141.1 uvicorn==0.52.4 pydantic==2.13.4 httpx==0.28.1 bm25s==0.3.16 numpy==2.5.4 pillow==11.3.0 PyJWT==2.15.1 cryptography==50.0.2 pywebpush==2.5.0
if errorlevel 1 (
  echo [Neighbour Offline Platform] Package installation failed. Please check internet connection.
  pause
  exit /b 1
)

:check_port
"%PYTHON_BIN%" -c "import socket,sys; s=socket.socket(); s.settimeout(0.5); rc=s.connect_ex(('127.0.0.1',8080)); s.close(); sys.exit(0 if rc==0 else 1)" >nul 2>&1
if errorlevel 0 if not errorlevel 1 goto already_running

echo [Neighbour Offline Platform] Starting standalone offline platform (%PLATFORM_URL%) ...
"%PYTHON_BIN%" -m deploy.cloud.offline_app --open-browser
pause
exit /b 0

:already_running
echo [Neighbour Offline Platform] Platform is already running on 127.0.0.1:8080. Opening browser...
start "" "%PLATFORM_URL%"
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
