<script setup lang="ts">
import type { ChatProvider } from '@xsai-ext/providers/utils'

import { useAudioContext, useSpeakingStore } from '@proj-airi/stage-ui/stores/audio'
import { useLLM } from '@proj-airi/stage-ui/stores/llm'
import { useAiriCardStore, useConsciousnessStore, useSpeechStore } from '@proj-airi/stage-ui/stores/modules'
import { useProvidersStore } from '@proj-airi/stage-ui/stores/providers'
import { useSpeechOutputControlStore } from '@proj-airi/stage-ui/stores/speech-output-control'
import { useSpeechRuntimeStore } from '@proj-airi/stage-ui/stores/speech-runtime'
import { storeToRefs } from 'pinia'
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from 'vue'

import ResidentConversationState from './resident-conversation-state.vue'

import { createResidentApi } from './resident-api.js'
import { ResidentGaze } from './resident-gaze.js'
import { isMascotLedMode, residentConversationGesture, residentGesture, residentSpeechGesture, shouldResidentWelcome } from './resident-gestures.js'
import { ResidentIdle } from './resident-idle.js'
import { ResidentPcm, ResidentTiming } from './resident-pcm.js'
import { createResidentTextFilter, readResidentReply, residentMessageParts, residentPlainText, residentSpeechText } from './resident-response.js'
import { ResidentSession } from './resident-session.js'
import { residentUiPhase } from './resident-ui-state.js'

