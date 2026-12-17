# 目前部署版本

此頁只列目前版本。過往部署及測試細節見 [歷史紀錄](../HISTORY.md)。

- 正式入口：[鄰伴智慧社區平台](https://neighbour-yuenhk-live.onrender.com/)（短網址入口：`https://wcy.hk/neighbour/`）
- 公開原始碼庫：[wcyhk/Neighbour-Cloud](https://github.com/wcyhk/Neighbour-Cloud)
- 最近程式部署：2026-12-17，`3a195043e9614299876f25b7b6e21ad52a0cac21`（`installer-cooldown-20261217-barrier65`，Deploy `dep-dchut1qvcj2c738totkg`，實例 `srv-dbii3qijnfac73cgabd0-s94ps`）
- 最近功能更新：
  - 公開 GitHub 原始碼庫（`wcyhk/Neighbour-Cloud`）與 `https://wcy.hk/neighbour/` 入口跳轉；
  - 自然情境動作與掌心朝向校準（`barrier46`）；
  - 修復桌面（`1280×800`）、窄屏 LED（`256×768`）及手機（`390×844`）提示欄與輸入框垂直裁切（`barrier47`，`frontend127` 970 項資產）；
  - 預設關閉自動開咪（`cloud_presentation` `revision 27`、`microphone_enabled: false`，頁面預設顯示「開始語音傾談」）、前端語音能量閘門與後端 Whisper 提示詞／幻覺變體過濾（`barrier47–48`）；
  - 修復長駐進程內 Turso Hrana 閒置 stream 過期引致的 `POST /api/v1/resident/chat` `503 storage_unavailable`（`barrier49`）；
  - 加入可攜式開機自動啟動 `START-ROBOT-CONSOLE.cmd`／`START-ROBOT-REMOTE.cmd`（寫入 Windows 開機最小化捷徑並打包至雲端）與 `/cloud/robot-assets/START-ROBOT-*.cmd` 附件下載，並於機械人控制台離線／`ERR_NGROK_3200`（轉譯為 HTTP `503 robot_bridge_offline`）時顯示下載與執行指引（`barrier50`）；
  - 修復首次點擊「開始語音傾談」1 秒內誤判為 `waiting` 並加入 VAD 啟動寬限與自動 `resumeVAD`（`frontend128`，970 項資產）、微調軟聲能量閘門（`rms >= 0.0025`、`peak >= 0.010`）及 Whisper 短句過濾門檻（`0.85 / (0.72 & -1.2)`，保留全部幻覺過濾），並加入熱點直連 EP（`192.168.2.1`／`ap` 模式）（`barrier51`）；
  - 補全 **iPhone / iPad Safari 語音輸入與輸出支援**（為 `/assets/onnx-3.8.1/` 與 AudioWorklet JS 加入 `'wasm-unsafe-eval'`＋`blob:` CSP 及 `public, max-age=3600` 快取、點擊同步解鎖 `AudioContext` 與 `navigator.audioSession`、`ResidentPcm.resume()` 2.5 秒逾時保護、點擊即時預啟動 VAD `AudioContext` 並將 `48 kHz`/`44.1 kHz` 自動重採樣至 `16 kHz`，`frontend129` 970 項資產），並開放正式版管理工作台 `/cloud/robots` 直接顯示 **「直接連線 EP（熱點直連 192.168.2.1）」** 與經 `deploy/cloud/robot_proxy.py` 轉發至本機控制台（`barrier52`）；
  - 更新載入畫面與「認識鄰伴」九大協助子功能狀態（`barrier53`）：將已檢收的 **赫淮斯托斯（HEPHAESTUS／機械工坊）** 轉為 **「已就緒」**（控制台與熱點直連遙控已就緒、仍須現場手動連機），並將 **波塞頓（POSEIDON）**、**得墨忒耳（DEMETER）**、**埃涅特（AETHER）** 與 **阿耳忒彌斯（ARTEMIS）** 統一標示為 **「規劃中」**（共 5 項已就緒＋4 項規劃中）；
  - 升級 EP 遙控駕駛介面為 **機甲大師電腦版全螢幕戰術 HUD（`barrier54`）**：點擊「開啟遙控」／「分割監看」自動進入全螢幕（維持滿版即時影像＋透明疊層 HUD）、滑鼠移至螢幕四邊（外圍 22%）可連續轉動雲台（回中央死區／移離即停，並於 `ep_runtime/console_session.py` 回傳即時 `gimbal_angles`）、實體鍵盤排列 `W/A/S/D`＋方向鍵移動、`Q/E` 左右轉向、`G` 切換自由雲台／跟隨、`1-4` 切換速度檔位、`F`／「按住發射激光」觸發安全紅外線激光（僅 `/infrared-warning`＋綠燈＋警告音，放開即停、絕不發射水晶彈），以及 `Space` 緊急停止；
  - 新增 **LED 直屏拉伸補償模式（`barrier55`）**：針對只能對直立 LED 屏輸出標準橫向 HDMI 畫面（如 `1920×1080`）並被控制器橫向壓扁的電腦，於頁頂加入 **「LED 直屏」** 切換掣及 `?led=1`（或自訂比例 `?led=256x768`／`?led=2:5`，以 `?led=0` 或「退出 LED 直屏」關閉並儲存至 `localStorage`），在瀏覽器內以精確直立 LED 比例排版並作橫向 `scaleX` 補償，無須重編前端即可恢復 1:1 正常人物比例與 LED 大字介面（同時保留一般桌面、手機與原生直屏不變）；
  - 新增 **LED 直屏吉祥物左右不停打招呼揮手模式（`barrier56`／`frontend130` 970 項資產）**：當數字人處於直立或拉伸 LED 直屏展示模式待機時，自動持續左右手交替（每邊 3.4 秒揮手＋0.3 秒平滑換手，7.4 秒完整循環）並同步轉頭轉身面向左右兩側招呼經過訪客；聆聽、對話及關懷安撫期間即時維持平穩聆聽／關懷姿態，鏡頭偵測到正前方視線時頭軸自動居中回望，結束待機即恢復招手。一般桌面、手機、平板及管理預覽維持原本安靜待機；
  - 升級 **LED 直屏展覽歡迎模式（`barrier57–58`／沿用 `frontend131` 970 項資產）**：在 LED 直屏及 `?led=1` 拉伸模式待機招呼期間自動加入微笑與眨眼／輕眨表情變化（VRM 與 Live2D 同步支援，關懷／對話結束時完整清零還原）；將鏡頭與投影改為完整全身取景（由頭至鞋尖與揮手手臂完整入鏡）；並隱藏居民對話框與模型註記，改為在數字人上層中下方（`z-index: 5`、`margin-bottom: 15dvh`、`max-height: 28%` 半透明毛玻璃卡片）顯示放大字體之「歡迎試用」（`clamp(20px,8.6vw,60px)`）、「掃碼體驗鄰伴」（`clamp(16px,7.6vw,50px)`，加粗至 `800`）與 `https://wcy.hk/neighbour/` 網址（`clamp(14px,5.8vw,38px)`，字重 `700`）及 SVG QR Code（一般桌面、手機 `390×844`、平板與管理工作台維持不變）；
  - 修復 **LED 直屏 3D（VRM）數字人定時／重載後自動縮小問題（`barrier59`／`frontend132` 970 項資產）**：改用不受骨架姿勢影響的靜態 `geometry.boundingBox`、略過 `VRMC_springBone_collider` 與隱藏網格，並在直屏展示模式下依軀幹骨骼將水平取景寬度上限約束為身高 `0.36` 倍（避免於 `VRMModel` 重載或每小時刷新時快取到雙手平舉的 T-pose 寬度 `1.373m` 而將人物壓縮至畫面三分之一）；另以模組級 `WeakMap` 記錄及還原未接管前的 `camera.view` 並防護無效視口與 `aspect`，杜絕視圖重掛時 `setViewOffset` 雙重疊加縮小（實測兩款官方 VRM 模型無論 T-pose 或垂手皆穩定維持完整比例）；
  - 升級 **LED 直屏數字人放大與上方歡迎 QR 卡片版面（`barrier60–61`／`frontend134` 970 項資產）**：將歡迎 QR 卡片上移貼頂（`align-self: start`、`margin-top: clamp(6px,0.8dvh,12px)`、`padding: clamp(6px,2vw,14px)`，`180px` 以下極窄屏 `4px`）；同步把 `fullBodyLedFraming()` 調整為 `Math.min((viewport.width * 1.15) / width, (viewport.height * 0.86) / height)` 並將人物垂直起點上移至 `10%` 高度，令角色維持約 `1.28×` 放大效果同時從頭至鞋尖完整露出不裁切（實測兩款官方 VRM 模型整體高度佔比為 `12.3%–87.9%` 與 `11.5%–90.8%`），並確保一般桌面、手機（`390×844`）、平板與管理工作台完全維持原狀；
  - 修復 **雲端管理工作台與機械人控制頁多機並發背景輪詢過載（`barrier62`）**：切離 `#robots` 分頁時經 `neighbour-robot-pause` / `neighbour-robot-resume` 真正暫停 `/api/v1/robot/ep/fleet` 背景輪詢（保留原有 `blur` 紅外線與鍵盤停止保護），切回分頁立即刷新；雲端模式下機械人清單輪詢調整為連線中 `2 秒`、待機 `3 秒`、離線指數退避（`3s → 6s → 12s → 上限 15s`，手動重連／配對／熱點直連即時重設），不影響遙控與視訊串流；管理工作台求助列表（`service-workbench.js`）與巡查回報（`admin.html`）於視窗隱藏或切離 `#panel-work` 時暫停背景查詢，雲端模式背景刷新放寬至 `10 秒`（遇錯 `20 秒`，切回分頁與所有操作仍即時刷新），本機模式維持原有節奏與所有介面外觀不變；
  - 新增 **90 日訪客流量統計、裝置編號自訂命名與 Windows 安裝版上報（`barrier63`）**：後端 `deploy/cloud/visitor_analytics.py` 沿用現有 Turso `cloud_operations` 按日分桶儲存（自動清理超過 90 日紀錄，無新增資料庫或表結構變更），每個工作階段／區域僅去重寫入 1 筆，記錄香港時間、角色（居民／LED直屏／管理員／Google 職員電郵）、來源渠道（網頁版／Windows 安裝版）、真實來源 IP（優先 `CF-Connecting-IP`／`X-Forwarded-For`）、裝置與瀏覽器解析（支援 Android Client Hints 機型與 iPhone 螢幕規格＋DPR 推算參考如 `iPhone 16 Pro / 17 Pro`）及持續裝置編號 `DEV-XXXX`；管理工作台「用量與額度」分頁（`#panel-usage`）新增「訪客流量統計」卡片與 24 小時分時統計、無輪詢按需載入並支援行內自訂裝置名稱（`PUT /api/v1/service-desk/visitors/devices/{device_id}`）；入口頁「資料與私隱」同步補上連線紀錄告示；`offline_app.py`／`hybrid_upstream.py` 亦已加入 Windows 安裝版在線自動上報（附真實 Windows 電腦名稱），待重新建置並更新 GitHub 安裝檔即可於安裝版生效；
  - 新增 **居民頁面與安裝版滑鼠視線追蹤（`barrier64`）**：新增 `deploy/cloud/web/mouse-gaze.js` 並串接 `frame-entry.js` 與 `shell.js`，於桌機移動指標時透過 `mapPointerToGaze` 平滑驅動數字人眼部與頭部視線跟隨（優先讓位予鏡頭臉部追蹤並支援 `prefers-reduced-motion` 及離開畫面復位）；此功能亦已收錄於 Windows 安裝版 `windows-offline-v1.2.0`（commit `79cd635`）；
  - 修復 **Windows 安裝版背景輪詢、冷卻轉發及日誌管線隱患（`barrier65`／`windows-offline-v1.2.1`）**：移除 `deploy/cloud/offline_app.py` 背景迴圈每 40 秒無條件請求正式雲端 `/api/v1/resident/presentation`（保留啟動同步與瀏覽器開啟時按需同步，並將快取有效期延至 `600 秒`、背景迴圈間隔改為 `60 秒`，只在有待補送離線個案或達 6 小時自動更新檢查時連線），令無人開啟頁面時 Render Free 可正常進入 15 分鐘閒置休眠；`deploy/cloud/hybrid_upstream.py` 的 `staff_forward()` 與 `offline_app.py` 管理台補送請求改為全面尊重 `in_cooldown()`、將 `GET/HEAD` 讀取逾時縮短至 `10 秒` 且將 `HTTP 500` 納入冷卻觸發，讓雲端忙碌時本機管理台立即降級顯示快取；`tools/installer/NeighbourLauncher.cs` 改用 `--log-file` 參數交由 `offline_app.py` 自行寫入並上限截斷 `server.log`（`RedirectStandardOutput = false`），避免啟動器退出後斷開子進程匿名管線；`deploy/cloud/auto_updater.py` 檢查已暫存檔改於 `asyncio.to_thread` 計算雜湊避免短暫阻塞事件迴圈；並已透過 GitHub Actions（Run `#50073350687`）發佈 [鄰伴 Windows 安裝包 v1.2.1](https://github.com/wcyhk/Neighbour-Cloud/releases/tag/windows-offline-v1.2.1)。
- 主機：Render Free、Singapore、單實例（於 2026-12-17 經用戶明確授權改為 `autoDeploy: yes`，後續 `push main` 會觸發自動部署，純文件提交附 `[skip render]` 避免重複觸發；舊服務 `neighbour-yuenhk` 維持永久暫停）；資料：Turso Free。
- 本次說明文件更新附 `[skip render]`，不觸發 Render 重部署，亦不更改任何線上運行程式或設定。

## 已核對甚麼？

- 本次 `barrier65` 隔離驗收通過：`ruff check deploy/cloud tools tests/test_offline_platform.py` 通過、86 項後端隔離 `pytest`（`test_cloud_http_app.py`、`test_cloud_rollout.py`、`test_cloud_visitor_analytics.py`、`test_cloud_staff_api.py`、`test_offline_platform.py`、`test_auto_updater.py`）全數通過、36 項 Node 單元測試（`ep-fleet.test.cjs`、`workbench-live.test.cjs`、`mouse-gaze.test.cjs`）全數通過、`CloudWebAssets` 969 項資產檢查通過及完整 15 份 `tests/acceptance/workbench-mobile.browser.cjs` 雙瀏覽器驗收通過。
- 線上正式 HTTPS `/health`（`public_ready: true`）與公開靜態資產（`/`、`/cloud/shell.js`、`/cloud/frame-entry.js`、`/cloud/mouse-gaze.js`、`/cloud/admin`、`/cloud/admin/visitors.js`）逐位元組 SHA-256 核對 100% 吻合；無憑證及偽造 Bearer 呼叫 `POST /api/v1/resident/visit`、`GET /api/v1/service-desk/visitors`、`PUT /api/v1/service-desk/visitors/devices/DEV-1234` 維持 `401`；舊實例 `srv-dbii3qijnfac73cgabd0-vcxh5` 已先核實於 `2026-12-17T14:17:55Z` 結束程序（`deploy_ended` 事件 `evt-dchuu52oh7ds73bfp4vg`）後才寫入 `barrier65` HMAC 簽署收據至 Turso `cloud_release_probes`（`rollout-approved`），放行唯一新實例 `srv-dbii3qijnfac73cgabd0-s94ps`。
- Windows 安裝版 [v1.2.1](https://github.com/wcyhk/Neighbour-Cloud/releases/tag/windows-offline-v1.2.1) 由 commit `3a195043e9614299876f25b7b6e21ad52a0cac21` 透過 GitHub Actions（Run `#50073350687`）完成編譯及靜默安裝煙霧測試並發佈 `Neighbour-Platform-Setup.exe` 與 `.sha256`。

## 驗收與限制

- 用戶已確認廣東話對話、收音及朗讀、同一個案補充、查詢職員跟進、三分鐘交接，以及 Notebook 關機後手機使用，並告知 S1 系統端連接步驟無須重複進行。
- 實體 LED 面板實際亮度與閱讀距離、真人收音／播音與手機工作提示（Staff Push）實際送達，以及實地場地辨識／自主行車仍需按現場計劃驗收。
- 完整技術證據保存在本機私有執行目錄，沒有上載居民資料或憑證。部署與復原仍須先確定唯一正式寫入者停止，不以滾動部署代替核實；開發者參閱 [雲端部署文件](../deploy/cloud/README.zh-Hant.md)。
