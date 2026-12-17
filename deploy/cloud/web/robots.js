const frame = document.getElementById('robotConsoleFrame')
const status = document.getElementById('robotConsoleStatus')
const retry = document.getElementById('retryRobotConsole')
const boot = document.getElementById('robotBoot')
const offlineBox = document.getElementById('robotBridgeOffline')
let ready = false, timer
function pause() {
  if (ready) frame.contentWindow?.postMessage({ type: 'neighbour-robot-pause' }, location.origin)
}
function resume() {
  if (ready) frame.contentWindow?.postMessage({ type: 'neighbour-robot-resume' }, location.origin)
}
function connect() {
  clearTimeout(timer)
  ready = false
  if (offlineBox) offlineBox.hidden = true
  status.textContent = '正在載入控制台，沿用管理工作台登入…'
  retry.hidden = true
  window.dispatchEvent(new Event('cloud-robot-reset'))
  frame.hidden = false
  frame.inert = true
  frame.parentElement.classList.add('is-loading')
  boot.hidden = false
  frame.src = '/cloud/robots'
  timer = setTimeout(() => {
    if (!ready) {
      if (offlineBox) offlineBox.hidden = false
      status.textContent = '無法連接現場機械人控制台，請在現場電腦執行啟動檔，或下載下方開機啟動檔。'
      retry.hidden = false
    }
  }, 20000)
}
function read() {
  if (location.hash !== '#robots') { pause(); return }
  if (!frame.getAttribute('src')) connect()
  else resume()
}
retry.addEventListener('click', connect)
window.addEventListener('message', event => {
  if (event.origin !== location.origin || event.source !== frame.contentWindow) return
  if (event.data?.type === 'neighbour-robot-stage')
    status.textContent = '管理登入已核對，正在準備控制畫面…'
  if (event.data?.type === 'neighbour-robot-ready') {
    clearTimeout(timer)
    ready = true
    frame.inert = false
    frame.parentElement.classList.remove('is-loading')
    boot.hidden = true
    status.textContent = '控制台已載入，請選擇機體。'
    retry.hidden = false
    if (location.hash !== '#robots') pause()
    else resume()
  }
  if (event.data?.type === 'neighbour-robot-offline') {
    const isOffline = Boolean(event.data.offline)
    if (offlineBox) offlineBox.hidden = !isOffline
    if (isOffline) {
      status.textContent = '無法連接現場機械人控制台，請在現場電腦執行啟動檔，或下載下方開機啟動檔。'
      retry.hidden = false
    } else if (ready) {
      status.textContent = '控制台已載入，請選擇機體。'
    }
  }
  if (event.data?.type === 'neighbour-robot-error') {
    clearTimeout(timer)
    if (offlineBox) offlineBox.hidden = false
    status.textContent = '管理登入未能核對，請重新進入管理工作台。'
    retry.hidden = false
  }
  if (event.data?.type === 'neighbour-robot-size' && Number.isFinite(event.data.height))
    frame.style.height = Math.max(620, Math.min(1600, event.data.height + 12)) + 'px'
})
window.addEventListener('hashchange', read)
window.addEventListener('pagehide', pause)
document.addEventListener('visibilitychange', () => {
  if (document.hidden) pause()
  else if (location.hash === '#robots') resume()
})
void read()
