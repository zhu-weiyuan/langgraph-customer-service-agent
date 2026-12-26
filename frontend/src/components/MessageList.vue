<script setup lang="ts">
import { nextTick, ref, watch } from 'vue'
import type { UiMessage } from '../stores/chat'
import type { RecommendationItem } from '../api/client'
import { renderMarkdown } from '../utils/markdown'
import SourceChips from './SourceChips.vue'
import MessageFeedback from './MessageFeedback.vue'
import AppIcon from './AppIcon.vue'

const props = defineProps<{ messages: UiMessage[]; recommendations?: RecommendationItem[] }>()
const emit = defineEmits<{ suggest: [text: string] }>()

const scroller = ref<HTMLElement | null>(null)
const stickToBottom = ref(true)

const EMOTION_LABELS: Record<string, string> = {
  neutral: '平静', angry: '愤怒', sad: '难过', anxious: '焦虑', happy: '开心',
}
const INTENT_LABELS: Record<string, string> = {
  consult: '咨询', complaint: '投诉', chat: '闲聊', ending: '结束', cached: '缓存',
}
const PROGRESS_LABELS: Record<string, string> = {
  analyzing: '正在分析问题…',
  retrieving: '正在检索知识库与机型参数…',
  recalling_memory: '正在读取长期记忆…',
  assembling_context: '正在整理上下文…',
  generating: '正在生成回复…',
}

const DEFAULT_SUGGESTIONS: RecommendationItem[] = [
  { id: 'budget-phone', icon: '', title: '机型选购', text: '2500 元以内推荐哪款红米手机？' },
  { id: 'wifi-connect', icon: '', title: '设备连接', text: '小米手机怎么连接 Wi-Fi？' },
  { id: 'after-sales', icon: '', title: '售后保障', text: '保修期是多久？可以退换吗？' },
  { id: 'order-progress', icon: '', title: '订单进度', text: '我的订单什么时候能到？' },
]

function onScroll() {
  const el = scroller.value
  if (!el) return
  stickToBottom.value = el.scrollHeight - el.scrollTop - el.clientHeight < 90
}

function scrollToEnd() {
  const el = scroller.value
  if (el) el.scrollTop = el.scrollHeight
}

function formatTime(value: string): string {
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return '现在'
  return `${String(date.getHours()).padStart(2, '0')}:${String(date.getMinutes()).padStart(2, '0')}`
}

function intentLabel(intent: string): string {
  return INTENT_LABELS[intent] ?? intent
}

function emotionLabel(key?: string): string {
  return EMOTION_LABELS[key || ''] ?? key ?? ''
}

function progressLabel(progress: string): string {
  return PROGRESS_LABELS[progress] ?? '正在处理…'
}

function followUps(): RecommendationItem[] {
  return props.recommendations?.length ? props.recommendations.slice(0, 4) : DEFAULT_SUGGESTIONS.slice(0, 4)
}

watch(
  () => {
    const last = props.messages.length ? props.messages[props.messages.length - 1] : null
    return `${props.messages.length}:${last?.role}:${last?.content.length ?? 0}:${last?.streaming}`
  },
  (next, prev) => {
    const lengthChanged = next.split(':')[0] !== (prev?.split(':')[0] ?? '0')
    if (lengthChanged && next.split(':')[1] === 'user') stickToBottom.value = true
    void nextTick(() => {
      if (stickToBottom.value || lengthChanged) {
        scrollToEnd()
        if (lengthChanged) stickToBottom.value = true
      }
    })
  },
)
</script>

<template>
  <div ref="scroller" class="message-scroll" @scroll.passive="onScroll">
    <div v-if="!props.messages.length" class="welcome-block">
      <div class="welcome-eyebrow"><AppIcon name="spark" :size="14" /> Aster 智能服务</div>
      <h2>今天需要解决什么问题？</h2>
      <p>可以查售后政策、排查手机问题，也可以直接按预算、续航或拍照需求咨询近一年新款机型。</p>
      <div class="welcome-grid">
        <button
          v-for="item in (props.recommendations?.length ? props.recommendations.slice(0, 4) : DEFAULT_SUGGESTIONS)"
          :key="item.id"
          type="button"
          class="welcome-card"
          @click="emit('suggest', item.text)"
        >
          <span class="welcome-card-title">{{ item.title }}</span>
          <span class="welcome-card-text">{{ item.text }}</span>
          <AppIcon name="external" :size="14" />
        </button>
      </div>
      <div class="capability-strip">
        <span><AppIcon name="shield" :size="14" /> 实体参数证据门控</span>
        <span><AppIcon name="brain" :size="14" /> 跨会话长期记忆</span>
        <span><AppIcon name="zap" :size="14" /> 高负面情绪自动升级工单</span>
      </div>
    </div>

    <article
      v-for="message in props.messages"
      :key="message.id"
      class="msg-row"
      :class="message.role"
    >
      <div class="msg-avatar" :class="message.role">
        <AppIcon v-if="message.role === 'assistant'" name="spark" :size="16" />
        <span v-else>我</span>
      </div>
      <div class="msg-body">
        <div class="msg-header">
          <strong>{{ message.role === 'user' ? '我' : 'Aster 助手' }}</strong>
          <time>{{ formatTime(message.createdAt) }}</time>
        </div>

        <div class="msg-bubble" :class="[message.role, { error: message.error }]">
          <div v-if="message.role === 'assistant' && !message.content && message.streaming" class="typing-hint">
            <span class="typing-dots"><i></i><i></i><i></i></span>
            <span>{{ progressLabel(message.progress) }}</span>
          </div>
          <div
            v-else-if="message.role === 'assistant'"
            class="md-body"
            :class="{ 'typing-cursor': message.streaming }"
            v-html="renderMarkdown(message.content)"
          ></div>
          <template v-else>{{ message.content }}</template>
        </div>

        <template v-if="message.role === 'assistant' && !message.streaming && !message.error">
          <div v-if="message.intent || message.emotion || message.cached" class="meta-badges">
            <span v-if="message.intent" class="tag accent">{{ intentLabel(message.intent) }}</span>
            <span v-if="message.emotion" class="tag">情绪：{{ emotionLabel(message.emotion) }}<template v-if="message.emotionIntensity"> {{ message.emotionIntensity }}/5</template></span>
            <span v-if="message.cached" class="tag green">缓存命中</span>
          </div>
          <div v-if="message.intentDetail || message.slots" class="slot-row">
            <span v-if="message.intentDetail">细分：{{ intentLabel(message.intentDetail) }}</span>
            <span v-for="(value, key) in message.slots" :key="key">{{ key }}：{{ value }}</span>
          </div>
          <SourceChips v-if="message.sources?.length" :sources="message.sources" />
          <MessageFeedback v-if="message.content" :message="message" />

          <div v-if="message === props.messages[props.messages.length - 1]" class="follow-ups">
            <span class="follow-ups-label">继续追问</span>
            <button
              v-for="item in followUps()"
              :key="item.id"
              type="button"
              class="follow-chip"
              :title="item.text"
              @click="emit('suggest', item.text)"
            >
              {{ item.title }}
            </button>
          </div>
        </template>
      </div>
    </article>
  </div>
</template>