const props = defineProps<{ listening: boolean, voiceUnavailable?: boolean, voiceRecovering?: boolean, inputStatus?: string }>()
const emit = defineEmits<{ microphone: [], endSession: [], speaking: [boolean] }>()
const cloudResident = Reflect.get(globalThis, '__NEIGHBOUR_CLOUD__') === true
const presentation = Reflect.get(globalThis, '__NEIGHBOUR_PRESENTATION__') || {}
const creditInHeader = ref(false)
const runtimePreferences = cloudResident ? presentation.airi?.runtime : undefined
const hubOrigin = cloudResident || Reflect.get(globalThis, '__NEIGHBOUR_REMOTE__') === true ? location.origin : 'http://127.0.0.1:8000'
const residentApi = createResidentApi({
  cloud: cloudResident,
  transport: () => {
    const selected = Reflect.get(globalThis, '__NEIGHBOUR_CLOUD_TRANSPORT__')
    return selected && typeof selected.fetch === 'function' ? selected : undefined
  },
})
const draft = ref('')
const messages = ref<{ role: string, content: string }[]>([])
const busy = ref(false)
const status = ref('可以直接講，或者打字同我傾。')
const followupNotice = ref('')
const gazeState = ref('off')
const casePhotoTarget = ref<{ id: string, number: number }>()
const photoPreview = ref('')
const photoStatus = ref('')
const photoBusy = ref(false)
const photoDialog = ref<HTMLDialogElement>()
let previewCaseId = ''
let photoStartedCamera = false
let gaze: ResidentGaze | undefined
let avatarVisible = window.parent === window
let avatarMounted = Reflect.get(globalThis, '__NEIGHBOUR_AVATAR_READY__') === true
let entranceGreeted = false
let lastWelcome = performance.now()
let lastActivity = performance.now()
let welcomeTimer: ReturnType<typeof setInterval> | undefined
let automaticCameraAttempted = false
let resumeCameraOnVisible = false
function startDefaultInteraction() {
  if (!cloudResident || !gaze || !avatarVisible || !avatarMounted || document.hidden
    || new URLSearchParams(location.search).get('settings') === '1' || automaticCameraAttempted) {
    return
  }
  automaticCameraAttempted = true
  void gaze.start(true)
}
function toggleGaze() {
  resumeCameraOnVisible = false
  automaticCameraAttempted = true
  if (['off', 'unavailable'].includes(gazeState.value))
    void gaze?.start(true)
  else
    gaze?.stop()
}
const transcript = ref<HTMLElement>()
const speechRuntime = useSpeechRuntimeStore()
const consciousness = useConsciousnessStore()
const providers = useProvidersStore()
const airiCard = useAiriCardStore()
const llm = useLLM()
const speechSettings = useSpeechStore()
const speechOutput = useSpeechOutputControlStore()
const { nowSpeaking } = storeToRefs(useSpeakingStore())
const { audioContext: residentAudioContext } = useAudioContext()
function setAudioSession(withMic: boolean) {
  try {
    const session = (navigator as Navigator & { audioSession?: { type?: string } }).audioSession
    if (session)
      session.type = withMic || props.listening ? 'play-and-record' : 'playback'
  }
  catch { /* AudioSession API is optional outside iOS/iPadOS Safari. */ }
}
function unlockResidentAudio(withMic = false) {
  setAudioSession(withMic)
  const ctx = residentAudioContext
  if (!ctx || ctx.state === 'closed')
    return
  try {
    if (ctx.state !== 'running') {
      void ctx.resume().catch(() => {})
      const source = ctx.createBufferSource()
      source.buffer = ctx.createBuffer(1, 1, ctx.sampleRate || 24000)
      source.connect(ctx.destination)
      source.start(0)
    }
  }
  catch { /* Keep resident text chat usable if browser audio stays locked. */ }
}
function onMicrophoneClick() {
  unlockResidentAudio(!props.listening)
  emit('microphone')
}
watch(() => props.listening, listening => setAudioSession(listening))
const speechActive = ref(false)
const conversationPhase = computed(() => residentUiPhase({
  busy: busy.value,
  streaming: messages.value.at(-1)?.role === 'assistant',
  preparingSpeech: speechActive.value,
  speaking: nowSpeaking.value,
  status: status.value,
}))
let activeCare = false
let activeGesture: ReturnType<typeof residentConversationGesture> = 'speaking'
watch(nowSpeaking, active => residentSpeechGesture(active, activeCare, activeGesture), { flush: 'sync' })
watch(speechActive, (active) => {
  if (active)
    residentGesture(activeCare ? 'care' : activeGesture)
})
const inputControllers = new Set<AbortController>()
let speechIntent: ReturnType<typeof speechRuntime.openIntent> | undefined
let speechStartTimer: ReturnType<typeof setTimeout> | undefined
let speechHealthTimer: ReturnType<typeof setTimeout> | undefined
let speechDidStart = false
let speechFailed = false
let pcmPlayer: ResidentPcm | undefined
let turnTiming: ResidentTiming | undefined
const inactivity = new ResidentIdle(reset, { timeoutMs: (runtimePreferences?.memory?.idle_seconds ?? 180) * 1000 })
const session = new ResidentSession(async (body: unknown, signal: AbortSignal, onDelta: (text: string) => void) => {
  const deadline = AbortSignal.any([signal, AbortSignal.timeout(150000)])
  const selected = { provider: consciousness.activeProvider, model: consciousness.activeModel || consciousness.customModelName }
  const residentBody = body as { session_id?: string, submission_id?: string, messages: { role: string, content: string }[] }
  const history = residentBody.messages.map(message => message.role === 'assistant' ? { ...message, content: residentPlainText(message.content) } : message).filter(message => message.content.trim())
  const response = await residentApi.chat({ ...(body as object), messages: history, airi_system_prompt: Reflect.get(globalThis, '__NEIGHBOUR_CLOUD__') === true ? '' : String(airiCard.systemPrompt || '').slice(0, 4000) }, deadline)
  if (response.ok && response.headers?.get('content-type')?.includes('application/json')) {
    const plan = await response.clone().json()
    if (!deadline.aborted && plan.followup?.delivered === true && /^[a-f0-9]{32}$/.test(plan.followup.id)
      && Number.isSafeInteger(plan.followup.case_number)) {
      if (casePhotoTarget.value?.id !== plan.followup.id)
        cancelPhoto()
      casePhotoTarget.value = { id: plan.followup.id, number: plan.followup.case_number }
    }
    if (!deadline.aborted && typeof plan.followup?.notice === 'string')
      followupNotice.value = plan.followup.notice.slice(0, 350)
    if (plan.object === 'resident.plan') {
      if (residentApi.cloud) {
        const completion = await residentApi.completePlan(plan, {
          sessionId: residentBody.session_id || '',
          turnId: residentBody.submission_id || '',
        }, deadline)
        return readResidentReply(completion, onDelta, deadline)
      }
      if (!selected.provider || !selected.model)
        throw new Error('請先在 AIRI 選擇對話供應商及模型。')
      const provider = await providers.getProviderInstance<ChatProvider>(selected.provider)
      let answer = ''
      let pending = ''
      let received = 0
      const textFilter = createResidentTextFilter()
      await llm.stream(selected.model, provider, [{ role: 'system', content: `${plan.system_prompt}\n居民畫面只輸出自然、可直接朗讀的對話文字，不輸出 ACT、DELAY 或其他角色控制標記。` }, ...plan.messages], {
        headers: String(providers.getProviderConfig(selected.provider)?.baseUrl).replace(/\/+$/, '') === 'http://127.0.0.1:8000/api/v1/resident/model/v1'
          ? { 'X-Resident-Session': residentBody.session_id || '', 'X-Resident-Turn': residentBody.submission_id || '' }
          : undefined,
        supportsTools: false,
        abortSignal: deadline,
        onStreamEvent(event) {
          if (event.type !== 'text-delta' || !event.text || deadline.aborted)
            return
          received += event.text.length
          if (received > 4000)
            throw new Error('resident_reply_too_long')
          const clean = textFilter.push(event.text)
          answer += clean
          pending += clean
          let match: RegExpMatchArray | null
          while ((match = pending.match(/^[\s\S]*?[。！？!?\n]/))) {
            onDelta(match[0])
            pending = pending.slice(match[0].length)
          }
        },
      })
      if (deadline.aborted)
        throw new Error('resident_cancelled')
      const tail = textFilter.finish()
      answer += tail
      pending += tail
      if (!answer.trim())
        throw new Error('resident_reply_invalid')
      if (pending)
        onDelta(pending)
      return answer.trim()
    }
  }
  return readResidentReply(response, onDelta, deadline)
}, { maxMessages: runtimePreferences?.memory?.context_messages ?? 60, maxCharacters: runtimePreferences?.memory?.context_characters ?? 16000 })
function cancelPhoto() {
  photoPreview.value = ''
  previewCaseId = ''
  photoDialog.value?.close()
  if (photoStartedCamera)
    gaze?.stop()
  photoStartedCamera = false
}
async function prepareCasePhoto() {
  const target = casePhotoTarget.value
  if (!target || photoBusy.value)
    return
  const generation = session.generation
  photoBusy.value = true
  try {
    if (['off', 'unavailable'].includes(gazeState.value)) {
      photoStartedCamera = true
      await gaze?.start()
    }
    if (generation !== session.generation || target.id !== casePhotoTarget.value?.id) {
      cancelPhoto()
      return
    }
    photoPreview.value = gaze?.capturePreview() || ''
    previewCaseId = target.id
    await nextTick()
    photoDialog.value?.showModal()
  }
  catch { photoStatus.value = '鏡頭未準備好；可以稍後再試，文字個案已保留。' }
  finally { photoBusy.value = false }
}
async function confirmCasePhoto() {
  if (photoBusy.value || !photoPreview.value || casePhotoTarget.value?.id !== previewCaseId)
    return
  const generation = session.generation
  const controller = new AbortController()
  inputControllers.add(controller)
  photoBusy.value = true
  try {
    const reply = await residentApi.uploadCasePhoto({ session_id: session.sessionId, case_id: previewCaseId, jpeg: photoPreview.value.split(',')[1], consent: true, purpose: 'case-followup-v1' }, AbortSignal.any([controller.signal, AbortSignal.timeout(15000)]))
    if (!reply.ok || (await reply.json()).stored !== true)
      throw new Error('case_photo_not_confirmed')
    if (generation === session.generation) {
      photoStatus.value = '相片已附上個案，只供職員跟進；個案完成後 90 日清除。'
      cancelPhoto()
    }
  }
  catch {
    if (generation === session.generation)
      photoStatus.value = '暫時未能確認相片已儲存；可再確認一次，文字個案仍保留。'
  }
  finally {
    inputControllers.delete(controller)
    photoBusy.value = false
  }
}
function clearAudio() {
  if (pcmPlayer)
    nowSpeaking.value = false
  pcmPlayer?.cancel()
  pcmPlayer = undefined
  clearTimeout(speechStartTimer)
  clearTimeout(speechHealthTimer)
  speechIntent?.cancel('resident-session-ended')
  if (speechIntent)
    speechOutput.requestStopSpeaking('manual-chat')
  speechIntent = undefined
  speechActive.value = false
  speechDidStart = false
  emit('speaking', false)
}
watch(nowSpeaking, (value) => {
  if (!speechIntent)
    return
  if (value) {
    speechDidStart = true
    turnTiming?.mark('first_audio_scheduled')
    void turnTiming?.report()
    clearTimeout(speechStartTimer)
    clearTimeout(speechHealthTimer)
    speechActive.value = true
    status.value = '正在朗讀…'
    emit('speaking', true)
  }
  else if (speechDidStart) {
    turnTiming?.mark('audio_complete')
    void turnTiming?.report()
    speechActive.value = false
    status.value = '我喺度，你慢慢講。'
    emit('speaking', false)
  }
})
watch(() => speechOutput.latestStopRequest, (value) => {
  if (!value || !pcmPlayer)
    return
  pcmPlayer.cancel()
  nowSpeaking.value = false
  speechActive.value = false
  emit('speaking', false)
  status.value = '已停止朗讀，文字保留。'
})
function cancelWaiting() {
  const current = draft.value.trim() ? draft.value : [...messages.value].reverse().find(message => message.role === 'user')?.content || ''
  turnTiming?.mark('cancelled')
  void turnTiming?.report()
  session.cancelPending()
  clearAudio()
  draft.value = current
  messages.value = [...session.history]
  busy.value = false
  status.value = '已停止等候，內容已保留；已送達的個案仍會由職員跟進。'
}
function reset() {
  cancelPhoto()
  casePhotoTarget.value = undefined
  photoStatus.value = ''
  if (!gaze?.hands)
    gaze?.stop()
  activeCare = false
  activeGesture = 'speaking'
  residentGesture('greeting')
  lastWelcome = performance.now()
  followupNotice.value = ''
  inactivity.stop()
  session.reset()
  cancelTranscription()
  messages.value = []
  draft.value = ''
  busy.value = false
  clearAudio()
  speechFailed = false
  status.value = '已結束今次服務。你好，下一位有咩需要？'
  emit('endSession')
  if (residentApi.cloud)
    window.dispatchEvent(new Event('estate:resident-session-ended'))
}
function touch() {
  lastActivity = performance.now()
  inactivity.touch()
}
function beginSpeech() {
  if (residentApi.cloud)
    return
  clearAudio()
  speechFailed = false
  if (!speechRuntime.isHost()) {
    status.value = '語音暫時未準備好；你仍可閱讀文字，稍後再按朗讀。'
    return
  }
  const intent = speechRuntime.openIntent({ ownerId: 'estate-resident', behavior: 'queue' })
  speechIntent = intent
  speechActive.value = true
  emit('speaking', true)
  status.value = '正在準備朗讀…'
  const started = Date.now()
  async function checkSpeechStatus() {
    if (speechIntent !== intent || speechDidStart)
      return
    try {
      const response = await fetch('http://127.0.0.1:8765/health', {
        cache: 'no-store',
        credentials: 'omit',
        redirect: 'error',
        signal: AbortSignal.timeout(2500),
      })
      if (response.ok) {
        const health = await response.json()
        const failure = health.tts_cloud_last_error
        if (speechIntent === intent && !speechDidStart && failure?.at_ms >= started) {
          clearAudio()
          speechFailed = true
          status.value = failure.reason === 'rate_limited'
            ? 'Google 語音暫時受額度限制，文字已保留；稍後可以再試朗讀。'
            : 'Google 語音暫時未能合成，文字已保留；稍後可以再試朗讀。'
          return
        }
      }
    }
    catch { /* Keep the bounded playback timer if local status is unavailable. */ }
    if (speechIntent === intent && !speechDidStart)
      speechHealthTimer = setTimeout(checkSpeechStatus, 1000)
  }
  const speechConfig = providers.getProviderConfig(speechSettings.activeSpeechProvider)
  if (speechSettings.activeSpeechProvider === 'openai-compatible-audio-speech'
    && /^http:\/\/(?:127\.0\.0\.1|localhost):8765\//.test(String(speechConfig?.baseUrl || ''))
    && ['resident-yue', 'HKSoft'].includes(speechSettings.activeSpeechVoiceId)) {
    speechHealthTimer = setTimeout(checkSpeechStatus, 1000)
  }
  speechStartTimer = setTimeout(() => {
    if (speechIntent === intent && !speechDidStart) {
      clearAudio()
      status.value = '語音暫時未能播放；文字已保留，可以繼續傾談。'
    }
  }, 20000)
  return intent
}
async function sendMessage(text = draft.value, voice = true, inputEndedAt?: number) {
  if (voice)
    unlockResidentAudio(props.listening)
  inactivity.check()
  text = text.trim()
  if (!text || busy.value)
    return
  touch()
  cancelTranscription()
  clearAudio()
  speechFailed = false
  const epoch = session.generation
  activeGesture = residentConversationGesture(text)
  activeCare = activeGesture === 'care'
  residentGesture(activeCare ? 'care' : 'listen')
  busy.value = true
  messages.value = [...session.history, { role: 'user', content: text }]
  status.value = '我聽緊，等我整理一下…'
  turnTiming = new ResidentTiming(undefined, inputEndedAt, residentApi.timing)
  if (inputEndedAt !== undefined) {
    turnTiming.mark('asr_ready')
    void turnTiming.report()
  }
  const timing = turnTiming
  let partial = ''
  const pendingStatus = setTimeout(() => {
    if (epoch === session.generation && !partial && !speechActive.value)
      status.value = '我仲喺度整理，你講嘅內容會保留。'
  }, 4000)
  let intent: ReturnType<typeof speechRuntime.openIntent> | undefined
  try {
    const answer = await session.send(text, 'voice', (delta: string) => {
      const first = !partial
      timing.mark('first_text')
      void timing.report()
      partial += delta
      const selected = activeCare ? 'care' : residentConversationGesture(text, partial)
      if (first || selected !== activeGesture) {
        activeGesture = selected
        activeCare = selected === 'care'
        if (nowSpeaking.value)
          residentSpeechGesture(true, activeCare, activeGesture)
        else
          residentGesture(activeGesture)
      }
      messages.value = [...session.history, { role: 'user', content: text }, { role: 'assistant', content: partial }]
      if (voice) {
        const cfg = providers.getProviderConfig(speechSettings.activeSpeechProvider)
        const nativePcm = speechSettings.activeSpeechProvider === 'openai-compatible-audio-speech'
          && /^http:\/\/(?:127\.0\.0\.1|localhost):8765\//.test(String(cfg?.baseUrl || ''))
          && speechSettings.activeSpeechVoiceId === 'zh-HK-HiuMaanNeural'
        const pcm = residentApi.cloud || (speechRuntime.isHost() && nativePcm)
        if (pcm) {
          if (!pcmPlayer) {
            clearAudio()
            speechActive.value = true
            emit('speaking', true)
            status.value = '正在準備朗讀…'
            const player = new ResidentPcm({
              ...residentApi.pcm,
              context: residentAudioContext,
              started: () => {
                if (pcmPlayer === player) {
                  nowSpeaking.value = true
                  timing.mark('first_audio_scheduled')
                  void timing.report()
                  status.value = '正在朗讀…'
                }
              },
              failed: () => {
                if (pcmPlayer === player) {
                  nowSpeaking.value = false
                  speechActive.value = false
                  speechFailed = true
                  emit('speaking', false)
                  status.value = '語音暫時未能完成朗讀，文字已保留。'
                }
              },
              ended: () => {
                timing.mark('audio_complete')
                void timing.report()
                if (pcmPlayer === player) {
                  nowSpeaking.value = false
                  speechActive.value = false
                  emit('speaking', false)
                  status.value = '我喺度，你慢慢講。'
                }
              },
            })
            pcmPlayer = player
          }
          pcmPlayer.write(residentSpeechText(delta))
        }
        else if (!residentApi.cloud) {
          if (!intent)
            intent = beginSpeech()
          intent?.writeLiteral(residentSpeechText(delta))
        }
        else {
          speechFailed = true
          status.value = '語音暫時未準備好；文字已保留。'
        }
      }
      void nextTick(() => transcript.value?.scrollTo({ top: transcript.value.scrollHeight }))
    })
    if (epoch !== session.generation || answer === null)
      return
    messages.value = [...session.history]
    intent?.end()
    pcmPlayer?.end()
    timing.mark('response_complete')
    void timing.report()
    draft.value = ''
    if (!speechActive.value && !speechFailed)
      status.value = '我喺度，你慢慢講。'
    await nextTick()
    transcript.value?.scrollTo({ top: transcript.value.scrollHeight, behavior: 'smooth' })
  }
  catch {
    if (epoch !== session.generation)
      return
    timing.mark('failed')
    void timing.report()
    clearAudio()
    draft.value = text
    messages.value = [...session.history]
    status.value = '剛才未能完成回覆，內容仍保留，可以再傳送一次。'
  }
  finally {
    clearTimeout(pendingStatus)
    if (epoch === session.generation)
      busy.value = false
  }
}
function cancelTranscription() {
  for (const controller of inputControllers)
    controller.abort()
  inputControllers.clear()
}
async function transcribeAudio(audio: Blob) {
  if (!residentApi.cloud)
    throw new Error('cloud_transcription_only')
  // Input may warm locally behind the launch screen. Do not send background
  // speech or spend ASR quota before the parent actually reveals this resident.
  if (!avatarVisible)
    return ''
  touch()
  const epoch = session.generation
  const controller = new AbortController()
  inputControllers.add(controller)
  try {
    const text = await residentApi.transcribe(audio, {
      sessionId: session.sessionId,
      inputId: crypto.randomUUID().replaceAll('-', ''),
    }, controller.signal)
    if (epoch !== session.generation || controller.signal.aborted)
      throw new Error('resident_transcription_cancelled')
    if (!text.trim())
      status.value = '未辨識到清楚內容；等朗讀完再講，或者先打字同我傾。'
    if (text.trim() && runtimePreferences?.hearing?.auto_send === false) {
      touch()
      draft.value = text
      status.value = '已放入輸入框；你可以核對後按傳送。'
      return ''
    }
    return text
  }
  catch {
    if (epoch === session.generation && !controller.signal.aborted)
      status.value = '剛才未能辨識清楚，你可以再講一次，或者先打字同我傾。'
    throw new Error('resident_transcription_unavailable')
  }
  finally {
    inputControllers.delete(controller)
  }
}
defineExpose({ sendMessage, transcribeAudio })
function acknowledgeReady(event?: MessageEvent) {
  if (event && (event.origin !== hubOrigin || event.source !== window.parent || event.data?.type !== 'estate-assistant-check'))
    return
  window.parent.postMessage({ type: 'estate-assistant-ready' }, hubOrigin)
}
function greetAvatar() {
  avatarMounted = true
  if (avatarVisible && !entranceGreeted) {
    entranceGreeted = true
    residentGesture('greeting')
    lastWelcome = performance.now()
  }
  startDefaultInteraction()
}
function welcomeIfIdle() {
  if (shouldResidentWelcome({ visible: avatarVisible, mounted: avatarMounted, hidden: document.hidden, busy: busy.value, speaking: speechActive.value || nowSpeaking.value, messages: messages.value.length, draft: draft.value, care: activeCare, lastActivity, lastAt: lastWelcome }, performance.now())) {
    residentGesture('idle')
    lastWelcome = performance.now()
  }
}
function resumeVisibleInteraction() {
  if (document.hidden) {
    resumeCameraOnVisible = !['off', 'unavailable'].includes(gazeState.value) && gazeState.value !== 'starting'
    return
  }
  if (resumeCameraOnVisible) {
    resumeCameraOnVisible = false
    automaticCameraAttempted = false
    startDefaultInteraction()
  }
}
function residentVisible(event: MessageEvent) {
  if (event.origin !== location.origin || event.source !== window.parent || event.data?.type !== 'neighbour-resident-visible')
    return
  avatarVisible = true
  if (avatarMounted)
    greetAvatar()
}
function sharedModelUnavailable() {
  if (!busy.value && messages.value.length === 0)
    status.value = '共享模型暫時未能載入，先使用原有角色；對話及語音仍可繼續。'
}
function acknowledgeModelCredit(event: MessageEvent) {
  if (cloudResident && event.origin === location.origin && event.source === window.parent
    && event.data?.type === 'neighbour-model-credit-placed') {
    creditInHeader.value = true
  }
}
onMounted(() => {
  gaze = new ResidentGaze((state: string) => {
    if (state === 'tracking' && gazeState.value !== 'tracking')
      welcomeIfIdle()
    gazeState.value = state
  })
  // Capture phase records active intent before the gaze controller releases
  // its camera on a hidden page. Explicit off/denied never auto-retries.
  document.addEventListener('visibilitychange', resumeVisibleInteraction, true)
  welcomeTimer = setInterval(welcomeIfIdle, 5000)
  window.addEventListener('message', residentVisible)
  if (avatarMounted && avatarVisible)
    greetAvatar()
  if (cloudResident && window.parent !== window) {
    window.addEventListener('message', acknowledgeModelCredit)
    window.parent.postMessage({ type: 'neighbour-model-credit', credit: presentation.model_credit || null }, location.origin)
  }
  window.addEventListener('estate:shared-model-unavailable', sharedModelUnavailable)
  if (residentApi.cloud)
    Reflect.set(globalThis, '__NEIGHBOUR_RESIDENT_IDLE__', () => !busy.value && !draft.value && messages.value.length === 0 && !session.profile)
  window.addEventListener('resident-avatar-ready', greetAvatar)
  window.addEventListener('pointerdown', onUserGestureUnlock, { capture: true, passive: true })
  window.addEventListener('touchstart', onUserGestureUnlock, { capture: true, passive: true })
  touch()
  window.addEventListener('message', acknowledgeReady)
  window.addEventListener('focus', checkIdle)
  window.addEventListener('resize', syncLedExhibition)
  document.addEventListener('visibilitychange', checkIdle)
  syncLedExhibition()
  acknowledgeReady()
  window.dispatchEvent(new Event('resident-conversation-ready'))
})
onUnmounted(() => {
  document.removeEventListener('visibilitychange', resumeVisibleInteraction, true)
  clearInterval(welcomeTimer)
  cancelPhoto()
  gaze?.dispose()
  window.removeEventListener('message', residentVisible)
  window.removeEventListener('message', acknowledgeModelCredit)
  window.removeEventListener('estate:shared-model-unavailable', sharedModelUnavailable)
  if (residentApi.cloud)
    Reflect.deleteProperty(globalThis, '__NEIGHBOUR_RESIDENT_IDLE__')
  window.removeEventListener('resident-avatar-ready', greetAvatar)
  window.removeEventListener('pointerdown', onUserGestureUnlock, { capture: true })
  window.removeEventListener('touchstart', onUserGestureUnlock, { capture: true })
  residentGesture('clear')
  window.removeEventListener('message', acknowledgeReady)
  session.reset()
  cancelTranscription()
  window.removeEventListener('focus', checkIdle)
  window.removeEventListener('resize', syncLedExhibition)
  document.body?.removeAttribute?.('data-led-exhibition')
  document.removeEventListener('visibilitychange', checkIdle)
  inactivity.stop()
  clearAudio()
})
function syncLedExhibition() {
  document.body?.toggleAttribute?.('data-led-exhibition', isMascotLedMode())
}
function onUserGestureUnlock() {
  if (residentAudioContext && residentAudioContext.state !== 'running')
    unlockResidentAudio(props.listening)
}
function checkIdle() {
  inactivity.check()
}
</script>

