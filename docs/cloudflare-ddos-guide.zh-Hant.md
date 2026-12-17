# Cloudflare Free 免費防 DDoS 接入與主辦方投訴維權取證指南

本文件說明如何在**完全維持零付費（Free 方案）**的前提下，為「鄰伴智慧社區平台（`neighbour-yuenhk-live.onrender.com`）」接上 Cloudflare Free 邊緣防護，以及在遇到惡意攻擊或刷流量干擾時，如何整理具時間一致性與伺服器防竄改簽章的取證包向活動／比賽主辦方投訴或報案。

---

## 一、Cloudflare Free 免費接入步驟（擋住高頻洪水與防 IP 偽造）

> 註：以下設定須由網域與雲端服務管理員在各自控制台後台完成；完成前，後端已透過「右向左取 `X-Forwarded-For` 公網 IP」與 Render `True-Client-IP` 防範一般標頭偽造。

### 1. Cloudflare DNS 與 SSL 設定（以 `wcy.hk` 子網域 `neighbour.wcy.hk` 為例）
1. 登入 Cloudflare Dashboard → 選擇網域 `wcy.hk` → **DNS → Records**。
2. 新增記錄：
   - **Type**：`CNAME`
   - **Name**：`neighbour`
   - **Target**：`neighbour-yuenhk-live.onrender.com`
   - **Proxy status**：**Proxied（橘色雲朵）**（切勿設為 DNS only，否則流量不會經過 Cloudflare DDoS 防護）
3. 進入 **SSL/TLS → Overview**：將加密模式設為 **Full (strict)**（Render 已提供有效 HTTPS 憑證）。

### 2. Cloudflare Free WAF 免費 1 條 Rate Limiting 規則
Cloudflare Free 方案免費提供 **1 條 Rate Limiting Rule**（每 10 秒統計），建議保護最消耗免費 AI／語音額度與工作階段簽發的端點：
- 前往 **Security → WAF → Rate limiting rules → Create rule**：
  - **Rule name**：`Protect Neighbour High-Cost APIs`
  - **When incoming requests match...**：
    `(http.request.uri.path contains "/api/v1/resident/access") or (http.request.uri.path contains "/api/v1/resident/chat") or (http.request.uri.path contains "/api/v1/resident/transcription") or (http.request.uri.path contains "/_audio/v1/audio/")`
  - **Characteristics**：`IP`
  - **Requests**：`30` requests / **Period**：`10 seconds`（寬裕容納同一校網／會場多人同時正常點擊，但可瞬間擋住腳本狂刷）
  - **Action**：`Block`（Duration：`1 minute`，免費方案固定支援）

### 3. 遇到大型 DDoS 攻擊時的緊急開關
- 若發現大量海外 IP 或無特徵洪水打向首頁或靜態資源，立即前往 Cloudflare Dashboard **Overview → Quick Actions → 開啟 Under Attack Mode**（對瀏覽器訪客顯示 5 秒驗證頁，自動攔截大部分無頭腳本與爬蟲，完全免費，攻擊結束後隨時關閉）。

### 4. Render Dashboard 自訂網域與環境變數
1. 登入 Render Dashboard → 選擇主服務 `neighbour-yuenhk-live`（`srv-dbii3qijnfac73cgabd0`）→ **Settings → Custom Domains** → 新增 `neighbour.wcy.hk` 並依指示完成驗證。
2. 前往 **Environment → Environment Variables** 新增以下兩項（儲存後會重啟單一正式實例）：
   - `NEIGHBOUR_EXTRA_ORIGINS` = `https://neighbour.wcy.hk`
     （若日後同時保留多個自訂網域，以半形逗號分隔；後端 `CloudBoundary` 會嚴格強制每個域名只能配對同源 `Host` 與 `Origin`，不允許跨網域混用）
   - `NEIGHBOUR_TRUST_CF_HEADERS` = `1`
     （啟用後，後端會優先信任 Cloudflare 邊緣覆寫注入的 `CF-Connecting-IP`，確保來源 IP 不會被中間節點或用戶端偽造）
3. **重要**：由於 `srv-dbii3qijnfac73cgabd0` 目前維持原有 `NEIGHBOUR_RELEASE_ENVELOPE` 與 `NEIGHBOUR_CLOUD_CONFIG` 主網域設定，原入口 `https://neighbour-yuenhk-live.onrender.com/` 仍會繼續正常運作不受影響。

