import pytest

from deploy.cloud.frontend_wiring import (
    cloud_audio_default,
    cloud_audio_device,
    cloud_input_recovery,
    cloud_main,
    cloud_vad_runtime,
    cloud_vad_store,
    resident_page,
)


@pytest.mark.parametrize('newline', ['\n', '\r\n'])
def test_cloud_branch_preserves_native_audio_and_original_line_endings(newline):
    source = ('PREFIX' + newline + 'const voiceTurn = new VoiceTurn(async (audio) => {' + newline
              + '  return transcribeForRecording(audio)' + newline + '})' + newline)
    value = resident_page(source)
    assert resident_page(value) == value
    assert value.startswith('PREFIX' + newline) and value.endswith('})' + newline)
    assert 'return residentPanel.value.transcribeAudio(audio)' in value
    assert 'return transcribeForRecording(audio)' in value
    assert value.index('if (cloudResidentInput)') < value.index('return transcribeForRecording')
    if newline == '\r\n':
        assert '\n' not in value.replace('\r\n', '')


def test_changed_or_ambiguous_vendor_source_requires_review():
    with pytest.raises(ValueError):
        resident_page('different upstream entry')


def test_default_device_enumeration_keeps_live_capture_but_retains_explicit_switch():
    source = "  watch(audioInputs, () => {\n    selectAvailableAudioInput()\n  })"
    result = cloud_audio_default(source)
    assert "!selectedAudioInput.value && stream.value?.getAudioTracks().some(track => track.readyState === 'live')" in result
    assert result.index('return') < result.index('selectAvailableAudioInput()')
    assert cloud_audio_default(result) == result
    with pytest.raises(ValueError):
        cloud_audio_default('upstream changed')


def test_cloud_mic_enable_is_local_to_one_frame_not_shared_with_staff_or_next_tab():
    source = "  const audioInputEnabled = useLocalStorageManualReset<boolean>('settings/audio/input/enabled', false)\n"
    value = cloud_audio_device(source)
    assert 'useLocalStorage' not in value
    assert 'refManualReset<boolean>' in value and "get('settings') !== '1'" in value
    assert 'microphone_enabled === true' in value
    assert cloud_audio_device(value) == value


def test_cloud_input_recovery_starts_paused_when_mic_disabled_and_starts_stream_on_click():
    source = """import { VoiceTurn } from '../modules/voice-turn'
const { inferenceError: vadInferenceError } = useVAD()
function resetResidentInput() {
  voiceTurn.reset()
  enabled.value = true
}
watch(vadInferenceError, (error) => {
  if (error)
    console.error('Voice activity detection failed:', error)
})
<ResidentServicePanel :voice-unavailable="!!vadInferenceError || !!hearingPipeline.error" @microphone="enabled = !enabled" />
"""
    value = cloud_input_recovery(source)
    assert "ref(enabled.value ? 'starting' : 'paused')" in value
    assert 'let inputStartedAt = enabled.value ? Date.now() : 0' in value
    assert 'if (inputStartedAt && now - inputStartedAt > 20000)' in value
    assert 'void primeVAD()' in value
    assert 'settingsAudioDeviceStore.startStream()' in value
    assert 'microphone_enabled === true' in value
    reset_block = value[value.index('function resetResidentInput()'):value.index('}', value.index('function resetResidentInput()'))]
    assert 'enabled.value = true' not in reset_block


def test_cloud_main_keeps_settings_routes_in_staff_memory_history_only():
    source = """const routeRecords = setupLayouts(routes as RouteRecordRaw[])
    history: createWebHistory()
    import '@proj-airi/font-cjkfonts-allseto/index.css'
    import '@proj-airi/font-xiaolai/index.css'
    void bootstrapLocalProfile()
    import { createRouter, createWebHashHistory, createWebHistory } from 'vue-router'
    """
    result = cloud_main(source)
    assert "route.path === '/'" in result and "createWebHistory('/cloud/resident')" in result
    assert 'cloudSettingsMode ? createMemoryHistory()' in result
    assert "route.path.startsWith('/settings')" in result
    assert 'font-xiaolai/index.css' not in result and cloud_main(result) == result
    with pytest.raises(ValueError):
        cloud_main('upstream changed')


def test_cloud_vad_runtime_and_store_provide_ios_priming_and_resampling():
    vad_source = """export function createVADStates(vad: BaseVAD, vadAudioWorkletUrl: string, options?: VADAudioOptions) {
  let audioContext = new AudioContext(audioContextOptions)
  async function initialize() {
    if (!audioContext || audioContext.state === 'closed') {
      audioContext = new AudioContext(audioContextOptions)
    }
      audioWorkletNode.port.onmessage = (event) => {
        const { buffer } = event.data
        if (buffer && buffer.length > 0) audioQueue?.push(new Float32Array(buffer))
      }
  }
  async function start(stream: MediaStream) {
      if (audioContext.state === 'suspended') {
        await audioContext.resume()
      }
  }
  function stop() {
  }
  return {
    initialize,
    start,
  }
}"""
    wired_runtime = cloud_vad_runtime(vad_source)
    assert 'export function primeVADAudioContext(' in wired_runtime
    assert 'createAudioContextSafe(' in wired_runtime
    assert 'const ratio = rate / 16000' in wired_runtime
    assert 'Promise.race([audioContext.resume()' in wired_runtime

    store_source = """import { createVAD, createVADStates } from '../../../workers/vad'
export function useVAD() {
  const isSpeechProb = ref(0)
          isSpeechProb.value = data.probability
  return {
    isSpeechProb,
    init,
    start,
  }
}"""
    wired_store = cloud_vad_store(store_source)
    assert "import { primeVADAudioContext } from '../../../libs/audio/vad'" in wired_store
    assert 'prime: () => primeVADAudioContext()' in wired_store
    assert 'processedFrames' in wired_store
