import { cloudFetch } from '/cloud/admin-request.js'

const card = document.getElementById('visitorAnalyticsCard')
if (card) {
  const rangeSelect = document.getElementById('visitorRange')
  const refreshButton = document.getElementById('visitorRefresh')
  const statusNode = document.getElementById('visitorStatus')
  const summaryNode = document.getElementById('visitorSummary')
  const hourlyNode = document.getElementById('visitorHourly')
  const rowsNode = document.getElementById('visitorRows')
  const secStatusNode = document.getElementById('securityStatus')
  const secSummaryNode = document.getElementById('securitySummary')
  const secRowsNode = document.getElementById('securityRows')
  const secExportCsvBtn = document.getElementById('securityExportCsv')
  const secExportJsonBtn = document.getElementById('securityExportJson')
  let loading = false
  let editingDevice = ''

  const el = (tag, text, className) => {
    const node = document.createElement(tag)
    if (text !== undefined) node.textContent = text
    if (className) node.className = className
    return node
  }

  const panelVisible = () => {
    const panel = document.getElementById('panel-usage')
    return Boolean(panel && !panel.hidden && !document.hidden)
  }

  function buildQuery() {
    const raw = rangeSelect?.value || 'days:1'
    if (raw.startsWith('date:'))
      return `date=${encodeURIComponent(raw.slice(5))}&limit=200`
    const days = Number(raw.startsWith('days:') ? raw.slice(5) : 1)
    return `days=${Number.isInteger(days) && days >= 1 && days <= 90 ? days : 1}&limit=200`
  }

  function syncDateOptions(dates) {
    if (!rangeSelect || !Array.isArray(dates)) return
    const current = rangeSelect.value
    const fixed = [
      ['days:1', '今日'],
      ['days:7', '最近 7 日'],
      ['days:30', '最近 30 日'],
      ['days:90', '最近 90 日'],
    ]
    rangeSelect.replaceChildren(
      ...fixed.map(([value, label]) => {
        const opt = el('option', label)
        opt.value = value
        return opt
      }),
      ...dates.slice(0, 90).map((day) => {
        const opt = el('option', `指定日期：${day}`)
        opt.value = `date:${day}`
        return opt
      }),
    )
    if ([...rangeSelect.options].some(opt => opt.value === current))
      rangeSelect.value = current
  }

  function renderSummary(summary) {
    const items = [
      ['總訪問', `${summary?.total_visits ?? 0} 次`],
      ['獨立裝置', `${summary?.unique_devices ?? 0} 台`],
      ['居民訪問', `${summary?.resident_visits ?? 0} 次`],
      ['管理員訪問', `${summary?.staff_visits ?? 0} 次`],
      ['Windows 安裝版', `${summary?.windows_installer_visits ?? 0} 次`],
    ]
    summaryNode.replaceChildren(...items.map(([label, value]) => {
      const box = el('div', undefined, 'visitor-metric')
      box.append(el('span', label), el('strong', value))
      return box
    }))
  }

  function renderHourly(hourly) {
    const active = Array.isArray(hourly) ? hourly.filter(item => item.count > 0) : []
    if (!active.length) {
      hourlyNode.replaceChildren(el('span', '此範圍暫無分時訪問紀錄。', 'service-muted'))
      return
    }
    hourlyNode.replaceChildren(
      el('strong', '香港時間分時統計：'),
      ...active.map(item => el('span', `${String(item.hour).padStart(2, '0')}時 ${item.count}次`, 'visitor-hour-chip')),
    )
  }

  async function saveDeviceLabel(deviceId, label) {
    statusNode.textContent = '正在儲存裝置名稱…'
    try {
      const response = await cloudFetch(`/api/v1/service-desk/visitors/devices/${encodeURIComponent(deviceId)}`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ label }),
        signal: AbortSignal.timeout(10000),
      })
      if (!response.ok) throw new Error('save_failed')
      editingDevice = ''
      await loadVisitors(true)
    }
    catch {
      statusNode.textContent = '裝置名稱未能儲存，請稍後再試。'
    }
  }

  function renderRows(events) {
    if (!Array.isArray(events) || !events.length) {
      const tr = el('tr')
      const td = el('td', '此範圍暫無訪客訪問紀錄。')
      td.colSpan = 5
      tr.append(td)
      rowsNode.replaceChildren(tr)
      return
    }
    rowsNode.replaceChildren(...events.map((item) => {
      const tr = el('tr')
      const timeCell = el('td', item.at_hkt || '')
      const roleText = item.role === 'staff' ? (item.actor || '管理員') : (item.area === 'led' ? '居民（LED直屏）' : '居民')
      const roleCell = el('td')
      roleCell.append(el('strong', roleText), el('small', item.channel_label || '網頁版'))

      const deviceCell = el('td', undefined, 'visitor-device-cell')
      const devId = item.device_id || ''
      const displayName = item.display_name || devId
      if (editingDevice && editingDevice === devId) {
        const form = el('form', undefined, 'visitor-rename-form')
        const input = el('input')
        input.type = 'text'
        input.maxLength = 40
        input.placeholder = '輸入裝置名稱（留空清除）'
        input.value = item.device_label || item.host_name || ''
        input.setAttribute('aria-label', `為 ${devId} 設定裝置名稱`)
        const saveBtn = el('button', '儲存')
        saveBtn.type = 'submit'
        const cancelBtn = el('button', '取消')
        cancelBtn.type = 'button'
        cancelBtn.addEventListener('click', () => { editingDevice = ''; renderRows(events) })
        form.addEventListener('submit', (event) => {
          event.preventDefault()
          void saveDeviceLabel(devId, input.value)
        })
        form.append(input, saveBtn, cancelBtn)
        deviceCell.append(form)
      }
      else {
        deviceCell.append(el('strong', displayName))
        if (displayName !== devId)
          deviceCell.append(el('small', devId))
        if (devId) {
          const btn = el('button', item.device_label ? '改名' : '命名')
          btn.type = 'button'
          btn.addEventListener('click', () => { editingDevice = devId; renderRows(events) })
          deviceCell.append(btn)
        }
      }

      const modelCell = el('td', item.device_summary || `${item.os || ''} · ${item.browser || ''}`)
      const ipCell = el('td', item.ip || 'unknown')
      tr.append(timeCell, roleCell, deviceCell, modelCell, ipCell)
      return tr
    }))
  }

  function buildSecurityQuery() {
    const raw = rangeSelect?.value || 'days:7'
    if (raw.startsWith('date:'))
      return 'days=90&limit=100'
    const days = Number(raw.startsWith('days:') ? raw.slice(5) : 7)
    return `days=${Number.isInteger(days) && days >= 1 && days <= 90 ? days : 7}&limit=100`
  }

  function renderSecuritySummary(summary) {
    if (!secSummaryNode) return
    const topIp = Array.isArray(summary?.top_ips) && summary.top_ips.length
      ? `${summary.top_ips[0].ip} (${summary.top_ips[0].blocked_requests})`
      : '無'
    const items = [
      ['異常事件', `${summary?.total_incidents ?? 0} 宗`],
      ['已攔截請求', `${summary?.total_blocked_requests ?? 0} 次`],
      ['涉及來源 IP', `${summary?.unique_ips ?? 0} 個`],
      ['最高頻來源', topIp],
    ]
    secSummaryNode.replaceChildren(...items.map(([label, value]) => {
      const box = el('div', undefined, 'visitor-metric')
      box.append(el('span', label), el('strong', value))
      return box
    }))
  }

  function renderSecurityRows(events) {
    if (!secRowsNode) return
    if (!Array.isArray(events) || !events.length) {
      const tr = el('tr')
      const td = el('td', '此範圍暫無限流或異常認證攔截紀錄。')
      td.colSpan = 5
      tr.append(td)
      secRowsNode.replaceChildren(tr)
      return
    }
    secRowsNode.replaceChildren(...events.map((item) => {
      const tr = el('tr')
      const timeCell = el('td', item.at_hkt || item.at_utc || '')
      const ruleCell = el('td')
      ruleCell.append(el('strong', item.rule || 'unknown'), el('small', `${item.method || ''} ${item.path || ''}`.trim()))
      const countCell = el('td', `${item.blocked_count ?? 1} 次`)
      const ipCell = el('td', item.ip || 'unknown')
      const traceText = [
        item.cf_ray ? `CF-Ray: ${item.cf_ray}` : '',
        item.cf_country ? `地區: ${item.cf_country}` : '',
        item.xff_chain ? `XFF: ${item.xff_chain}` : '',
        item.user_agent || '',
      ].filter(Boolean).join(' · ')
      const traceCell = el('td', traceText || '—')
      tr.append(timeCell, ruleCell, countCell, ipCell, traceCell)
      return tr
    }))
  }

  async function loadVisitors(force = false) {
    if (loading || (!force && !panelVisible())) return
    loading = true
    if (refreshButton) refreshButton.disabled = true
    statusNode.textContent = '正在載入訪客統計…'
    try {
      const [visRes, secRes] = await Promise.allSettled([
        cloudFetch(`/api/v1/service-desk/visitors?${buildQuery()}`, {
          signal: AbortSignal.timeout(12000),
        }),
        secRowsNode
          ? cloudFetch(`/api/v1/service-desk/security/rate-limits?${buildSecurityQuery()}`, {
              signal: AbortSignal.timeout(12000),
            })
          : Promise.resolve(null),
      ])
      if (visRes.status !== 'fulfilled' || !visRes.value?.ok)
        throw new Error('visitors_unavailable')
      const data = await visRes.value.json()
      syncDateOptions(data.available_dates)
      renderSummary(data.summary)
      renderHourly(data.hourly)
      renderRows(data.events)
      statusNode.textContent = data.offline && data.notice
        ? data.notice
        : `保留 ${data.retention_days ?? 90} 日 · 已顯示最近 ${Array.isArray(data.events) ? data.events.length : 0} 筆紀錄`

      if (secRowsNode && secStatusNode) {
        if (secRes.status === 'fulfilled' && secRes.value?.ok) {
          const secData = await secRes.value.json()
          renderSecuritySummary(secData.summary)
          renderSecurityRows(secData.events)
          secStatusNode.textContent = secData.offline && secData.notice
            ? secData.notice
            : `保留 ${secData.retention_days ?? 90} 日 · 已顯示最近 ${Array.isArray(secData.events) ? secData.events.length : 0} 宗異常事件`
        }
        else {
          secStatusNode.textContent = '異常流量紀錄暫時未能載入。'
        }
      }
    }
    catch {
      statusNode.textContent = '訪客統計暫時未能載入，請稍後再試。'
    }
    finally {
      loading = false
      if (refreshButton) refreshButton.disabled = false
    }
  }

  async function exportEvidence(ext) {
    if (!secStatusNode) return
    const btn = ext === 'csv' ? secExportCsvBtn : secExportJsonBtn
    if (btn) btn.disabled = true
    secStatusNode.textContent = `正在產生防竄改取證 ${ext.toUpperCase()}…`
    try {
      const response = await cloudFetch(`/api/v1/service-desk/security/evidence.${ext}?${buildSecurityQuery()}`, {
        signal: AbortSignal.timeout(15000),
      })
      if (!response.ok) throw new Error('export_failed')
      const blob = await response.blob()
      const stamp = new Date().toISOString().slice(0, 10)
      const url = URL.createObjectURL(blob)
      const link = document.createElement('a')
      link.href = url
      link.download = `neighbour-security-evidence-${stamp}.${ext}`
      document.body.append(link)
      link.click()
      link.remove()
      URL.revokeObjectURL(url)
      secStatusNode.textContent = `已匯出取證報告（neighbour-security-evidence-${stamp}.${ext}）。`
    }
    catch {
      secStatusNode.textContent = '目前未能匯出取證報告，請確認已連線雲端並稍後再試。'
    }
    finally {
      if (btn) btn.disabled = false
    }
  }

  secExportCsvBtn?.addEventListener('click', () => void exportEvidence('csv'))
  secExportJsonBtn?.addEventListener('click', () => void exportEvidence('json'))
  rangeSelect?.addEventListener('change', () => void loadVisitors(true))
  refreshButton?.addEventListener('click', () => void loadVisitors(true))
  window.addEventListener('hashchange', () => queueMicrotask(() => void loadVisitors()))
  document.addEventListener('visibilitychange', () => {
    if (panelVisible()) void loadVisitors()
  })
  if (panelVisible())
    void loadVisitors()
}