### 5. Google Cloud Console OAuth 設定
1. 登入 Google Cloud Console → **APIs & Services → Credentials** → 編輯目前的 OAuth 2.0 Client ID。
2. 在 **Authorized JavaScript origins** 新增：
   - `https://neighbour.wcy.hk`
   （保留原本的 `https://neighbour-yuenhk-live.onrender.com`），否則職員從自訂網域登入 Google 帳戶時會被 Google 拒絕。

---

## 二、向主辦方投訴／報案的標準取證包流程

鄰伴雲端後端已在 [rate_limit.py](../deploy/cloud/rate_limit.py) 建立 90 日安全審計日誌，並於每次攔截異常時自動留存證據。若遇蓄意攻擊、撞密碼或干擾示範，請按以下步驟收集完整證據鏈：

### 1. 從鄰伴管理工作台匯出防竄改取證包
1. 登入管理工作台 → 切換至 **「用量與額度」** 分頁 → 下捲至 **「訪客流量統計」→「異常流量與限流攔截紀錄」**。
2. 選擇對應日期範圍，分別點擊：
   - **「匯出取證 CSV」**（Excel 可直接開啟檢視時間線，已內建公式注入防護與 UTF-8 BOM）
   - **「匯出簽章取證 JSON」**（保留完整技術結構與伺服器防竄改驗證資料）
3. 取證報告內包含的關鍵證據欄位：
   - **精確時間戳**：`first_at_utc`、`last_at_utc`（精確至毫秒的 ISO-8601 UTC 時間，例如 `2026-12-17T15:02:11.483Z`）及香港時間 `at_hkt`。
   - **防偽造真實 IP 與代理鏈**：經嚴格優先序提取之 `ip`，以及保留原始 `X-Forwarded-For` 字串的 `xff_chain`（若對方刻意塞入假 IP 企圖嫁禍，此欄會留下偽造痕跡）。
   - **攻擊類型與目標**：區分高頻刷介面（`access`／`chat`／`transcription`／`voice`／`api_burst`）、連續無效憑證鎖定（`auth_fail`）、職員管理口令撞庫嘗試（`login_fail`，絕不記錄密碼明文）與非法跨站／Host 腳本攻擊（`host_origin_reject`）。
   - **邊緣識別與裝置指紋**：Cloudflare `cf_ray`、`cf_country`、User-Agent、Client Hints（`sec_ch_ua_platform`／`sec_ch_ua_model`）及 `accept_language`。
   - **同 IP 正常訪客自動交叉關聯（`correlated_visitors_by_ip`）**：自動列出同一個來源 IP 在查詢期內曾以正常瀏覽器／Windows 安裝版進入平台留下的訪客紀錄（裝置編號 `DEV-XXXX`、自訂裝置名稱、電腦名稱 `host_name`、登入職員電郵或機型），協助追查是否同一人或同一台現場裝置所為。
   - **伺服器防竄改簽章**：`payload_sha256` 與由平台密鑰衍生金鑰簽發的 `server_hmac_sha256`（可證明匯出報告事後未曾遭人工編輯竄改）。

### 2. 匯出第三方獨立佐證（Cloudflare ＋ Render）
向活動主辦方或執法機關舉證時，建議同時附上第三方獨立平台的相同時間段紀錄作交叉印證：
1. **Cloudflare Dashboard → Security → Events**：篩選異常時間區間或 `CF-Ray` 編號，截圖／匯出事件紀錄。
2. **Render Dashboard → Logs**：搜尋相同 UTC 時間點之 HTTP `429`／`403`／`401` 紀錄並匯出備份。

### 3. 提交主辦方／執法部門時的實務對照與界線說明
- **同場地共用 Wi-Fi／機構內網**：向主辦方 IT 網管提交「**毫秒級 UTC 時間戳 ＋ 公網 IP ＋ `xff_chain` ＋ 裝置型號／`correlated_visitors_by_ip`**」，網管可對照 DHCP 配發紀錄、NAT 連線紀錄（Port Mapping）或校園／場地 Wi-Fi 登入認證（RADIUS）追查實際使用裝置與帳號。
- **外部流動網絡／家居寬頻**：系統能保留公網 IP 與所屬電訊商（ISP）資訊，但平台本身無法反查 ISP 用戶實名；須連同上述簽章取證包向警方報案，由執法部門依法向電訊商調閱該 UTC 毫秒時段的 IP 分配紀錄。
- **使用 VPN／匿名代理／海外殭屍網絡**：若攻擊者掛載公共 VPN 或分散式殭屍節點，來源 IP 僅指向 VPN 節點或受控肉雞，單靠網站與邊緣日誌無法直接對應到幕後個人，但完整取證包仍可作為「活動期間遭受惡意干擾」的客觀證據，用於向主辦方申請重測、延長演示或豁免異常紀錄。
