#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
PYTHON_BIN="$ROOT/.venv/bin/python"
EP_PYTHON="$ROOT/.runtime/ep-sdk/venv/bin/python"
EP_SOURCE="$ROOT/.runtime/ep-sdk/source/src/robomaster/robot.py"
CONSOLE_URL="http://127.0.0.1:8000/robots"

cd "$ROOT"

if [ ! -x "$PYTHON_BIN" ]; then
  PY312="$(command -v python3.12 || true)"
  if [ -z "$PY312" ] && [ -x "$HOME/.local/bin/python3.12" ]; then
    PY312="$HOME/.local/bin/python3.12"
  fi
  if [ -z "$PY312" ]; then
    echo "[鄰伴線下機械人控制台] 找不到 Python 3.12。"
    echo "請先安裝 Python 3.12 後再執行本檔案。"
    read -r -p "按 Enter 鍵結束..."
    exit 1
  fi
  echo "[鄰伴線下機械人控制台] 正在建立 .venv 並安裝線下控制台所需套件..."
  "$PY312" -m venv "$ROOT/.venv"
  "$PYTHON_BIN" -m pip install --upgrade pip
  "$PYTHON_BIN" -m pip install fastapi==0.141.1 uvicorn==0.52.4 pydantic==2.13.4
fi

if [ ! -x "$EP_PYTHON" ] || [ ! -f "$EP_SOURCE" ]; then
  echo "[鄰伴線下機械人控制台] 偵測到尚未準備隔離 EP SDK，正在首次設定..."
  "$PYTHON_BIN" "$ROOT/tools/prepare_ep_offline.py" --root "$ROOT"
fi

if "$PYTHON_BIN" -c "import socket, sys; s=socket.socket(); s.settimeout(0.5); sys.exit(0 if s.connect_ex(('127.0.0.1', 8000)) == 0 else 1)"; then
  echo "[鄰伴線下機械人控制台] 127.0.0.1:8000 已在運行中，正在開啟瀏覽器..."
  open "$CONSOLE_URL"
  exit 0
fi

(
  for _ in $(seq 1 40); do
    if "$PYTHON_BIN" -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=1)" >/dev/null 2>&1; then
      open "$CONSOLE_URL"
      exit 0
    fi
    sleep 0.25
  done
) &

echo "[鄰伴線下機械人控制台] 啟動純線下控制台 ($CONSOLE_URL) — 不會自動連線機器人，不寫入居民資料。"
exec "$PYTHON_BIN" -m uvicorn edge_hub.hardware_agent:create_offline_agent --factory --host 127.0.0.1 --port 8000 --no-access-log
