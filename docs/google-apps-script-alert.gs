/**
 * 鄰伴智慧社區平台 — 安全告警電郵轉發指令碼（Google Apps Script Web App）
 *
 * 部署步驟：
 * 1. 前往 https://script.google.com/ 新增專案，貼上此程式碼。
 * 2. 在左方「專案設定」→「指令碼屬性」新增：
 *      屬性名稱：ALERT_SECRET
 *      值：貼上於 Render 設定之 NEIGHBOUR_ALERT_WEBHOOK_SECRET（不可外洩）
 * 3. 點擊右上角「部署」→「新增部署作業」→ 類型選「網路應用程式」：
 *      執行身分：我
 *      誰可以存取：所有人（Anyone）
 * 4. 首次部署點擊「授權存取權」完成確認，取得 /exec 網址並填入 Render 的 NEIGHBOUR_ALERT_WEBHOOK_URL。
 */

function doPost(e) {
  try {
    var props = PropertiesService.getScriptProperties();
    var expectedSecret = String(props.getProperty('ALERT_SECRET') || '');
    if (!expectedSecret) {
      return _jsonResponse({ ok: false, error: 'missing_secret' });
    }

    var raw = e && e.postData && e.postData.contents ? e.postData.contents : '{}';
    var data = JSON.parse(raw);
    if (!data || typeof data.secret !== 'string' || data.secret !== expectedSecret) {
      return _jsonResponse({ ok: false, error: 'unauthorized' });
    }

    var to = String(data.to || '').trim();
    var subject = String(data.subject || '[鄰伴安全告警]').trim().slice(0, 200);
    var body = String(data.body || '').slice(0, 8000);
    if (!to || !body) {
      return _jsonResponse({ ok: false, error: 'invalid_payload' });
    }

    MailApp.sendEmail({
      to: to,
      subject: subject,
      body: body,
    });
    return _jsonResponse({ ok: true });
  } catch (err) {
    return _jsonResponse({ ok: false, error: 'send_failed' });
  }
}

function _jsonResponse(payload) {
  return ContentService
    .createTextOutput(JSON.stringify(payload))
    .setMimeType(ContentService.MimeType.JSON);
}
