<script setup lang="ts">
import { nextTick, ref, watch } from 'vue'
import type { UiMessage } from '../stores/chat'
import type { RecommendationItem } from '../api/client'
import { renderMarkdown } from '../utils/markdown'
import SourceChips from './SourceChips.vue'
import MessageFeedback from './MessageFeedback.vue'

const props = defineProps<{ messages: UiMessage[]; recommendations?: RecommendationItem[] }>()
const emit = defineEmits<{ suggest: [text: string] }>()

const scroller = ref<HTMLElement | null>(null)

const EMOTION_ICONS: Record<string, string> = {
  neutral: '😐', angry: '😠', sad: '😢', anxious: '😰', happy: '😊',
}

const INTENT_LABELS: Record<string, string> = {
  consult: '咨询', complaint: '投诉', chat: '闲聊', ending: '结束', cached: '缓存',
}

function formatTime(value: string): string {
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return '现在'
  return `${String(date.getHours()).padStart(2, '0')}:${String(date.getMinutes()).padStart(2, '0')}`
}

const PROGRESS_LABELS: Record<string, string> = {
  analyzing: '正在分析问题…',
  retrieving: '正在检索知识库…',
  recalling_memory: '正在读取长期记忆…',
  assembling_context: '正在整理上下文…',
  generating: '正在生成回复…',
}

function intentLabel(intent: string): string {
  return INTENT_LABELS[intent] ?? intent
}

function progressLabel(progress: string): string {
  return PROGRESS_LABELS[progress] ?? '正在处理…'
}

watch(
  () => {
    const last = props.messages.length > 0 ? props.messages[props.messages.length - 1] : null
    return `${props.messages.length}:${last?.content.length ?? 0}`
  },
  async () => {
    await nextTick()
    const el = scroller.value
    if (el) el.scrollTop = el.scrollHeight
  },
)

// 欢迎页的默认推荐（当后端未返回推荐时）
const DEFAULT_SUGGESTIONS: RecommendationItem[] = [
  { id: 'wifi-connect', icon: '◌', title: '设备连接', text: '小米手机怎么连接 Wi‑Fi？' },
  { id: 'after-sales', icon: '◇', title: '售后保障', text: '保修期是多久？可以退换吗？' },
  { id: 'order-progress', icon: '↗', title: '订单进度', text: '我的订单什么时候能到？' },
  { id: 'complaint', icon: '⚠', title: '我要投诉', text: '我要投诉你们的服务' },
]

// 对话中显示的推荐（每条助手消息后显示）
function getConversationRecommendations(): RecommendationItem[] {
  if (props.recommendations?.length) return props.recommendations
  return DEFAULT_SUGGESTIONS
}
</script>

