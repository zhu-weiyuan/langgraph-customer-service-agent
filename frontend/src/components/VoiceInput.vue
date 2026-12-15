<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'

const TARGET_SAMPLE_RATE = 16_000
const PROCESSOR_BUFFER_SIZE = 4096

type VoiceState = 'idle' | 'recording' | 'processing' | 'error'
type AudioEncoding = 'pcm_s16le' | 'mp3'

const props = defineProps<{
  sessionId: string
  accessToken: string | null
  disabled: boolean
  /** A server-persisted session is required so WebSocket ownership checks fail closed. */
  sessionReady: boolean
}>()

const emit = defineEmits<{
  /** The backend already persisted this turn; this event only updates the UI immediately. */
  exchange: [transcript: string, reply: string]
}>()

const state = ref<VoiceState>('idle')
const detail = ref('点击开始，说完后再次点击')
const transcript = ref('')

let socket: WebSocket | null = null
let closingSocket = false
let captureStream: MediaStream | null = null
let captureContext: AudioContext | null = null
let captureSource: MediaStreamAudioSourceNode | null = null
let processor: ScriptProcessorNode | null = null
let playbackContext: AudioContext | null = null
let nextPlaybackTime = 0
let htmlAudio: HTMLAudioElement | null = null
let objectUrl = ''
let mp3Chunks: Uint8Array[] = []
let exchangeSent = false
let replyText = ''

const buttonLabel = computed(() => {
  if (state.value === 'recording') return '结束录音'
  if (state.value === 'processing') return '打断播报'
  return '语音输入'
})

const statusClass = computed(() => ({
  recording: state.value === 'recording',
  processing: state.value === 'processing',
  error: state.value === 'error',
}))

function audioContextConstructor(): typeof AudioContext | null {
  const candidate = window as Window & { webkitAudioContext?: typeof AudioContext }
  return window.AudioContext || candidate.webkitAudioContext || null
}

function toBase64(bytes: Uint8Array): string {
  let binary = ''
  const batch = 0x8000
  for (let offset = 0; offset < bytes.length; offset += batch) {
    binary += String.fromCharCode(...bytes.subarray(offset, offset + batch))
  }
  return btoa(binary)
}

function fromBase64(value: string): Uint8Array {
  const binary = atob(value)
  const bytes = new Uint8Array(binary.length)
  for (let index = 0; index < binary.length; index += 1) bytes[index] = binary.charCodeAt(index)
  return bytes
}

function resampleToPcm16(input: Float32Array, sourceRate: number): Int16Array {
  if (sourceRate === TARGET_SAMPLE_RATE) {
    const direct = new Int16Array(input.length)
    for (let index = 0; index < input.length; index += 1) {
      const sample = Math.max(-1, Math.min(1, input[index]))
      direct[index] = sample < 0 ? sample * 0x8000 : sample * 0x7fff
    }
    return direct
  }

  const outputLength = Math.max(1, Math.round(input.length * TARGET_SAMPLE_RATE / sourceRate))
  const output = new Int16Array(outputLength)
  const ratio = sourceRate / TARGET_SAMPLE_RATE
  for (let index = 0; index < outputLength; index += 1) {
    const sourceIndex = index * ratio
    const left = Math.floor(sourceIndex)
    const right = Math.min(left + 1, input.length - 1)
    const weight = sourceIndex - left
    const sample = Math.max(-1, Math.min(1, input[left] * (1 - weight) + input[right] * weight))
    output[index] = sample < 0 ? sample * 0x8000 : sample * 0x7fff
  }
  return output
}

function sendFrame(type: 'audio' | 'flush' | 'interrupt', data?: string) {
  if (!socket || socket.readyState !== WebSocket.OPEN) return false
  socket.send(JSON.stringify(data ? { type, data } : { type }))
  return true
}

async function ensurePlaybackContext(): Promise<AudioContext> {
  if (!playbackContext || playbackContext.state === 'closed') {
    const Context = audioContextConstructor()
    if (!Context) throw new Error('当前浏览器不支持 Web Audio')
    playbackContext = new Context()
  }
  if (playbackContext.state === 'suspended') await playbackContext.resume()
  return playbackContext
}

async function playPcm16(bytes: Uint8Array, sampleRate: number) {
  const context = await ensurePlaybackContext()
  const sampleCount = Math.floor(bytes.byteLength / 2)
  if (!sampleCount) return
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength)
  const buffer = context.createBuffer(1, sampleCount, sampleRate)
  const channel = buffer.getChannelData(0)
  for (let index = 0; index < sampleCount; index += 1) channel[index] = view.getInt16(index * 2, true) / 0x8000

  const source = context.createBufferSource()
  source.buffer = buffer
  source.connect(context.destination)
  const startAt = Math.max(context.currentTime + 0.02, nextPlaybackTime)
  nextPlaybackTime = startAt + buffer.duration
  source.start(startAt)
}

