<script setup lang="ts">
import type { SessionSummary } from '../api/client'
import AppIcon from './AppIcon.vue'

defineProps<{
  sessions: SessionSummary[]
  activeSessionId: string
  search: string
  available: boolean
}>()

const emit = defineEmits<{
  select: [sessionId: string]
  newSession: []
  updateSearch: [value: string]
}>()

function formatTime(value?: string): string {
  if (!value) return '新会话'
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return '新会话'
  const diffMs = Date.now() - date.getTime()
  if (diffMs < 60_000) return '刚刚'
  if (diffMs < 3_600_000) return `${Math.floor(diffMs / 60_000)} 分钟前`
  if (diffMs < 86_400_000) return `${Math.floor(diffMs / 3_600_000)} 小时前`
  return `${date.getMonth() + 1}/${date.getDate()}`
}

function titleOf(session: SessionSummary): string {
  return session.title?.trim() || '未命名会话'
}
</script>

<template>
  <aside class="session-panel">
    <div class="session-panel-head">
      <span class="panel-label">会话列表</span>
      <button class="icon-btn sm" type="button" title="新建会话 (Ctrl+K)" @click="emit('newSession')">
        <AppIcon name="plus" :size="16" />
      </button>
    </div>

    <button class="new-session-btn" type="button" @click="emit('newSession')">
      <AppIcon name="plus" :size="15" />
      <span>新建咨询</span>
      <kbd>Ctrl K</kbd>
    </button>

    <label class="search-field">
      <AppIcon name="search" :size="15" />
      <input
        :value="search"
        type="search"
        placeholder="搜索历史会话"
        @input="emit('updateSearch', ($event.target as HTMLInputElement).value)"
      />
    </label>

    <div class="session-list">
      <button
        v-for="session in sessions"
        :key="session.session_id"
        type="button"
        class="session-card"
        :class="{ active: session.session_id === activeSessionId }"
        @click="emit('select', session.session_id)"
      >
        <div class="session-card-top">
          <span class="session-kind">售后对话</span>
          <span class="session-time">{{ formatTime(session.last_active) }}</span>
        </div>
        <strong class="session-title">{{ titleOf(session) }}</strong>
        <span class="session-count">{{ session.message_count }} 条消息</span>
      </button>

      <div v-if="!sessions.length" class="empty-sessions">
        <template v-if="available">
          <p>暂无历史会话</p>
          <small>发送第一条消息后自动保存在这里</small>
        </template>
        <template v-else>
          <p>会话目录暂不可用</p>
          <small>请确认后端服务与数据库连接正常</small>
        </template>
      </div>
    </div>

    <div class="session-panel-foot">
      <AppIcon name="shield" :size="15" />
      <span>知识库 + 结构化机型库混合检索</span>
    </div>
  </aside>
</template>