<template>
  <div ref="scroller" class="chat-wrap">
    <!-- 欢迎页：无消息时显示 -->
    <div v-if="props.messages.length === 0" class="welcome-state">
      <div class="welcome-orb"><span>✦</span></div>
      <div class="eyebrow">ASTER SUPPORT · ONLINE</div>
      <h2>你好，有什么可以帮你？</h2>
      <p>我可以查询订单、处理售后、检索产品知识，并根据你的问题给出清晰的解决方案。</p>
      <div class="suggestion-grid">
        <button
          v-for="item in (props.recommendations?.length ? props.recommendations : DEFAULT_SUGGESTIONS)"
          :key="item.id"
          class="suggestion"
          type="button"
          @click="emit('suggest', item.text)"
        >
          <span>{{ item.icon }}</span>
          <div><strong>{{ item.title }}</strong><small>{{ item.text }}</small></div>
        </button>
      </div>
    </div>

    <!-- 对话消息 -->
    <div
      v-for="message in props.messages"
      :key="message.id"
      class="message-shell"
      :class="message.role"
    >
      <div v-if="message.role === 'assistant'" class="message-avatar assistant-avatar">✦</div>
      <div class="message-stack">
        <div class="message-meta">
          <strong>{{ message.role === 'user' ? '你' : 'Aster 客服 Agent' }}</strong>
          <span>{{ formatTime(message.createdAt) }}</span>
        </div>

        <div class="message" :class="[message.role, { error: message.error }]">
          <!-- pending: typing dots / progress hint -->
          <span v-if="message.role === 'assistant' && !message.content && message.streaming" class="progress-hint">
            <span class="typing-dots"><i></i><i></i><i></i></span>
            <template>{{ progressLabel(message.progress) }}</template>
          </span>

          <!-- assistant: sanitized markdown with typing cursor while streaming -->
          <div
            v-else-if="message.role === 'assistant'"
            class="md-body"
            :class="{ 'typing-cursor': message.streaming }"
            v-html="renderMarkdown(message.content)"
          ></div>

          <!-- user: plain text -->
          <template v-else>{{ message.content }}</template>
        </div>

        <!-- 助手消息的元数据 -->
        <template v-if="message.role === 'assistant' && !message.streaming && !message.error">
          <div v-if="message.intent || message.emotion || message.cached" class="badge-row">
            <span v-if="message.intent" class="badge intent">{{ intentLabel(message.intent) }}</span>
            <span
              v-if="message.emotion"
              class="badge"
              :class="`emotion-${message.emotion}`"
            >{{ EMOTION_ICONS[message.emotion] ?? '😐' }} {{ message.emotion }}<template v-if="message.emotionIntensity"> · {{ message.emotionIntensity }}/5</template></span>
            <span v-if="message.cached" class="badge cached">缓存命中</span>
          </div>

          <div v-if="message.intentDetail || message.slots" class="business-detail">
            <span v-if="message.intentDetail">业务意图：{{ intentLabel(message.intentDetail) }}</span>
            <span v-for="(value, key) in message.slots" :key="key">{{ key }}：{{ value }}</span>
          </div>
          <SourceChips v-if="message.sources?.length" :sources="message.sources" />
          <MessageFeedback v-if="message.content" :message="message" />

          <!-- ⭐ 对话中显示推荐问题 -->
          <div v-if="message === props.messages[props.messages.length - 1]" class="recommendation-section">
            <div class="recommendation-header">💡 你可能还想问：</div>
            <div class="suggestion-grid-inline">
              <button
                v-for="item in getConversationRecommendations()"
                :key="item.id"
                class="suggestion-inline"
                type="button"
                @click="emit('suggest', item.text)"
              >
                <span class="suggestion-icon">{{ item.icon }}</span>
                <span class="suggestion-title">{{ item.title }}</span>
              </button>
            </div>
          </div>
        </template>
      </div>
      <div v-if="message.role === 'user'" class="message-avatar user-avatar">你</div>
    </div>
  </div>
</template>

<style scoped>
.business-detail { display:flex; flex-wrap:wrap; gap:6px; margin-top:8px; font-size:12px; color:var(--muted, #a8b0c2); }
.business-detail span { padding:3px 7px; border-radius:999px; background:rgba(99,102,241,.10); border:1px solid rgba(99,102,241,.20); }

/* 推荐问题区域 */
.recommendation-section {
  margin-top: 12px;
  padding-top: 10px;
  border-top: 1px solid rgba(99, 102, 241, 0.12);
}

.recommendation-header {
  font-size: 12px;
  color: var(--accent-text, #6366f1);
  margin-bottom: 8px;
  font-weight: 500;
}

.suggestion-grid-inline {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.suggestion-inline {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 5px 10px;
  border: 1px solid rgba(99, 102, 241, 0.20);
  border-radius: 8px;
  background: rgba(99, 102, 241, 0.06);
  cursor: pointer;
  transition: 0.16s ease;
  font-size: 12px;
  color: var(--text-strong, #c8cee0);
}

.suggestion-inline:hover {
  border-color: var(--accent-text, #6366f1);
  background: rgba(99, 102, 241, 0.12);
}

.suggestion-icon {
  font-size: 14px;
}

.suggestion-title {
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  max-width: 120px;
}
</style>
