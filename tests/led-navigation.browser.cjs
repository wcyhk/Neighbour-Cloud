const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict')
const {chromium,webkit}=require(path.resolve('.experiments/optimization-lab-20261029/node/node_modules/playwright'))
const origin='https://led.neighbour.test',results=[]
const html=fs.readFileSync('deploy/cloud/web/index.html','utf8').replace(/<script[^>]*src="\/cloud\/shell.js"[^>]*><\/script>/,'<script src="/qa-led.js"></script>')
const shell=fs.readFileSync('deploy/cloud/web/shell.js','utf8'),start=shell.indexOf('function installLedNavigation()'),end=shell.indexOf('\nlet frame,',start),navigation=shell.slice(start,end)
async function run(engine,type){
 const browser=await type.launch(engine==='chromium'?{headless:true,executablePath:process.platform==='win32'?'C:/Program Files/Google/Chrome/Application/chrome.exe':undefined,args:['--mute-audio']}:{headless:true})
 const context=await browser.newContext({serviceWorkers:'block',permissions:[]});const errors=[],outside=[]
 await context.route('**/*',route=>{
  const u=new URL(route.request().url());if(u.origin!==origin){outside.push(u.origin+u.pathname);return route.abort()}
  if(u.pathname==='/')return route.fulfill({contentType:'text/html',body:html})
  if(u.pathname==='/qa-led.js')return route.fulfill({contentType:'text/javascript',body:`const node=id=>document.getElementById(id);${navigation};document.getElementById('launchScreen').hidden=true;document.getElementById('navigation').hidden=false;document.getElementById('staff').hidden=false;document.getElementById('service').innerHTML='<iframe title="合成服務畫面" src="/frame"></iframe>';installLedNavigation();`})
  if(u.pathname==='/frame')return route.fulfill({contentType:'text/html',body:'<html><body style="margin:0;background:#ecf6f0"><button style="margin:250px 20px">合成服務畫面</button></body></html>'})
  const file=path.join('deploy/cloud/web',u.pathname.replace(/^\/cloud\//,'').replace(/^\/assets\//,''));if(fs.existsSync(file)&&fs.statSync(file).isFile())return route.fulfill({contentType:u.pathname.endsWith('.css')?'text/css':u.pathname.endsWith('.png')?'image/png':'image/webp',body:fs.readFileSync(file)})
  outside.push(u.pathname);return route.abort()
 })
 const page=await context.newPage();page.on('pageerror',e=>errors.push(e.message))
 try{
  for(const [width,height,led] of [[256,768,true],[192,640,true],[128,384,true],[257,768,true],[256,769,true],[390,844,true],[768,1024,true],[1024,1366,true],[1080,1920,true],[844,390,true],[768,256,true],[600,600,true],[1280,900,false],[1920,1080,false],[3840,2160,false]]){
   await page.setViewportSize({width,height});await page.mouse.move(width/2,height/2);await page.goto(origin);await page.locator('#service iframe').waitFor();await page.waitForTimeout(260)
   const handle=page.locator('#ledNavigationToggle'),header=page.locator('#platformHeader')
   assert.equal(await handle.isVisible(),led,`${engine} ${width}x${height}`)
   if(led){
    assert.ok((await header.boundingBox()).y+(await header.boundingBox()).height<=1)
    const frameHeight=await page.locator('#service iframe').evaluate(e=>e.getBoundingClientRect().height);assert.equal(frameHeight,height)
    await page.mouse.move(width/2,3);await page.waitForTimeout(260);assert.equal(await handle.getAttribute('aria-expanded'),'true')
    // The aria state changes before the CSS transition ends. Wait for the
    // actual visible position, bounded even on a busy renderer; keep the
    // geometry assertion instead of assuming 260ms implies completion.
    await page.waitForFunction(()=>document.getElementById('platformHeader').getBoundingClientRect().top>=-.5,null,{timeout:2000})
    assert.ok((await header.boundingBox()).y>=-.5);assert.equal(await page.locator('#service iframe').evaluate(e=>e.getBoundingClientRect().height),height)
    await page.mouse.move(width/2,height-30);await page.waitForTimeout(260);assert.equal(await handle.getAttribute('aria-expanded'),'false')
    await handle.focus();await page.keyboard.press('Enter');await page.waitForTimeout(250);assert.equal(await handle.getAttribute('aria-expanded'),'true')
    await page.frameLocator('iframe').getByRole('button',{name:'合成服務畫面'}).click();await page.waitForTimeout(260);assert.equal(await handle.getAttribute('aria-expanded'),'false','content interaction dismisses overlay')
    await handle.focus();await page.keyboard.press('Enter');await page.keyboard.press('Escape');assert.equal(await handle.getAttribute('aria-expanded'),'false')
    await handle.dispatchEvent('pointerdown',{pointerType:'touch',pointerId:7,clientX:width/2,clientY:4})
    await handle.dispatchEvent('pointermove',{pointerType:'touch',pointerId:7,clientX:width/2,clientY:48})
    await handle.dispatchEvent('pointerup',{pointerType:'touch',pointerId:7,clientX:width/2,clientY:48})
    assert.equal(await handle.getAttribute('aria-expanded'),'true','top-edge downward swipe opens navigation')
    await page.keyboard.press('Escape')
    await page.mouse.move(width/2,height-30);await page.screenshot({path:path.resolve(process.env.LED_SCREENSHOT_DIR||'.runtime/led-display-20261106',`${engine}-shell-${width}.png`)})
   }else assert.ok((await header.boundingBox()).y>=0)
   const geometry=await page.evaluate(()=>({width:innerWidth,scroll:document.documentElement.scrollWidth}));assert.ok(geometry.scroll<=width+1,JSON.stringify(geometry))
   results.push({engine,width,height,led,no_reflow:true,no_horizontal_overflow:true})
  }
  await page.setViewportSize({width:390,height:844});await page.goto(origin);await page.waitForTimeout(260)
  await page.evaluate(()=>{document.body.dataset.platformView='staff'})
  await page.waitForTimeout(260)
  assert.equal(await page.locator('#ledNavigationToggle').isVisible(),false,'staff navigation remains the original visible header')
  assert.equal(await page.locator('#platformHeader').evaluate(e=>e.inert),false)
  assert.ok((await page.locator('#platformHeader').boundingBox()).y>=0)
  await page.evaluate(()=>{document.body.dataset.platformView='resident'})
  await page.waitForTimeout(260)
  await page.evaluate(()=>{const v=window.visualViewport;window.__originalVisualHeight=Object.getOwnPropertyDescriptor(v,'height');window.__originalFrame=document.querySelector('iframe').contentWindow;Object.defineProperty(v,'height',{configurable:true,get:()=>320});v.dispatchEvent(new Event('resize'))})
  await page.waitForTimeout(100)
  assert.equal(await page.locator('#service iframe').evaluate(e=>Math.round(e.getBoundingClientRect().height)),320,'keyboard-visible height keeps the resident frame inside available viewport')
  assert.equal(await page.evaluate(()=>window.__originalFrame===document.querySelector('iframe').contentWindow),true,'keyboard resize must not recreate resident session/frame')
  await page.evaluate(()=>{const v=window.visualViewport;if(window.__originalVisualHeight)Object.defineProperty(v,'height',window.__originalVisualHeight);else delete v.height;v.dispatchEvent(new Event('resize'))})
  assert.equal(await page.locator('#service iframe').evaluate(e=>Math.round(e.getBoundingClientRect().height)),844)
  await page.locator('#ledNavigationToggle').focus();await page.keyboard.press('Enter')
  await page.locator('#platformIntro').focus()
  await page.evaluate(()=>document.getElementById('communityIntroduction').showModal())
  await page.waitForTimeout(260)
  await page.evaluate(()=>document.getElementById('communityIntroduction').close())
  await page.waitForTimeout(260)
  assert.equal(await page.locator('#platformIntro').evaluate(e=>e===document.activeElement),true,'closing introduction returns focus into the revealed navigation drawer')
  assert.equal(await page.locator('#platformHeader').evaluate(e=>e.inert),false)

  await page.setViewportSize({width:1920,height:1080})
  await page.goto(origin+'/?led=1')
  await page.locator('#service iframe').waitFor()
  await page.waitForTimeout(260)
  assert.equal(await page.evaluate(()=>document.body.hasAttribute('data-led-stretch')),true,`${engine} led=1 stretch active`)
  assert.equal(await page.locator('#ledNavigationToggle').isVisible(),true)
  assert.ok((await page.locator('#platformHeader').boundingBox()).y+(await page.locator('#platformHeader').boundingBox()).height<=1)
  const stretched=await page.evaluate(()=>{
    const frame=document.querySelector('#service iframe'),rect=frame.getBoundingClientRect()
    return {innerW:frame.contentWindow.innerWidth,innerH:frame.contentWindow.innerHeight,rectW:Math.round(rect.width),rectH:Math.round(rect.height),scrollW:document.documentElement.scrollWidth}
  })
  assert.deepEqual(stretched,{innerW:360,innerH:1080,rectW:1920,rectH:1080,scrollW:1920},`${engine} led=1 geometry`)
  await page.locator('#ledNavigationToggle').focus();await page.keyboard.press('Enter')
  await page.waitForFunction(()=>document.getElementById('platformHeader').getBoundingClientRect().top>=-.5,null,{timeout:2000})
  await page.locator('#ledStretchToggle').click()
  await page.waitForTimeout(200)
  assert.equal(await page.evaluate(()=>document.body.hasAttribute('data-led-stretch')),false)
  assert.equal(await page.evaluate(()=>document.querySelector('#service iframe').contentWindow.innerWidth),1920)
  assert.equal(await page.evaluate(()=>localStorage.getItem('neighbour-led-stretch')),null)

  await page.setViewportSize({width:1536,height:864})
  await page.goto(origin+'/?led=256x768')
  await page.locator('#service iframe').waitFor()
  await page.waitForTimeout(200)
  assert.deepEqual(await page.evaluate(()=>{
    const frame=document.querySelector('#service iframe'),rect=frame.getBoundingClientRect()
    return {innerW:frame.contentWindow.innerWidth,rectW:Math.round(rect.width)}
  }),{innerW:288,rectW:1536},`${engine} led=256x768 geometry`)
  await page.goto(origin+'/?led=0')
  await page.locator('#service iframe').waitFor()
  assert.equal(await page.evaluate(()=>document.body.hasAttribute('data-led-stretch')),false)
  assert.equal(await page.evaluate(()=>localStorage.getItem('neighbour-led-stretch')),null)

  assert.deepEqual(errors,[]);assert.deepEqual(outside,[])
 }finally{await context.close();await browser.close()}
}
;(async()=>{await run('chromium',chromium);await run('webkit',webkit);const result={passed:true,results,real_media_API_EP:0};if(process.env.LED_UI_RECEIPT)fs.writeFileSync(process.env.LED_UI_RECEIPT,JSON.stringify(result,null,2));console.log(JSON.stringify(result))})().catch(e=>{console.error(e);process.exitCode=1})
