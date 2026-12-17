const assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path')
const {chromium}=require(path.resolve('.experiments/optimization-lab-20261029/node/node_modules/playwright'))
const panelSource=fs.readFileSync('airi_overlay/resident-service-panel.vue','utf8')
const original=panelSource.split('<style scoped>')[1].split('</style>')[0]
const qrCard=panelSource.match(/<section class="resident-led-qr-card"[\s\S]*?<\/section>/)[0]
const external=fs.readFileSync(process.env.NEIGHBOUR_LED_BASELINE_CSS||'airi_overlay/resident-panel.css','utf8')
const html=`<html><style>html,body,#app{height:100%;margin:0;min-width:0}.estate-resident-layout{height:100%;display:grid}.resident-assistant-panel{position:relative!important;display:flex!important;flex-direction:column;inset:auto!important}.resident-conversation-state{display:flex}.resident-state-copy{display:flex;flex-direction:column}</style><style>${original}</style><style>${external}</style><body data-cloud-view="resident" data-estate-kiosk><div id="app"><div class="estate-resident-layout"><div class="estate-avatar-canvas"></div><section class="resident-assistant-panel"><header><div><h2>你好，慢慢傾。</h2></div><div class="resident-heading-actions"><button class="resident-camera-toggle" aria-label="鏡頭">◉</button><button class="resident-end">下一位</button></div></header><div class="resident-transcript"><div class="resident-greeting">查資料、傾偈、跟進事情，直接同我講就得。</div><div class="resident-bubble"><span>鄰伴</span><p>${'分類垃圾可以分資源回收、廚餘同一般垃圾。'.repeat(16)}</p></div></div><div class="resident-panel-notices"><div class="resident-conversation-state"><div class="resident-state-copy"><span>我喺度，你慢慢講。</span></div></div><p class="resident-panel-status">可以直接講，或者打字同我傾。</p></div><form><textarea aria-label="訊息" placeholder="直接講，或者喺度打字…"></textarea><div class="resident-panel-actions"><button type="button" data-hand-action="microphone">正在聆聽・暫停</button><button class="primary" type="button">傳送</button></div></form></section>${qrCard}</div></div></body></html>`
async function main(){
 const browser=await chromium.launch({headless:true,executablePath:process.platform==='win32'?'C:/Program Files/Google/Chrome/Application/chrome.exe':undefined,args:['--mute-audio']});const checks=[]
 try{
  for(const viewport of [{width:256,height:768},{width:360,height:1080},{width:192,height:640},{width:128,height:384},{width:512,height:1536},{width:800,height:2400}]){
   const context=await browser.newContext({viewport,permissions:[],serviceWorkers:'block'});let requests=0
   await context.route('**/*',route=>{requests++;assert.equal(new URL(route.request().url()).origin,'https://isolated.neighbour.test');return route.fulfill({contentType:'text/html; charset=utf-8',body:html})})
   const page=await context.newPage();await page.goto('https://isolated.neighbour.test')
   const result=await page.evaluate(()=>{
    const panel=document.querySelector('.resident-assistant-panel'),card=document.querySelector('.resident-led-qr-card'),title=card.querySelector('.resident-led-qr-title'),sub=card.querySelector('.resident-led-qr-sub'),url=card.querySelector('.resident-led-qr-url'),qr=card.querySelector('.resident-led-qr-svg'),box=card.getBoundingClientRect(),qrBox=qr.getBoundingClientRect()
    return {panelDisplay:getComputedStyle(panel).display,cardDisplay:getComputedStyle(card).display,zIndex:Number(getComputedStyle(card).zIndex),titleText:title.textContent.trim(),titlePx:parseFloat(getComputedStyle(title).fontSize),subPx:parseFloat(getComputedStyle(sub).fontSize),urlPx:parseFloat(getComputedStyle(url).fontSize),hasPath:Boolean(qr.querySelector('path')?.getAttribute('d')),qrSize:[Math.round(qrBox.width),Math.round(qrBox.height)],box:[box.left,box.top,box.right,box.bottom],cardScrollWidth:card.scrollWidth,cardClientWidth:card.clientWidth,scrollWidth:document.documentElement.scrollWidth}
   })
   assert.equal(result.panelDisplay,'none',`chat panel must be hidden on LED ${viewport.width}x${viewport.height}`)
   assert.equal(result.cardDisplay,'flex',`QR card must show on LED ${viewport.width}x${viewport.height}`)
   assert.equal(result.titleText,'歡迎試用')
   assert.ok(result.titlePx>=(viewport.width<=180?16:18),JSON.stringify(result))
   assert.ok(result.subPx>=(viewport.width<=180?13:16),JSON.stringify(result))
   assert.ok(result.urlPx>=(viewport.width<=180?11:14),JSON.stringify(result))
   assert.equal(result.hasPath,true)
   assert.ok(Math.abs(result.qrSize[0]-result.qrSize[1])<=2&&result.qrSize[0]>=40,JSON.stringify(result))
   assert.ok(result.zIndex>=5&&result.box[1]>=4&&result.box[3]<=viewport.height*0.32&&result.box[0]>=0&&result.box[2]<=viewport.width+1,JSON.stringify(result))
   assert.ok(result.cardScrollWidth<=result.cardClientWidth+1&&result.scrollWidth<=viewport.width+1,JSON.stringify(result))
   checks.push({viewport,...result});assert.equal(requests,1);await context.close()
  }
  for(const viewport of [{width:390,height:844},{width:1280,height:800}]){
   const context=await browser.newContext({viewport,permissions:[],serviceWorkers:'block'})
   await context.route('**/*',route=>route.fulfill({contentType:'text/html; charset=utf-8',body:html}))
   const page=await context.newPage();await page.goto('https://isolated.neighbour.test')
   const state=await page.evaluate(()=>({panelDisplay:getComputedStyle(document.querySelector('.resident-assistant-panel')).display,cardDisplay:getComputedStyle(document.querySelector('.resident-led-qr-card')).display}))
   assert.notEqual(state.panelDisplay,'none',`chat panel must stay visible on ${viewport.width}x${viewport.height}`)
   assert.equal(state.cardDisplay,'none',`QR card must stay hidden on ${viewport.width}x${viewport.height}`)
   checks.push({viewport,...state});await context.close()
  }
  console.log(JSON.stringify({passed:true,checks,provider_media_EP:0}))
 }finally{await browser.close()}
}
main().catch(error=>{console.error(error);process.exitCode=1})
