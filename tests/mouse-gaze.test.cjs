const test = require('node:test')
const assert = require('node:assert/strict')
const path = require('node:path')
const { pathToFileURL } = require('node:url')

async function loadMouseGaze() {
  return import(pathToFileURL(path.resolve('deploy/cloud/web/mouse-gaze.js')).href)
}

function createFakeWindow({ reducedMotion = false } = {}) {
  const docListeners = new Map()
  const winListeners = new Map()
  let nextTimerId = 1
  const timers = new Map()
  let now = 1000

  const add = (map, type, fn) => {
    if (!map.has(type)) map.set(type, new Set())
    map.get(type).add(fn)
  }
  const remove = (map, type, fn) => {
    map.get(type)?.delete(fn)
  }

  const win = {
    innerWidth: 1000,
    innerHeight: 800,
    location: { origin: 'https://neighbour.test' },
    performance: { now: () => now },
    matchMedia: () => ({ matches: reducedMotion }),
    setInterval(fn, ms) {
      const id = nextTimerId++
      timers.set(id, { fn, ms })
      return id
    },
    clearInterval(id) {
      timers.delete(id)
    },
    addEventListener(type, fn) { add(winListeners, type, fn) },
    removeEventListener(type, fn) { remove(winListeners, type, fn) },
    document: {
      hidden: false,
      addEventListener(type, fn) { add(docListeners, type, fn) },
      removeEventListener(type, fn) { remove(docListeners, type, fn) },
    },
  }

  return {
    win,
    advance(ms) { now += ms },
    tickTimers() {
      for (const item of [...timers.values()]) item.fn()
    },
    emitDoc(type, event = {}) {
      for (const fn of [...(docListeners.get(type) || [])]) fn(event)
    },
    emitWin(type, event = {}) {
      for (const fn of [...(winListeners.get(type) || [])]) fn(event)
    },
  }
}

test('mapPointerToGaze maps right/left/top/bottom to avatar gaze coordinates', async () => {
  const { mapPointerToGaze } = await loadMouseGaze()
  assert.deepEqual(mapPointerToGaze(1000, 0, 1000, 800), { x: -1, y: -1 })
  assert.deepEqual(mapPointerToGaze(0, 800, 1000, 800), { x: 1, y: 1 })
  assert.deepEqual(mapPointerToGaze(500, 400, 1000, 800), { x: 0, y: 0 })
  assert.equal(mapPointerToGaze(10, 10, 0, 800), undefined)
})

test('installMouseGaze tracks pointer, yields to camera gaze, and cleans up on leave', async () => {
  const { installMouseGaze } = await loadMouseGaze()
  const env = createFakeWindow()
  const dispose = installMouseGaze(env.win)

  env.emitDoc('pointermove', { pointerType: 'mouse', clientX: 900, clientY: 100 })
  let gaze = env.win.__NEIGHBOUR_RESIDENT_GAZE__
  assert.equal(gaze.source, 'mouse')
  assert.ok(gaze.x < 0 && gaze.y < 0)

  // Camera gaze (without source: 'mouse') takes precedence while fresh
  env.advance(100)
  env.win.__NEIGHBOUR_RESIDENT_GAZE__ = Object.freeze({ x: 0.25, y: 0.25, at: env.win.performance.now() })
  env.emitDoc('pointermove', { pointerType: 'mouse', clientX: 100, clientY: 700 })
  assert.equal(env.win.__NEIGHBOUR_RESIDENT_GAZE__.x, 0.25)

  // Once camera gaze expires (>1200ms), mouse tracking resumes smoothly
  env.advance(1400)
  env.emitDoc('pointermove', { pointerType: 'mouse', clientX: 100, clientY: 700 })
  gaze = env.win.__NEIGHBOUR_RESIDENT_GAZE__
  assert.equal(gaze.source, 'mouse')
  assert.ok(gaze.x > 0 && gaze.y > 0)

  // Same-origin parent postMessage also updates gaze; foreign origin is ignored
  env.emitWin('message', { origin: 'https://evil.invalid', data: { type: 'neighbour-mouse-gaze', nx: 0, ny: 0 } })
  assert.notEqual(env.win.__NEIGHBOUR_RESIDENT_GAZE__.x, 1)
  env.emitWin('message', { origin: 'https://neighbour.test', data: { type: 'neighbour-mouse-gaze', nx: 0, ny: 0.5 } })
  assert.deepEqual({ x: env.win.__NEIGHBOUR_RESIDENT_GAZE__.x, y: env.win.__NEIGHBOUR_RESIDENT_GAZE__.y }, { x: 1, y: 0 })

  // Idle > 4000ms clears mouse gaze naturally
  env.advance(4500)
  env.tickTimers()
  assert.equal(env.win.__NEIGHBOUR_RESIDENT_GAZE__, undefined)

  // Leaving clears immediately
  env.emitDoc('pointermove', { pointerType: 'mouse', clientX: 500, clientY: 400 })
  assert.ok(env.win.__NEIGHBOUR_RESIDENT_GAZE__)
  env.emitDoc('pointerleave')
  assert.equal(env.win.__NEIGHBOUR_RESIDENT_GAZE__, undefined)

  dispose()
})

test('installMouseGaze respects prefers-reduced-motion', async () => {
  const { installMouseGaze } = await loadMouseGaze()
  const env = createFakeWindow({ reducedMotion: true })
  const dispose = installMouseGaze(env.win)
  env.emitDoc('pointermove', { pointerType: 'mouse', clientX: 900, clientY: 100 })
  assert.equal(env.win.__NEIGHBOUR_RESIDENT_GAZE__, undefined)
  dispose()
})