function concatChunks(chunks: Uint8Array[]): Uint8Array {
  const size = chunks.reduce((sum, item) => sum + item.byteLength, 0)
  const output = new Uint8Array(size)
  let offset = 0
  for (const item of chunks) {
    output.set(item, offset)
    offset += item.byteLength
  }
  return output
}

function playMp3WhenComplete() {
  if (mp3Chunks.length === 0) return
  const bytes = concatChunks(mp3Chunks)
  mp3Chunks = []
  stopHtmlAudio()
  objectUrl = URL.createObjectURL(new Blob([bytes], { type: 'audio/mpeg' }))
  htmlAudio = new Audio(objectUrl)
  htmlAudio.addEventListener('ended', () => stopHtmlAudio(), { once: true })
  void htmlAudio.play().catch(() => {
    detail.value = '语音回复已生成，但浏览器未能自动播放'
  })
}

function stopHtmlAudio() {
  if (htmlAudio) {
    htmlAudio.pause()
    htmlAudio.src = ''
    htmlAudio = null
  }
  if (objectUrl) {
    URL.revokeObjectURL(objectUrl)
    objectUrl = ''
  }
}

function stopCapture() {
  if (processor) {
    processor.onaudioprocess = null
    processor.disconnect()
    processor = null
  }
  if (captureSource) {
    captureSource.disconnect()
    captureSource = null
  }
  if (captureStream) {
    for (const track of captureStream.getTracks()) track.stop()
    captureStream = null
  }
  if (captureContext) {
    const context = captureContext
    captureContext = null
    void context.close().catch(() => undefined)
  }
}

function closeSocket() {
  if (socket) {
    closingSocket = true
    socket.close()
    socket = null
  }
}

function stopPlayback() {
  stopHtmlAudio()
  mp3Chunks = []
  nextPlaybackTime = 0
}

function releaseResources() {
  stopCapture()
  stopPlayback()
  closeSocket()
  if (playbackContext) {
    const context = playbackContext
    playbackContext = null
    void context.close().catch(() => undefined)
  }
}

function fail(message: string) {
  releaseResources()
  state.value = 'error'
  detail.value = message
}

function handleAudio(payload: Record<string, unknown>) {
  const encoded = typeof payload.data === 'string' ? payload.data : ''
  if (!encoded) return
  const format = payload.format === 'mp3' ? 'mp3' : 'pcm_s16le' as AudioEncoding
  try {
    const bytes = fromBase64(encoded)
    if (format === 'mp3') {
      mp3Chunks.push(bytes)
      return
    }
    const sampleRate = typeof payload.sample_rate === 'number' ? payload.sample_rate : 24_000
    void playPcm16(bytes, sampleRate).catch(() => {
      detail.value = '语音回复已生成，但浏览器未能播放 PCM 音频'
    })
  } catch {
    detail.value = '收到的语音数据格式无效'
  }
}

function finishExchange() {
  if (!exchangeSent && transcript.value.trim() && replyText.trim()) {
    exchangeSent = true
    emit('exchange', transcript.value.trim(), replyText.trim())
  }
  playMp3WhenComplete()
  stopCapture()
  closeSocket()
  state.value = 'idle'
  detail.value = '语音回复已完成，可再次开始'
}

function handleMessage(event: MessageEvent<string>) {
  let payload: Record<string, unknown>
  try {
    payload = JSON.parse(event.data) as Record<string, unknown>
  } catch {
    fail('语音服务返回了无法识别的数据')
    return
  }

  switch (payload.type) {
    case 'transcript':
      transcript.value = typeof payload.text === 'string' ? payload.text : ''
      detail.value = transcript.value ? `已识别：${transcript.value}` : '正在识别语音'
      break
    case 'progress':
      state.value = 'processing'
      detail.value = payload.stage === 'tts' ? '正在生成语音回复' : '正在生成客服回复'
      break
    case 'audio':
      state.value = 'processing'
      detail.value = '正在播放语音回复，可点击打断'
      handleAudio(payload)
      break
    case 'done':
      replyText = typeof payload.reply === 'string' ? payload.reply : ''
      finishExchange()
      break
    case 'interrupted':
      stopPlayback()
      state.value = 'idle'
      detail.value = '已打断播报'
      break
    case 'error':
      fail(typeof payload.message === 'string' ? `语音服务错误：${payload.message}` : '语音服务发生错误')
      break
    default:
      break
  }
}

