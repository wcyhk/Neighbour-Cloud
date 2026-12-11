@echo off
setlocal EnableExtensions
chcp 65001 >nul

set "NO_AUTOSTART=0"
set "REGISTER_ONLY=0"
:parse_args
if "%~1"=="" goto after_args
if /I "%~1"=="--no-autostart" set "NO_AUTOSTART=1"
if /I "%~1"=="--register-only" set "REGISTER_ONLY=1"
shift
goto parse_args
:after_args

set "SCRIPT_DIR=%~dp0"
if "%SCRIPT_DIR:~-1%"=="\" set "SCRIPT_DIR=%SCRIPT_DIR:~0,-1%"

set "ROOT="
if exist "%SCRIPT_DIR%\.venv\Scripts\python.exe" (
  set "ROOT=%SCRIPT_DIR%"
) else if exist "%USERPROFILE%\Projects\AIRI-Project\.venv\Scripts\python.exe" (
  set "ROOT=%USERPROFILE%\Projects\AIRI-Project"
) else if exist "%USERPROFILE%\Desktop\AIRI-Project\.venv\Scripts\python.exe" (
  set "ROOT=%USERPROFILE%\Desktop\AIRI-Project"
)

if not defined ROOT (
  echo [鄰伴遠端通道] 找不到含 .venv\Scripts\python.exe 的 AIRI-Project 資料夾。
  echo 若這是全新電腦，請先從 https://github.com/wcyhk/Neighbour-Cloud 下載專題並建立 .venv，再把此檔放回 AIRI-Project 根目錄執行。
  if "%REGISTER_ONLY%"=="0" pause
  exit /b 1
)

if "%NO_AUTOSTART%"=="0" call :register_autostart
if "%REGISTER_ONLY%"=="1" exit /b 0

set "NGROK_EXE=%LOCALAPPDATA%\Microsoft\WindowsApps\ngrok.exe"
if not exist "%NGROK_EXE%" (
  echo [鄰伴遠端通道] 未找到 Microsoft Store 版 ngrok：%NGROK_EXE%
  echo 請先從 Microsoft Store 安裝 ngrok。
  pause
  exit /b 1
)

set "REMOTE_READY=%LOCALAPPDATA%\ZhiweiJianbing\remote-access\READY.json"
if not exist "%REMOTE_READY%" (
  echo [鄰伴遠端通道] 尚未完成本機一次 ngrok token 設定：%REMOTE_READY%
  echo 請先啟動 python -m uvicorn edge_hub.remote_access_setup:from_environment --factory --host 127.0.0.1 --port 8002 完成設定。
  pause
  exit /b 1
)

powershell -NoProfile -Command "try{$c=New-Object System.Net.Sockets.TcpClient('127.0.0.1',8001);$c.Close();exit 0}catch{exit 1}" >nul 2>&1
if not errorlevel 1 (
  echo [鄰伴遠端通道] 127.0.0.1:8001 遠端網關已在運行中，無須重複啟動。
  exit /b 0
)

echo [鄰伴遠端通道] 等待現場控制台 (127.0.0.1:8000) 就緒…
powershell -NoProfile -Command "for($i=0;$i -lt 30;$i++){try{$c=New-Object System.Net.Sockets.TcpClient('127.0.0.1',8000);$c.Close();exit 0}catch{Start-Sleep -Seconds 1}};exit 1" >nul 2>&1

cd /d "%ROOT%"
echo Keep the hardware-only console running first. The platform management login protects robot control.
"%ROOT%\.venv\Scripts\python.exe" -m edge_hub.remote_access_runner --hardware-only --ngrok "%NGROK_EXE%"
pause
exit /b 0

:register_autostart
set "AIRI_TARGET_CMD=%~f0"
if exist "%ROOT%\START-ROBOT-REMOTE.cmd" set "AIRI_TARGET_CMD=%ROOT%\START-ROBOT-REMOTE.cmd"
set "AIRI_STARTUP_LNK=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\Neighbour-Robot-Remote.lnk"
set "AIRI_ROOT=%ROOT%"
powershell -NoProfile -ExecutionPolicy Bypass -Command "$s=(New-Object -ComObject WScript.Shell).CreateShortcut($env:AIRI_STARTUP_LNK); $s.TargetPath=$env:AIRI_TARGET_CMD; $s.WorkingDirectory=$env:AIRI_ROOT; $s.WindowStyle=7; $s.Save()"
if exist "%AIRI_STARTUP_LNK%" echo [鄰伴遠端通道] 已設定開機自動啟動：%AIRI_STARTUP_LNK%
goto :eof
