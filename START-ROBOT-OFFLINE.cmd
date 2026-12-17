@echo off
setlocal EnableExtensions
chcp 65001 >nul

set "SCRIPT_DIR=%~dp0"
if "%SCRIPT_DIR:~-1%"=="\" set "SCRIPT_DIR=%SCRIPT_DIR:~0,-1%"
set "ROOT=%SCRIPT_DIR%"
set "PYTHON_BIN=%ROOT%\.venv\Scripts\python.exe"
set "EP_PYTHON=%ROOT%\.runtime\ep-sdk\venv\Scripts\python.exe"
set "EP_SOURCE=%ROOT%\.runtime\ep-sdk\source\src\robomaster\robot.py"
set "CONSOLE_URL=http://127.0.0.1:8000/robots"

cd /d "%ROOT%"

if exist "%PYTHON_BIN%" goto check_sdk

echo [鄰伴線下機械人控制台] 正在尋找本機 Python 3.12 以建立 .venv ...
py -3.12 -c "import sys; raise SystemExit(0 if sys.version_info[:2]==(3,12) else 1)" >nul 2>&1
if not errorlevel 1 (
  py -3.12 -m venv "%ROOT%\.venv"
  goto install_venv_deps
)

python -c "import sys; raise SystemExit(0 if sys.version_info[:2]==(3,12) else 1)" >nul 2>&1
if not errorlevel 1 (
  python -m venv "%ROOT%\.venv"
  goto install_venv_deps
)

echo [鄰伴線下機械人控制台] 找不到 Python 3.12。
echo 請先安裝 Python 3.12（安裝時勾選 Add python.exe to PATH）：
echo   https://www.python.org/downloads/release/python-31210/
echo 完成後再次雙擊本檔案即可自動設定。
pause
exit /b 1

:install_venv_deps
if not exist "%PYTHON_BIN%" (
  echo [鄰伴線下機械人控制台] 建立 .venv 失敗。
  pause
  exit /b 1
)
echo [鄰伴線下機械人控制台] 正在安裝線下控制台所需套件（fastapi / uvicorn / pydantic）...
"%PYTHON_BIN%" -m pip install --upgrade pip
"%PYTHON_BIN%" -m pip install fastapi==0.141.1 uvicorn==0.52.4 pydantic==2.13.4
if errorlevel 1 (
  echo [鄰伴線下機械人控制台] 安裝套件失敗，請確認首次設定時網絡連線正常。
  pause
  exit /b 1
)

:check_sdk
if not exist "%EP_PYTHON%" goto prepare_sdk
if not exist "%EP_SOURCE%" goto prepare_sdk
goto check_port

:prepare_sdk
echo [鄰伴線下機械人控制台] 偵測到尚未準備隔離 EP SDK，正在首次設定...
"%PYTHON_BIN%" "%ROOT%\tools\prepare_ep_offline.py" --root "%ROOT%"
if errorlevel 1 (
  echo [鄰伴線下機械人控制台] 離線 EP SDK 設定失敗，請確認首次設定時網絡連線正常。
  pause
  exit /b 1
)

:check_port
powershell -NoProfile -Command "try{$c=New-Object System.Net.Sockets.TcpClient('127.0.0.1',8000);$c.Close();exit 0}catch{exit 1}" >nul 2>&1
if not errorlevel 1 (
  echo [鄰伴線下機械人控制台] 127.0.0.1:8000 已在運行中，正在開啟瀏覽器...
  start "" "%CONSOLE_URL%"
  exit /b 0
)

start "" /b cmd /c "powershell -NoProfile -Command \"for($i=0;$i -lt 40;$i++){try{$r=Invoke-WebRequest -UseBasicParsing -Uri 'http://127.0.0.1:8000/health' -TimeoutSec 1;if($r.StatusCode -eq 200){Start-Process '%CONSOLE_URL%';break}}catch{};Start-Sleep -Milliseconds 250}\""

echo [鄰伴線下機械人控制台] 啟動純線下控制台 (%CONSOLE_URL%) — 不會自動連線機器人，不寫入居民資料。
"%PYTHON_BIN%" -m uvicorn edge_hub.hardware_agent:create_offline_agent --factory --host 127.0.0.1 --port 8000 --no-access-log
pause
exit /b 0
