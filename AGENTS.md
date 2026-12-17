# 鄰伴智慧社區平台（Neighbour-Cloud）維護指南

本文件為 `wcyhk/Neighbour-Cloud` 的專案專屬維護與操作規範。所有後續修改、測試、發版與除錯均須嚴格遵守。

---

## 1. 專案定位與架構速查

- **線上正式入口**：`https://neighbour-yuenhk-live.onrender.com/`（短網址跳轉：`https://wcy.hk/neighbour/`）
- **核心技術棧**：Python `>=3.12,<3.13`（FastAPI / Uvicorn / libsql）＋ Vue / TypeScript / Node.js（`pnpm@10.33.0`）

| 目錄 | 職責 |
| --- | --- |
| `deploy/cloud/` | 雲端後端 API（`http_app.py`、`staff_api.py`、`rollout.py`）、Turso 連線、90 日保存與加密備份、機械人遠端代理（`robot_proxy.py`）、網頁殼層（`web/`）及獨立依賴 `requirements.txt` / `constraints.txt` |
| `cloud_frontend/` | 經 `tools/cloud_frontend_assets.py` 封裝後的靜態前端資產與 `CLOUD-ASSETS.json`（970 項資產，含 `resident.html` 與兩款官方 VRM） |
| `airi_overlay/` | 基於 AIRI 的數字人覆寫層（VRM/Live2D 動作、LED 直屏與歡迎模式、免費骨架執行期 `free-skeletal-runtime/`、模型清單 `cloud-model-gallery.json`） |
| `airi_bridge/` | `pnpm` workspace 子套件，負責事件通道、遊標日誌、Edge Hub 連線與語音輪次橋接 |
| `edge_hub/` | 邊緣中樞模組（廣東話路由與多輪對話閘道、Cloudflare Gemma、Azure 曉曼語音、標記定位、EP 車隊與巡查排程） |
| `ep_runtime/` | RoboMaster EP 實機遙控工作階段、安全紅外線警示與握手控制 |
| `local_audio_gateway/` | 本機語音閘道（STT 可用性、發音與串流） |
| `contracts/` | `command.schema.json` 與 `event.schema.json` |
| `tools/` & `tests/` | 隔離驗收門檻（`tools/acceptance_gate.py`）、資產封裝及 Python / Node / Playwright 測試集 |
| `docs/` | 平台介紹、最新部署狀態（`docs/current-deployment.md`）與過往設計文件 |

---

## 2. 嚴格維運紅線（禁止違反）

1. **單寫入者與自動部署狀態**：
   - 正式主機為 **Render Free（Singapore、單實例）**，資料庫為 **Turso Free**。
   - **2026-12-17 起經用戶明確授權改為 `autoDeploy: yes`**：每次推送至 `main`（含文件提交）均會觸發 Render 自動重部署；單寫入者交接保護仍須遵守，避免並發寫入。
   - 舊服務 `neighbour-yuenhk.onrender.com`（`srv-dbi41m2fngtc73c82fq0`）必須保持永久暫停（`autoDeploy: no`），嚴禁同時啟動兩個正式寫入者。
2. **Barrier 停寫交接協議（`deploy/cloud/rollout.py`）**：
   - 目前鎖定：`SERVICE = 'srv-dbii3qijnfac73cgabd0'`、`RELEASE = 'friendly-resident-motion-20261217-barrier66'`。
   - 每次正式程式發版若遞增 `RELEASE`（更新 `barrier<N>`），必須核實舊寫入者實例已真正停止、透過 Turso `cloud_release_probes` 寫入經 HMAC 簽署的 `rollout-approved` 收據；**嚴禁以滾動部署取代遞增 barrier 時的停寫核實**。
3. **免費方案與零自動付費**：
   - Render、Turso、Cloudflare（Gemma / Whisper）、Azure（曉曼 F0）、Tavily 一律使用免費方案，禁止啟用自動充值或付費升級。
   - `.github/workflows/acceptance.yml` 維持手動 `workflow_dispatch` 且受限於 `NEIGHBOUR_CI_FREE_ONLY` 閘門，勿擅自恢復 push/PR 自動 CI。
4. **機密與資料隔離**：
   - 居民個案、巡查相片、API 金鑰、Turso 憑證與管理口令嚴禁寫入 Git 倉庫；`.runtime/`、`.env*`、`*.dpapi`、`*.sqlite*`、`*.db`、`*.key`、`*.pem` 須維持在 `.gitignore` 之外。
   - 隔離測試與檢查絕不可寫入正式資料庫或呼叫真實付費／模型供應商或操作實機 EP。
5. **第三方素材授權尊重**：
   - 圖庫模型（101 款 Live2D + 215 款 VRM）與第三方套件各自保留原授權（詳見 `ACKNOWLEDGEMENTS.md`、`deploy/cloud/THIRD-PARTY.md`），不得當作無限制素材包重授權。

---

## 3. 本機開發與隔離驗收（macOS Apple Silicon 實況）

