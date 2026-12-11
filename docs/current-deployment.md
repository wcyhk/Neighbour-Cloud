# 目前部署版本

此頁只列目前版本。過往部署及測試細節見 [歷史紀錄](../HISTORY.md)。

- 正式入口：[鄰伴智慧社區平台](https://neighbour-yuenhk-live.onrender.com/)（短網址入口：`https://wcy.hk/neighbour/`）
- 公開原始碼庫：[wcyhk/Neighbour-Cloud](https://github.com/wcyhk/Neighbour-Cloud)
- 最近程式部署：2026-12-11，`3c8f1f1ef4533ea8a9f37f23e98e224d2b3c1497`（`voice-asr-direct-ap-20261211-barrier51`，Deploy `dep-dcdqhq5g1s2s73f3dcqg`，實例 `srv-dbii3qijnfac73cgabd0-fwvf2`）
- 最近功能更新：
  - 公開 GitHub 原始碼庫（`wcyhk/Neighbour-Cloud`）與 `https://wcy.hk/neighbour/` 入口跳轉；
  - 自然情境動作與掌心朝向校準（`barrier46`）；
  - 修復桌面（`1280×800`）、窄屏 LED（`256×768`）及手機（`390×844`）提示欄與輸入框垂直裁切（`barrier47`，`frontend127` 970 項資產）；
  - 預設關閉自動開咪（`cloud_presentation` `revision 27`、`microphone_enabled: false`，頁面預設顯示「開始語音傾談」）、前端語音能量閘門與後端 Whisper 提示詞／幻覺變體過濾（`barrier47–48`）；
  - 修復長駐進程內 Turso Hrana 閒置 stream 過期引致的 `POST /api/v1/resident/chat` `503 storage_unavailable`（`barrier49`）；
  - 加入可攜式開機自動啟動 `START-ROBOT-CONSOLE.cmd`／`START-ROBOT-REMOTE.cmd`（寫入 Windows 開機最小化捷徑並打包至雲端）與 `/cloud/robot-assets/START-ROBOT-*.cmd` 附件下載，並於機械人控制台離線／`ERR_NGROK_3200`（轉譯為 HTTP `503 robot_bridge_offline`）時顯示下載與執行指引（`barrier50`）；
  - 修復首次點擊「開始語音傾談」1 秒內誤判為 `waiting` 並加入 12 秒 VAD 啟動寬限與自動 `resumeVAD`（`frontend128`，970 項資產）、微調軟聲能量閘門（`rms >= 0.0025`、`peak >= 0.010`）及 Whisper 短句過濾門檻（`0.85 / (0.72 & -1.2)`，保留全部幻覺過濾），並為本機控制台 `http://127.0.0.1:8000/robots` 新增比賽備用 **「直連 EP（192.168.2.1）」**（`conn_type='ap'`，雲端 `/cloud/robots` 頁面隱藏且遠端代理拒絕 `/direct-ap` 並阻擋寫入 `known_ep`）（`barrier51`）。
- 主機：Render Free、Singapore、單實例（`autoDeploy: no`）；資料：Turso Free。
- 本次說明文件更新不觸發 Render 重新部署，亦不更改任何線上運行程式或設定。

## 已核對甚麼？

- 完整 5 項隔離驗收門檻通過：887 項後端 pytest、155 項 Node 單元測試、Toxiproxy 故障模擬、Chromium／WebKit 雙瀏覽器回歸測試與 36 題廣東話離線 Promptfoo 評估（`source_unchanged_during_checks: true`），另加 53 項 `ep_runtime.console_tests` 單元測試通過。
- 線上正式 HTTPS 入口與 32 項核心／入口／機械人控制資產（含 `frontend128` 入口資產、隱藏 `directApBox` 之 `/cloud/robots` 及 `/cloud/robot-assets/START-ROBOT-CONSOLE.cmd` 2,322 位元組、`START-ROBOT-REMOTE.cmd` 3,204 位元組 `Content-Disposition: attachment`）逐位元組核對通過；未授權及偽造 Bearer 存取維持 `401`。
- Turso 全 13 項雜湊（含 `cloud_presentation` `revision 27`、`microphone_enabled: false` 與 `MB842_count: 1`）審批前後完全一致，歷史用量配額沒有減少。

## 驗收與限制

- 用戶已確認廣東話對話、收音及朗讀、同一個案補充、查詢職員跟進、三分鐘交接，以及 Notebook 關機後手機使用，並告知 S1 系統端連接步驟無須重複進行。
- 實體 LED 面板實際亮度與閱讀距離、真人收音／播音與手機工作提示（Staff Push）實際送達，以及實地場地辨識／自主行車仍需按現場計劃驗收。
- 完整技術證據保存在本機私有執行目錄，沒有上載居民資料或憑證。部署與復原仍須先確定唯一正式寫入者停止，不以滾動部署代替核實；開發者參閱 [雲端部署文件](../deploy/cloud/README.zh-Hant.md)。
