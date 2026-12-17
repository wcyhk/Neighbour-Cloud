const GAZE_KEY = '__NEIGHBOUR_RESIDENT_GAZE__'
const IDLE_EXPIRE_MS = 4000
const KEEPALIVE_MS = 400
const CAMERA_LOCK_MS = 1200

function clampUnit(value) {
  return Math.max(-1, Math.min(1, value))
}

export function mapPointerToGaze(clientX, clientY, width, height) {
  if (![clientX, clientY, width, height].every(Number.isFinite) || width <= 0 || height <= 0)
    return undefined
  return mapNormalizedToGaze(clientX / width, clientY / height)
}

export function mapNormalizedToGaze(nx, ny) {
  if (![nx, ny].every(Number.isFinite))
    return undefined
  return {
    x: clampUnit(1 - nx * 2),
    y: clampUnit(ny * 2 - 1),
  }
}

export function installMouseGaze(win = globalThis) {
  const doc = win.document
  if (!doc)
    return () => {}
  const reduced = typeof win.matchMedia === 'function' ? win.matchMedia('(prefers-reduced-motion: reduce)') : undefined
  if (reduced?.matches)
    return () => {}

  const nowFn = () => (typeof win.performance?.now === 'function' ? win.performance.now() : Date.now())
  let lastGaze
  let lastMoveAt = 0
  let keepaliveTimer
  let disposed = false

  function cameraActive(now) {
    const existing = Reflect.get(win, GAZE_KEY)
    return Boolean(
      existing
      && existing.source !== 'mouse'
      && Number.isFinite(existing.at)
      && now >= existing.at
      && now - existing.at <= CAMERA_LOCK_MS,
    )
  }

  function clearMouseGaze() {
    lastGaze = undefined
    if (keepaliveTimer) {
      win.clearInterval(keepaliveTimer)
      keepaliveTimer = undefined
    }
    const existing = Reflect.get(win, GAZE_KEY)
    if (existing?.source === 'mouse')
      Reflect.deleteProperty(win, GAZE_KEY)
  }

  function writeGaze(coords, now) {
    if (disposed || !coords || doc.hidden || reduced?.matches)
      return
    if (cameraActive(now))
      return
    lastGaze = coords
    lastMoveAt = now
    Reflect.set(win, GAZE_KEY, Object.freeze({ x: coords.x, y: coords.y, at: now, source: 'mouse' }))
    if (!keepaliveTimer) {
      keepaliveTimer = win.setInterval(() => {
        const nowTick = nowFn()
        if (disposed || doc.hidden || reduced?.matches || !lastGaze || nowTick - lastMoveAt > IDLE_EXPIRE_MS) {
          clearMouseGaze()
          return
        }
        if (cameraActive(nowTick))
          return
        Reflect.set(win, GAZE_KEY, Object.freeze({ x: lastGaze.x, y: lastGaze.y, at: nowTick, source: 'mouse' }))
      }, KEEPALIVE_MS)
    }
  }

  function onPointerMove(event) {
    if (event?.pointerType === 'touch')
      return
    const coords = mapPointerToGaze(event.clientX, event.clientY, win.innerWidth, win.innerHeight)
    if (coords)
      writeGaze(coords, nowFn())
  }

  function onMessage(event) {
    if (event.origin !== win.location?.origin)
      return
    if (event.data?.type !== 'neighbour-mouse-gaze')
      return
    if (event.data.clear) {
      clearMouseGaze()
      return
    }
    const coords = mapNormalizedToGaze(event.data.nx, event.data.ny)
    if (coords)
      writeGaze(coords, nowFn())
  }

  function onVisibilityChange() {
    if (doc.hidden)
      clearMouseGaze()
  }

  doc.addEventListener('pointermove', onPointerMove, { passive: true, capture: true })
  doc.addEventListener('pointerleave', clearMouseGaze)
  doc.addEventListener('visibilitychange', onVisibilityChange)
  win.addEventListener('blur', clearMouseGaze)
  win.addEventListener('message', onMessage)

  return () => {
    disposed = true
    clearMouseGaze()
    doc.removeEventListener('pointermove', onPointerMove, { capture: true })
    doc.removeEventListener('pointerleave', clearMouseGaze)
    doc.removeEventListener('visibilitychange', onVisibilityChange)
    win.removeEventListener('blur', clearMouseGaze)
    win.removeEventListener('message', onMessage)
  }
}