### 3.1 工具鏈位置
- **Python 3.12 虛擬環境**：`.venv/bin/python`（與 `pyproject.toml` 一致，勿用 macOS 系統預設 Python 3.9）
- **pnpm**：透過 `corepack pnpm`（版本 `10.33.0`）
- **隔離驗收 Node 套件**：`.experiments/optimization-lab-20261029/node/node_modules`（含 `@playwright/test@1.64.1`、`promptfoo@0.125.1`、`typescript@5.9.3`、`three@0.184.0`）
  - 執行測試時須顯式覆寫 `NODE_PATH="$(pwd)/.experiments/optimization-lab-20261029/node/node_modules"`，避免被宿主環境預設 `NODE_PATH` 覆蓋。
- **測試輸出路徑**：一律輸出至 `.runtime/acceptance-results`（已被 `.gitignore` 忽略），避免在根目錄產生未追蹤檔案。

### 3.2 接手盤點到的公開庫與跨平台已知差異
1. **缺少 `tools/s1_offline_kit.py`**：公開庫未包含此檔，導致 `tests/test_s1_free_paths.py` 在 pytest collection 階段報 `ModuleNotFoundError`。
2. **缺少 `.vendor/airi` 與舊版 `docs/archive`**：公開庫不含 `.vendor/airi/` 及 `docs/archive/ui-2026-10-26/admin-legacy.html`，導致根目錄 `pnpm install`（`airi_bridge` link 依賴）、`tests/test_cloud_free_skeletal_wiring.py`（3 項）、部分引用 `.vendor/airi` TypeScript / `@pixiv/three-vrm` 的 Node 測試（13 項）與 `tests/admin-request.test.cjs`（1 項）無法在無外部 vendor 目錄時直接通過。
3. **Playwright 跨平台狀態**：全倉庫 26 份 `.browser.cjs` 測試已全面改用 `process.platform === 'win32'` 判斷（僅在 Windows 指向 Chrome 路徑，macOS/Linux 使用 Playwright 內建瀏覽器）；`tests/acceptance/workbench-mobile.browser.cjs` 全部 15 份驗收腳本與 `tests/resident-notice-input-clip.browser.cjs` 均可直接於本機執行。
4. **Toxiproxy 架構限制**：`tools/toxiproxy_acceptance.py` 僅支援 `amd64`/`x86_64`，在 Apple Silicon（`arm64`）本機執行 `acceptance_gate.py` 時不可帶 `--network-faults`。

### 3.3 常用檢查指令
```bash
# 1. Ruff 靜態檢查
.venv/bin/ruff check deploy/cloud tools

# 2. 驗證前端資產 Manifest 與全部檔案 SHA256
.venv/bin/python -c "from pathlib import Path; from deploy.cloud.web_assets import CloudWebAssets; a=CloudWebAssets(Path('cloud_frontend')); print(len(a.files), a.resident is not None)"

# 3. 隔離後端測試（排除公開庫缺檔之 test_s1_free_paths.py 與缺 .vendor/airi 之 test_cloud_free_skeletal_wiring.py）
.venv/bin/python -m pytest tests/test_cloud_http_app.py tests/test_cloud_rollout.py -q

# 4. 完整跨平台 Playwright 驗收測試（含 15 份行動／LED／工作台回歸，須指定隔離 NODE_PATH）
NODE_PATH="$(pwd)/.experiments/optimization-lab-20261029/node/node_modules" node tests/acceptance/workbench-mobile.browser.cjs

# 5. Promptfoo 廣東話離線評估
NODE_PATH="$(pwd)/.experiments/optimization-lab-20261029/node/node_modules" \
PROMPTFOO_DISABLE_TELEMETRY=1 PROMPTFOO_PYTHON="$(pwd)/.venv/bin/python" \
node .experiments/optimization-lab-20261029/node/node_modules/promptfoo/dist/src/main.js eval \
  --config tools/evaluation/promptfooconfig.json --no-cache --no-table --output .runtime/acceptance-results/promptfoo.json
```

---

## 4. 發版與日常維護交接清單

1. **程式變動前**：確認需求範圍，並先在隔離環境驗證（不碰正式資料與外部額度）。
2. **程式發版時**：
   - 更新 `deploy/cloud/rollout.py` 的 `RELEASE`（遞增 `barrier<N>`）。
   - 完成隔離驗收與 `tools/check_release_gate.py` 檢核。
   - 先確認舊正式寫入者實例停止，再經 Render 部署新版並寫入 Turso `rollout-approved` 簽署收據。
3. **發版後核對**：
   - 唯讀驗證 `https://neighbour-yuenhk-live.onrender.com/health` 回傳 `public_ready: true`，並逐位元組比對公開靜態資產 SHA256。
   - 確認未授權 API 呼叫維持回傳 `401`。
   - 更新 `docs/current-deployment.md`（記錄新 commit SHA、Deploy ID、實例與驗證範圍；啟用 `autoDeploy: yes` 後 `push main` 會觸發自動部署）。