function openSocket(): Promise<void> {
  return new Promise((resolve, reject) => {
    const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
    const url = `${protocol}//${window.location.host}/api/voice/ws/${encodeURIComponent(props.sessionId)}?access_token=${encodeURIComponent(props.accessToken || '')}`
    const candidate = new WebSocket(url)
    socket = candidate
    closingSocket = false
    const timeout = window.setTimeout(() => {
      if (socket === candidate && candidate.readyState === WebSocket.CONNECTING) {
        closeSocket()
        reject(new Error('语音服务连接超时'))
      }
    }, 8_000)
    candidate.addEventListener('open', () => {
      window.clearTimeout(timeout)
      resolve()
    }, { once: true })
    candidate.addEventListener('message', handleMessage)
    candidate.addEventListener('error', () => {
      window.clearTimeout(timeout)
      if (socket === candidate && candidate.readyState !== WebSocket.OPEN) reject(new Error('语音服务连接失败'))
    })
    candidate.addEventListener('close', () => {
      window.clearTimeout(timeout)
      if (socket === candidate) socket = null
      if (!closingSocket && state.value !== 'idle' && state.value !== 'error') {
        fail('语音连接已断开，请重试')
      }
      closingSocket = false
    })
  })
}

async function startRecording() {
  if (props.disabled) return
  if (!props.sessionReady) {
    state.value = 'error'
    detail.value = '请先发送一条文字消息创建会话，再使用语音'
    return
  }
  if (!props.accessToken) {
    state.value = 'error'
    detail.value = '登录状态已失效，请重新登录后使用语音'
    return
  }
  if (!navigator.mediaDevices?.getUserMedia) {
    state.value = 'error'
    detail.value = '当前浏览器不支持麦克风录音'
    return
  }

  releaseResources()
  exchangeSent = false
  transcript.value = ''
  replyText = ''
  try {
    await openSocket()
    captureStream = await navigator.mediaDevices.getUserMedia({ audio: true })
    const Context = audioContextConstructor()
    if (!Context) throw new Error('当前浏览器不支持 Web Audio')
    captureContext = new Context()
    if (captureContext.state === 'suspended') await captureContext.resume()
    captureSource = captureContext.createMediaStreamSource(captureStream)
    // ScriptProcessorNode is widely supported. Replace it with AudioWorklet in
    // production when a cross-browser worklet bundle and fallback are ready.
    processor = captureContext.createScriptProcessor(PROCESSOR_BUFFER_SIZE, 1, 1)
    processor.onaudioprocess = (event) => {
      if (state.value !== 'recording') return
      const pcm = resampleToPcm16(event.inputBuffer.getChannelData(0), captureContext?.sampleRate || TARGET_SAMPLE_RATE)
      sendFrame('audio', toBase64(new Uint8Array(pcm.buffer)))
    }
    captureSource.connect(processor)
    processor.connect(captureContext.destination)
    state.value = 'recording'
    detail.value = '正在聆听，再次点击即可结束录音'
  } catch (error) {
    const message = error instanceof DOMException && error.name === 'NotAllowedError'
      ? '麦克风权限被拒绝，请在浏览器设置中允许后重试'
      : error instanceof Error ? error.message : '无法启动语音输入'
    fail(message)
  }
}

function stopRecordingAndFlush() {
  if (state.value !== 'recording') return
  stopCapture()
  state.value = 'processing'
  detail.value = '正在识别语音并生成回复'
  if (!sendFrame('flush')) fail('语音连接已断开，未能提交本次录音')
}

function interrupt() {
  if (state.value !== 'processing') return
  stopPlayback()
  if (sendFrame('interrupt')) {
    detail.value = '正在打断播报'
  } else {
    state.value = 'idle'
    detail.value = '已停止播报'
  }
}

function toggleVoice() {
  if (state.value === 'recording') {
    stopRecordingAndFlush()
  } else if (state.value === 'processing') {
    interrupt()
  } else {
    void startRecording()
  }
}

watch(() => props.sessionId, () => {
  if (state.value !== 'idle') {
    releaseResources()
    state.value = 'idle'
    detail.value = '会话已切换，语音已停止'
  }
})

watch(() => props.accessToken, (token) => {
  if (!token && state.value !== 'idle') {
    releaseResources()
    state.value = 'error'
    detail.value = '登录状态已失效，请重新登录'
  }
})

onBeforeUnmount(releaseResources)
</script>

<template>
  <div class="voice-control" :class="statusClass">
    <button
      class="voice-button"
      type="button"
      :disabled="props.disabled"
      :aria-pressed="state === 'recording'"
      :title="detail"
      @click="toggleVoice"
    >
      <span aria-hidden="true">{{ state === 'recording' ? '■' : state === 'processing' ? '✕' : '🎙' }}</span>
      {{ buttonLabel }}
    </button>
    <div class="voice-status" aria-live="polite">{{ detail }}</div>
  </div>
</template>
