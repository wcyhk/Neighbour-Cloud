const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const { chromium } = require(path.resolve('.experiments/optimization-lab-20261029/node/node_modules/playwright'))

const panelCss = fs.readFileSync('airi_overlay/resident-service-panel.vue', 'utf8').split('<style scoped>')[1].split('</style>')[0]
const stateCss = fs.readFileSync('airi_overlay/resident-conversation-state.vue', 'utf8').split('<style scoped>')[1].split('</style>')[0]
const externalCss = fs.readFileSync('airi_overlay/resident-panel.css', 'utf8')
const cloudCss = fs.readFileSync('airi_overlay/cloud-resident.css', 'utf8')

const html = `<html>
<style>
html, body, #app { height: 100%; margin: 0; min-width: 0; }
.estate-resident-layout { height: 100%; display: grid; }
.resident-assistant-panel { display: flex; flex-direction: column; }
</style>
<style>${panelCss}</style>
<style>${stateCss}</style>
<style>${cloudCss}</style>
<style>${externalCss}</style>
<body data-cloud-view="resident" data-estate-kiosk>
  <div id="app">
    <div class="estate-resident-layout">
      <div class="estate-avatar-canvas"></div>
      <section class="resident-assistant-panel">
        <header>
          <div><h2>你好，慢慢傾。</h2></div>
          <div class="resident-heading-actions">
            <button class="resident-camera-toggle" aria-label="鏡頭">◉</button>
            <button class="resident-end">下一位</button>
          </div>
        </header>
        <div class="resident-transcript">
          <div class="resident-greeting">查資料、傾偈、跟進事情，直接同我講就得。</div>
          <div class="resident-bubble user"><span>你</span><p>請問屋苑有咩活動？</p></div>
          <div class="resident-bubble"><span>鄰伴</span><p>我幫你睇下屋苑最新通告，有長者茶聚同健康講座。</p></div>
        </div>
        <div class="resident-panel-notices" tabindex="0" aria-label="服務提示">
          <div class="resident-conversation-state" data-phase="attention" role="status">
            <span class="resident-state-mark" aria-hidden="true"><i></i><i></i><i></i><i></i></span>
            <div class="resident-state-copy">
              <strong>服務提示</strong>
              <span>語音暫時未能完成朗讀，文字已保留。</span>
            </div>
          </div>
        </div>
        <form>
          <textarea id="residentDraft" rows="2" placeholder="直接講，或者喺度打字…"></textarea>
          <div class="resident-panel-actions">
            <button type="button" data-hand-action="microphone">開始語音傾談</button>
            <button class="primary" type="button">傳送</button>
          </div>
        </form>
      </section>
    </div>
  </div>
</body>
</html>`

async function main() {
  const browser = await chromium.launch({
    headless: true,
    executablePath: process.platform === 'win32' ? 'C:/Program Files/Google/Chrome/Application/chrome.exe' : undefined,
    args: ['--mute-audio'],
  })
  const results = []
  try {
    for (const viewport of [
      { width: 1280, height: 800 },
      { width: 819, height: 708 },
      { width: 390, height: 844 },
      { width: 256, height: 768 },
    ]) {
      const context = await browser.newContext({ viewport, permissions: [], serviceWorkers: 'block' })
      await context.route('**/*', route => route.fulfill({ contentType: 'text/html; charset=utf-8', body: html }))
      const page = await context.newPage()
      await page.goto('https://isolated.neighbour.test')
      const metrics = await page.evaluate(() => {
        const notices = document.querySelector('.resident-panel-notices')
        const textarea = document.querySelector('#residentDraft')
        return {
          noticesScroll: notices.scrollHeight,
          noticesClient: notices.clientHeight,
          textareaScroll: textarea.scrollHeight,
          textareaClient: textarea.clientHeight,
          docScrollWidth: document.documentElement.scrollWidth,
        }
      })
      results.push({ viewport, ...metrics })
      assert.ok(
        metrics.noticesScroll <= metrics.noticesClient + 1,
        `notices clipped at ${viewport.width}x${viewport.height}: ${JSON.stringify(metrics)}`,
      )
      assert.ok(
        metrics.textareaScroll <= metrics.textareaClient + 1,
        `textarea clipped at ${viewport.width}x${viewport.height}: ${JSON.stringify(metrics)}`,
      )
      assert.ok(
        metrics.docScrollWidth <= viewport.width + 1,
        `horizontal overflow at ${viewport.width}x${viewport.height}: ${JSON.stringify(metrics)}`,
      )
      await context.close()
    }
    console.log(JSON.stringify({ passed: true, results }))
  }
  finally {
    await browser.close()
  }
}

main().catch((error) => {
  console.error(error)
  process.exitCode = 1
})