<template>
  <section class="resident-assistant-panel" aria-label="居民數字人對話">
    <header>
      <div><h2>你好，慢慢傾。</h2></div>
      <div class="resident-heading-actions">
        <button v-if="cloudResident" type="button" class="resident-camera-toggle" data-hand-action="camera-toggle" :data-state="gazeState" :aria-pressed="!['off', 'unavailable'].includes(gazeState)" :aria-label="['off', 'unavailable'].includes(gazeState) ? '啟用視像及手勢' : '關閉視像及手勢'" :title="['off', 'unavailable'].includes(gazeState) ? '啟用視像及手勢' : '關閉視像及手勢'" @click="toggleGaze">
          <svg aria-hidden="true" viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.7"><rect x="3" y="6" width="13" height="12" rx="3" /><path d="m16 10 5-3v10l-5-3" /></svg>
        </button>
        <button type="button" class="resident-end" data-hand-action="next" aria-label="結束本輪對話，迎接下一位" @click="reset">
          下一位
        </button>
      </div>
    </header>
    <div ref="transcript" class="resident-transcript" aria-live="polite" aria-relevant="additions">
      <p v-if="!messages.length" class="resident-greeting">
        {{ presentation.greeting || '查資料、傾偈、跟進事情，直接同我講就得。' }}
      </p>
      <div v-for="(message, index) in messages" :key="index" class="resident-bubble" :class="message.role">
        <span>{{ message.role === 'user' ? '你' : presentation.name || '服務台' }}</span><p>
          <template v-for="(part, partIndex) in residentMessageParts(message.content)" :key="partIndex">
            <a v-if="part.url" :href="part.url" target="_blank" rel="noopener noreferrer">{{ part.text }}</a><template v-else>
              {{ part.text }}
            </template>
          </template>
        </p>
      </div>
    </div>
    <div class="resident-panel-notices" tabindex="0" aria-label="服務提示">
      <ResidentConversationState :phase="conversationPhase" :message="status" />
      <p v-if="followupNotice" class="resident-panel-status" role="status">
        {{ followupNotice }}
      </p>
      <div v-if="cloudResident && casePhotoTarget" class="resident-case-photo">
        <p>個案 {{ casePhotoTarget.number }}：可自願拍照，方便已登入職員跟進時認到你；不拍照亦可求助。完成後 90 日清除，包括平台管理的備份。</p>
        <button type="button" data-hand-action="photo-preview" :disabled="photoBusy" @click="prepareCasePhoto">
          拍照並預覽（未上傳）
        </button>
        <p v-if="photoStatus" role="status">
          {{ photoStatus }}
        </p>
      </div>
      <p v-if="voiceRecovering" class="resident-panel-status">
        正在自動恢復語音連接；你可以繼續打字。
      </p>
      <p v-else-if="voiceUnavailable" class="resident-panel-status">
        語音暫時未能使用，請先用文字傾談。
      </p>
      <p v-else-if="listening && inputStatus === 'starting'" class="resident-panel-status">
        正在準備收音，未開始聆聽；你可以先打字。
      </p>
      <p v-else-if="listening && inputStatus === 'waiting'" class="resident-panel-status">
        收音未啟動或已中斷，點一下語音掣重新啟動。
      </p>
      <p v-else-if="listening && inputStatus === 'speaking'" class="resident-panel-status">
        朗讀完會繼續聆聽；想先講可以按「停止朗讀」。
      </p>
    </div>
    <form @submit.prevent="sendMessage()">
      <label class="resident-input-label" for="residentDraft">想講啲咩？</label><textarea id="residentDraft" v-model="draft" rows="2" maxlength="2000" required placeholder="直接講，或者喺度打字…" @input="touch" />
      <div class="resident-panel-actions">
        <button type="button" data-hand-action="microphone" :aria-pressed="listening" @click="onMicrophoneClick">
          {{ listening ? inputStatus === 'starting' ? '準備收音中 · 暫停' : inputStatus === 'failed' ? '重新準備語音' : inputStatus === 'waiting' ? '點一下啟動收音' : inputStatus === 'speaking' ? '朗讀中 · 暫停收音' : '正在聆聽 · 暫停' : '開始語音傾談' }}
        </button><button v-if="speechActive" type="button" data-hand-action="stop-voice" @click="clearAudio">
          停止朗讀
        </button><button v-if="busy" type="button" data-hand-action="stop-wait" @click="cancelWaiting">
          停止等候
        </button><button class="primary" type="submit" data-hand-action="send" :disabled="busy || !draft.trim()">
          {{ busy ? '回覆中…' : '傳送' }}
        </button>
      </div>
    </form>
    <dialog ref="photoDialog" class="resident-photo-dialog" aria-label="確認個案相片" @cancel.prevent="cancelPhoto">
      <h3>拍照方便職員跟進個案</h3>
      <p>確認後，相片會附上個案 {{ casePhotoTarget?.number }}，只供已登入職員查看；個案完成後 90 日清除。不確認則不上傳。</p>
      <img v-if="photoPreview" :src="photoPreview" alt="你準備附上個案的相片預覽">
      <button type="button" data-hand-action="photo-confirm" :disabled="photoBusy" @click="confirmCasePhoto">
        確認附上個案
      </button>
      <button type="button" data-hand-action="photo-cancel" :disabled="photoBusy" @click="cancelPhoto">
        取消，不上傳
      </button>
    </dialog>
  </section>
  <section class="resident-led-qr-card" aria-label="鄰伴智慧社區平台二維碼">
    <div class="resident-led-qr-frame">
      <svg class="resident-led-qr-svg" viewBox="0 0 29 29" shape-rendering="crispEdges" role="img" aria-label="掃描二維碼前往鄰伴智慧社區平台">
        <rect width="29" height="29" fill="#ffffff" />
        <path fill="#0e2a25" d="M2,2h1v1h-1zM3,2h1v1h-1zM4,2h1v1h-1zM5,2h1v1h-1zM6,2h1v1h-1zM7,2h1v1h-1zM8,2h1v1h-1zM10,2h1v1h-1zM11,2h1v1h-1zM13,2h1v1h-1zM16,2h1v1h-1zM20,2h1v1h-1zM21,2h1v1h-1zM22,2h1v1h-1zM23,2h1v1h-1zM24,2h1v1h-1zM25,2h1v1h-1zM26,2h1v1h-1zM2,3h1v1h-1zM8,3h1v1h-1zM11,3h1v1h-1zM12,3h1v1h-1zM18,3h1v1h-1zM20,3h1v1h-1zM26,3h1v1h-1zM2,4h1v1h-1zM4,4h1v1h-1zM5,4h1v1h-1zM6,4h1v1h-1zM8,4h1v1h-1zM10,4h1v1h-1zM12,4h1v1h-1zM15,4h1v1h-1zM17,4h1v1h-1zM20,4h1v1h-1zM22,4h1v1h-1zM23,4h1v1h-1zM24,4h1v1h-1zM26,4h1v1h-1zM2,5h1v1h-1zM4,5h1v1h-1zM5,5h1v1h-1zM6,5h1v1h-1zM8,5h1v1h-1zM11,5h1v1h-1zM13,5h1v1h-1zM15,5h1v1h-1zM16,5h1v1h-1zM20,5h1v1h-1zM22,5h1v1h-1zM23,5h1v1h-1zM24,5h1v1h-1zM26,5h1v1h-1zM2,6h1v1h-1zM4,6h1v1h-1zM5,6h1v1h-1zM6,6h1v1h-1zM8,6h1v1h-1zM11,6h1v1h-1zM13,6h1v1h-1zM14,6h1v1h-1zM15,6h1v1h-1zM16,6h1v1h-1zM20,6h1v1h-1zM22,6h1v1h-1zM23,6h1v1h-1zM24,6h1v1h-1zM26,6h1v1h-1zM2,7h1v1h-1zM8,7h1v1h-1zM10,7h1v1h-1zM11,7h1v1h-1zM12,7h1v1h-1zM15,7h1v1h-1zM16,7h1v1h-1zM20,7h1v1h-1zM26,7h1v1h-1zM2,8h1v1h-1zM3,8h1v1h-1zM4,8h1v1h-1zM5,8h1v1h-1zM6,8h1v1h-1zM7,8h1v1h-1zM8,8h1v1h-1zM10,8h1v1h-1zM12,8h1v1h-1zM14,8h1v1h-1zM16,8h1v1h-1zM18,8h1v1h-1zM20,8h1v1h-1zM21,8h1v1h-1zM22,8h1v1h-1zM23,8h1v1h-1zM24,8h1v1h-1zM25,8h1v1h-1zM26,8h1v1h-1zM11,9h1v1h-1zM14,9h1v1h-1zM16,9h1v1h-1zM17,9h1v1h-1zM18,9h1v1h-1zM2,10h1v1h-1zM4,10h1v1h-1zM8,10h1v1h-1zM9,10h1v1h-1zM13,10h1v1h-1zM14,10h1v1h-1zM18,10h1v1h-1zM21,10h1v1h-1zM24,10h1v1h-1zM26,10h1v1h-1zM3,11h1v1h-1zM6,11h1v1h-1zM7,11h1v1h-1zM9,11h1v1h-1zM11,11h1v1h-1zM12,11h1v1h-1zM13,11h1v1h-1zM14,11h1v1h-1zM15,11h1v1h-1zM17,11h1v1h-1zM18,11h1v1h-1zM20,11h1v1h-1zM21,11h1v1h-1zM23,11h1v1h-1zM25,11h1v1h-1zM26,11h1v1h-1zM4,12h1v1h-1zM5,12h1v1h-1zM6,12h1v1h-1zM8,12h1v1h-1zM10,12h1v1h-1zM11,12h1v1h-1zM12,12h1v1h-1zM14,12h1v1h-1zM15,12h1v1h-1zM16,12h1v1h-1zM17,12h1v1h-1zM19,12h1v1h-1zM20,12h1v1h-1zM23,12h1v1h-1zM24,12h1v1h-1zM26,12h1v1h-1zM4,13h1v1h-1zM7,13h1v1h-1zM11,13h1v1h-1zM17,13h1v1h-1zM18,13h1v1h-1zM19,13h1v1h-1zM20,13h1v1h-1zM21,13h1v1h-1zM23,13h1v1h-1zM3,14h1v1h-1zM5,14h1v1h-1zM6,14h1v1h-1zM8,14h1v1h-1zM10,14h1v1h-1zM11,14h1v1h-1zM12,14h1v1h-1zM14,14h1v1h-1zM18,14h1v1h-1zM20,14h1v1h-1zM26,14h1v1h-1zM4,15h1v1h-1zM5,15h1v1h-1zM6,15h1v1h-1zM7,15h1v1h-1zM9,15h1v1h-1zM10,15h1v1h-1zM14,15h1v1h-1zM17,15h1v1h-1zM19,15h1v1h-1zM20,15h1v1h-1zM21,15h1v1h-1zM25,15h1v1h-1zM26,15h1v1h-1zM2,16h1v1h-1zM3,16h1v1h-1zM4,16h1v1h-1zM6,16h1v1h-1zM7,16h1v1h-1zM8,16h1v1h-1zM9,16h1v1h-1zM14,16h1v1h-1zM16,16h1v1h-1zM17,16h1v1h-1zM19,16h1v1h-1zM23,16h1v1h-1zM24,16h1v1h-1zM26,16h1v1h-1zM5,17h1v1h-1zM6,17h1v1h-1zM10,17h1v1h-1zM11,17h1v1h-1zM12,17h1v1h-1zM13,17h1v1h-1zM14,17h1v1h-1zM17,17h1v1h-1zM19,17h1v1h-1zM21,17h1v1h-1zM22,17h1v1h-1zM23,17h1v1h-1zM2,18h1v1h-1zM3,18h1v1h-1zM5,18h1v1h-1zM8,18h1v1h-1zM10,18h1v1h-1zM14,18h1v1h-1zM18,18h1v1h-1zM19,18h1v1h-1zM20,18h1v1h-1zM21,18h1v1h-1zM22,18h1v1h-1zM25,18h1v1h-1zM10,19h1v1h-1zM11,19h1v1h-1zM12,19h1v1h-1zM15,19h1v1h-1zM18,19h1v1h-1zM22,19h1v1h-1zM26,19h1v1h-1zM2,20h1v1h-1zM3,20h1v1h-1zM4,20h1v1h-1zM5,20h1v1h-1zM6,20h1v1h-1zM7,20h1v1h-1zM8,20h1v1h-1zM10,20h1v1h-1zM12,20h1v1h-1zM13,20h1v1h-1zM18,20h1v1h-1zM20,20h1v1h-1zM22,20h1v1h-1zM26,20h1v1h-1zM2,21h1v1h-1zM8,21h1v1h-1zM13,21h1v1h-1zM14,21h1v1h-1zM16,21h1v1h-1zM17,21h1v1h-1zM18,21h1v1h-1zM22,21h1v1h-1zM25,21h1v1h-1zM2,22h1v1h-1zM4,22h1v1h-1zM5,22h1v1h-1zM6,22h1v1h-1zM8,22h1v1h-1zM11,22h1v1h-1zM12,22h1v1h-1zM14,22h1v1h-1zM17,22h1v1h-1zM18,22h1v1h-1zM19,22h1v1h-1zM20,22h1v1h-1zM21,22h1v1h-1zM22,22h1v1h-1zM25,22h1v1h-1zM2,23h1v1h-1zM4,23h1v1h-1zM5,23h1v1h-1zM6,23h1v1h-1zM8,23h1v1h-1zM12,23h1v1h-1zM13,23h1v1h-1zM16,23h1v1h-1zM22,23h1v1h-1zM24,23h1v1h-1zM25,23h1v1h-1zM2,24h1v1h-1zM4,24h1v1h-1zM5,24h1v1h-1zM6,24h1v1h-1zM8,24h1v1h-1zM10,24h1v1h-1zM12,24h1v1h-1zM13,24h1v1h-1zM14,24h1v1h-1zM15,24h1v1h-1zM17,24h1v1h-1zM19,24h1v1h-1zM21,24h1v1h-1zM22,24h1v1h-1zM23,24h1v1h-1zM25,24h1v1h-1zM26,24h1v1h-1zM2,25h1v1h-1zM8,25h1v1h-1zM12,25h1v1h-1zM13,25h1v1h-1zM16,25h1v1h-1zM18,25h1v1h-1zM19,25h1v1h-1zM20,25h1v1h-1zM21,25h1v1h-1zM22,25h1v1h-1zM2,26h1v1h-1zM3,26h1v1h-1zM4,26h1v1h-1zM5,26h1v1h-1zM6,26h1v1h-1zM7,26h1v1h-1zM8,26h1v1h-1zM10,26h1v1h-1zM11,26h1v1h-1zM12,26h1v1h-1zM13,26h1v1h-1zM18,26h1v1h-1zM19,26h1v1h-1zM23,26h1v1h-1zM26,26h1v1h-1z" />
      </svg>
    </div>
    <div class="resident-led-qr-copy">
      <p class="resident-led-qr-title">
        歡迎試用
      </p>
      <p class="resident-led-qr-sub">
        掃碼體驗鄰伴
      </p>
      <p class="resident-led-qr-url">
        wcy.hk/neighbour
      </p>
    </div>
  </section>
  <details v-if="presentation.model_credit && !creditInHeader" class="resident-model-credit">
    <summary>角色來源</summary>
    <p><a :href="presentation.model_credit.source" target="_blank" rel="noopener noreferrer">{{ presentation.model_credit.name }} · {{ presentation.model_credit.author }}</a></p>
    <p v-if="presentation.model_credit.notice">
      {{ presentation.model_credit.notice }}
    </p>
    <a v-if="presentation.model_credit.terms" :href="presentation.model_credit.terms" target="_blank" rel="noopener noreferrer">原作者使用條款</a>
  </details>
