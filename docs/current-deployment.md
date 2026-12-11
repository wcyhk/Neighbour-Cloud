# 目前部署版本

此頁只列目前版本。過往部署及測試細節見 [歷史紀錄](../HISTORY.md)。

- 正式入口：[鄰伴智慧社區平台](https://neighbour-yuenhk-live.onrender.com/)（短網址入口：`https://wcy.hk/neighbour/`）
- 公開原始碼庫：[wcyhk/Neighbour-Cloud](https://github.com/wcyhk/Neighbour-Cloud)
- 最近程式部署：2026-12-11，`e473275e3054c5499b626985f1f89e07bd21fe3a`（`libsql-reconnect-20261211-barrier49`，Deploy `dep-dcdl6hu7bikc73eng620`，實例 `srv-dbii3qijnfac73cgabd0-xxh96`）
- 最近功能更新：
  - 公開 GitHub 原始碼庫（`wcyhk/Neighbour-Cloud`）與 `https://wcy.hk/neighbour/` 入口跳轉；
  - 自然情境動作與掌心朝向校準（`barrier46`）；
  - 修復桌面（`1280×800`）、窄屏 LED（`256×768`）及手機（`390×844`）提示欄與輸入框垂直裁切（`barrier47`，`frontend127` 970 項資產）；
  - 預設關閉自動開咪（`cloud_presentation` `revision 27`、`microphone_enabled: false`，頁面預設顯示「開始語音傾談」）、前端語音能量閘門與後端 Whisper 提示詞／幻覺變體過濾（`barrier47–48`）；
  - 修復長駐進程內 Turso Hrana 閒置 stream 過期引致的 `POST /api/v1/resident/chat` `503 storage_unavailable`：於 `deploy/cloud/libsql_connection.py` 及 `database_profile.py` 僅對交易外單條純 `SELECT` 作廢舊句柄後重連重試一次，寫入與交易內操作維持 fail-closed 不盲目重試並於下一請求重連恢復（`barrier49`）。
- 主機：Render Free、Singapore、單實例（`autoDeploy: no`）；資料：Turso Free。
- 本次說明文件更新不觸發 Render 重新部署，亦不更改任何線上運行程式或設定。

## 已核對甚麼？

- 完整 5 項隔離驗收門檻通過：885 項後端 pytest、154 項 Node 單元測試、Toxiproxy 故障模擬、Chromium／WebKit 雙瀏覽器回歸測試與 36 題廣東話離線 Promptfoo 評估（`source_unchanged_during_checks: true`），另加 `test_cloud_libsql_adapter.py`／`test_cloud_database_profile.py` 重連 TDD 單元測試全數通過。
- 線上正式 HTTPS 入口與 27 項核心／入口資產逐位元組核對通過；未授權及偽造 Bearer 存取維持 `401`。
- Turso 全 13 項雜湊（含 `cloud_presentation` `revision 27`、`microphone_enabled: false` 與 `MB842_count: 1`）審批前後完全一致，歷史用量配額沒有減少。
- `barrier49` 上線後於瀏覽器 `1280×800` 實測一般廣東話 FAQ（`「你好，請問垃圾分類有邊幾類？」`）：`POST /api/v1/resident/chat` 回傳 `200 OK` 並顯示 Gemma 完整廣東話回覆，預設保持「開始語音傾談」（`aria-pressed="false"`）及提示欄零裁切；測試時前端顯示「語音暫時未能完成朗讀，文字已保留」。

## 驗收與限制

- 用戶已確認廣東話對話、收音及朗讀、同一個案補充、查詢職員跟進、三分鐘交接，以及 Notebook 關機後手機使用，並告知 S1 系統端連接步驟無須重複進行。
- 實體 LED 面板實際亮度與閱讀距離、真人收音／播音與手機工作提示（Staff Push）實際送達，以及實地場地辨識／自主行車仍需按現場計劃驗收。
- 完整技術證據保存在本機私有執行目錄，沒有上載居民資料或憑證。部署與復原仍須先確定唯一正式寫入者停止，不以滾動部署代替核實；開發者參閱 [雲端部署文件](../deploy/cloud/README.zh-Hant.md)。
