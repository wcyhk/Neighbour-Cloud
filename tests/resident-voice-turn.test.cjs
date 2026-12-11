const test = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')

const ts = require(path.resolve('.vendor/airi/node_modules/typescript'))

function loadVoiceTurn() {
  const source = fs.readFileSync(path.resolve('airi_overlay/voice-turn.ts'), 'utf8')
  const js = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  }).outputText
  const mod = { exports: {} }
  const context = vm.createContext({
    exports: mod.exports,
    module: mod,
    Blob,
    Float32Array,
    ArrayBuffer,
    DataView,
    Math,
    Number,
    Promise,
    Set,
    Date,
    setTimeout,
    clearTimeout,
    console,
  })
  vm.runInContext(js, context)
  return mod.exports
}

test('VoiceTurn ignores exact silence, DC offset, and faint noise without transcribing', async () => {
  const { VoiceTurn } = loadVoiceTurn()
  let transcribed = 0
  let sent = 0
  const turn = new VoiceTurn(
    async () => {
      transcribed++
      return '幻覺文字'
    },
    async () => {
      sent++
    },
    0,
    1,
  )

  const exactSilence = new Float32Array(16000)
  const dcOffset = new Float32Array(16000).fill(0.05)
  const faintNoise = new Float32Array(16000)
  for (let i = 0; i < faintNoise.length; i++)
    faintNoise[i] = i % 2 === 0 ? 0.002 : -0.002

  for (const sample of [exactSilence, dcOffset, faintNoise]) {
    turn.ready(sample)
    await new Promise(resolve => setTimeout(resolve, 40))
  }

  assert.equal(transcribed, 0)
  assert.equal(sent, 0)
})

test('VoiceTurn forwards speech-like AC audio to transcribe and send', async () => {
  const { VoiceTurn } = loadVoiceTurn()
  const sentTexts = []
  let transcribed = 0
  const turn = new VoiceTurn(
    async () => {
      transcribed++
      return '你好呀'
    },
    async (text) => {
      sentTexts.push(text)
    },
    0,
    1,
  )

  const speech = new Float32Array(16000)
  for (let i = 0; i < speech.length; i++)
    speech[i] = 0.1 * Math.sin((2 * Math.PI * 220 * i) / 16000)

  turn.ready(speech)
  await new Promise(resolve => setTimeout(resolve, 40))

  assert.equal(transcribed, 1)
  assert.deepEqual(sentTexts, ['你好呀'])
})

test('VoiceTurn accepts softer real laptop speech above lowered energy floor', async () => {
  const { VoiceTurn } = loadVoiceTurn()
  const sentTexts = []
  let transcribed = 0
  const turn = new VoiceTurn(
    async () => {
      transcribed++
      return '唔該幫手'
    },
    async (text) => {
      sentTexts.push(text)
    },
    0,
    1,
  )

  const softSpeech = new Float32Array(16000)
  for (let i = 0; i < softSpeech.length; i++)
    softSpeech[i] = 0.012 * Math.sin((2 * Math.PI * 220 * i) / 16000)

  turn.ready(softSpeech)
  await new Promise(resolve => setTimeout(resolve, 40))

  assert.equal(transcribed, 1)
  assert.deepEqual(sentTexts, ['唔該幫手'])
})