</template>

<style>
.resident-model-credit{font-size:11px;line-height:1.4;color:#60786d;margin:0;overflow-wrap:anywhere}.resident-model-credit a{text-decoration:underline}
</style>

<style scoped>
.resident-assistant-panel {
position: absolute;
top: 16px;
right: 16px;
bottom: 16px;
z-index: 30;
display: flex;
flex-direction: column;
width: min(46%, 480px);
min-width: 320px;
padding: 22px;
border: 1px solid #dce5df;
border-radius: var(--service-radius, 18px);
color: var(--service-ink, #193d37);
background: var(--service-panel, #fff);
box-shadow: 0 12px 35px #173c3710;
font-family: "Segoe UI", "Microsoft JhengHei", system-ui, sans-serif;
font-size: 15px;
line-height: 1.65;
backdrop-filter: blur(12px);
}
.resident-assistant-panel header, .resident-panel-actions {
display: flex;
align-items: center;
justify-content: space-between;
gap: 10px;
}
.resident-panel-eyebrow {
color: #21695d;
font-size: 11px;
font-weight: 700;
letter-spacing: 1px;
}
.resident-assistant-panel h2 {
font-size: 22px;
margin: 5px 0 0;
}
.resident-transcript {
flex: 1;
min-height: 90px;
overflow-y: auto;
margin: 18px 0 10px;
padding-right: 4px;
}
.resident-greeting {
background: #edf4ef;
border-radius: 12px;
padding: 16px;
}
.resident-bubble {
max-width: 95%;
margin: 0 0 12px;
padding: 11px 14px;
background: #edf4ef;
border-radius: 13px 13px 13px 3px;
}
.resident-bubble.user {
background: #21695d;
color: #fff;
margin-left: auto;
border-radius: 13px 13px 3px 13px;
}
.resident-bubble span {
display: block;
font-size: 10px;
opacity: .75;
margin-bottom: 4px;
}
.resident-bubble p {
white-space: pre-wrap;
overflow-wrap: anywhere;
margin: 0;
}
.resident-panel-status {
font-size: 12px;
color: #61756f;
margin: 0 0 10px;
}
.resident-panel-status:empty { display: none; }
.resident-assistant-panel form {
display: grid;
gap: 8px;
}
.resident-assistant-panel label {
font-size: 13px;
font-weight: 600;
}
.resident-assistant-panel textarea {
width: 100%;
padding: 10px 12px;
background: #fff;
border: 1px solid #cbd9d0;
border-radius: 10px;
color: inherit;
resize: vertical;
font: inherit;
}
.resident-assistant-panel button {
padding: 9px 13px;
min-height: 42px;
border: 1px solid #dce5df;
border-radius: 9px;
background: #fff;
color: #193d37;
cursor: pointer;
font: inherit;
font-size: 13px;
}
.resident-assistant-panel button.primary {
background: #21695d;
color: #fff;
border-color: #21695d;
flex: 1;
}
.resident-assistant-panel button:disabled {
opacity: .5;
cursor: not-allowed;
}
.resident-assistant-panel .resident-end {
font-size: 11px;
padding: 7px 10px;
}
.resident-secondary {
margin-top: 12px;
font-size: 12px;
}
.resident-secondary a {
color: #21695d;
}
.resident-assistant-panel small {
color: #61756f;
font-size: 10px;
margin-top: 12px;
}
.resident-input-label {
position: absolute;
width: 1px;
height: 1px;
overflow: hidden;
clip-path: inset(50%);
}
.resident-assistant-panel {
overflow-y: auto;
}
.resident-secondary {
justify-content: flex-end;
}
.resident-assistant-panel audio {
width: 100%;
margin-top: 8px;
height: 34px;
}
@media (max-width: 760px) {
.resident-assistant-panel {
top: 38%;
left: 10px;
right: 10px;
bottom: 10px;
min-width: 0;
width: auto;
padding: 16px;
} .resident-assistant-panel h2 {
font-size: 19px;
} .resident-assistant-panel small {
margin-top: 6px;
}
}
</style>
