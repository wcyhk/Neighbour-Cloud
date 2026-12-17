#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
PYTHON_BIN="$ROOT/.venv/bin/python"
PLATFORM_URL="http://127.0.0.1:8080/"

cd "$ROOT"

if [ ! -x "$PYTHON_BIN" ]; then
  PY312="$(command -v python3.12 || true)"
  if [ -z "$PY312" ] && [ -x "$HOME/.local/bin/python3.12" ]; then
    PY312="$HOME/.local/bin/python3.12"
  fi
  if [ -z "$PY312" ]; then
    echo "[鄰伴離線平台] 找不到 Python 3.12，請先安裝後再執行。"
    read -r -p "按 Enter 鍵結束..."
    exit 1
  fi
  "$PY312" -m venv "$ROOT/.venv"
fi

if ! "$PYTHON_BIN" -c "import fastapi,uvicorn,pydantic,httpx,bm25s,numpy,PIL,jwt,cryptography,pywebpush" >/dev/null 2>&1; then
  echo "[鄰伴離線平台] 正在安裝首次執行所需套件..."
  "$PYTHON_BIN" -m pip install --upgrade pip
  "$PYTHON_BIN" -m pip install fastapi==0.141.1 uvicorn==0.52.4 pydantic==2.13.4 httpx==0.28.1 bm25s==0.3.16 numpy==2.5.4 pillow==11.3.0 PyJWT==2.15.1 cryptography==50.0.2 pywebpush==2.5.0
fi

if "$PYTHON_BIN" -c "import socket, sys; s=socket.socket(); s.settimeout(0.5); rc=s.connect_ex(('127.0.0.1', 8080)); s.close(); sys.exit(0 if rc == 0 else 1)"; then
  echo "[鄰伴離線平台] 127.0.0.1:8080 已在運行中，正在開啟瀏覽器..."
  open "$PLATFORM_URL"
  exit 0
fi

exec "$PYTHON_BIN" -m deploy.cloud.offline_app --open-browser
