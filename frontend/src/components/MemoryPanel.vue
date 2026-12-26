<script setup lang="ts">
import { computed } from 'vue'
import type { MemoryItem } from '../api/client'
import { useChatStore } from '../stores/chat'
import { useUiStore } from '../stores/ui'
import AppIcon from './AppIcon.vue'

const chat = useChatStore()
const ui = useUiStore()

interface MemoryGroup { kind: string; label: string; icon: string; items: MemoryItem[] }

const KIND_META: Record<string, { label: string; icon: string; order: number }> = {
  preference: { label: '个人偏好', icon: 'spark', order: 0 },
  issue: { label: '历史问题', icon: 'chat', order: 1 },
  fact: { label: '身份与事实', icon: 'shield', order: 2 },
}

const groups = computed<MemoryGroup[]>(() => {
  const buckets = new Map<string, MemoryItem[]>()
  for (const item of chat.memories) {
    const kind = KIND_META[item.kind] ? item.kind : 'fact'
    const list = buckets.get(kind) ?? []
    list.push(item)
    buckets.set(kind, list)
  }
  return [...buckets.entries()]
    .map(([kind, items]) => ({
      kind,
      label: KIND_META[kind]?.label ?? kind,
      icon: KIND_META[kind]?.icon ?? 'info',
      items: items.slice().sort((a, b) => b.importance - a.importance),
    }))
    .sort((a, b) => (KIND_META[a.kind]?.order ?? 9) - (KIND_META[b.kind]?.order ?? 9))
})

function importancePct(item: MemoryItem): number {
  return Math.round(Math.max(0, Math.min(1, item.importance)) * 100)
}
</script>

<template>
  <div class="drawer-backdrop" @click.self="ui.memoryOpen = false">
    <aside class="side-drawer" role="dialog" aria-label="我的长期记忆">
      <header class="drawer-head">
        <div>
          <div class="page-eyebrow">LONG-TERM MEMORY</div>
          <h2>我的长期记忆</h2>
        </div>
        <div class="row-actions">
          <button type="button" class="icon-btn" title="刷新记忆" @click="chat.reloadMemories()">
            <AppIcon name="refresh" :size="16" :class="{ spinning: chat.memoriesLoading }" />
          </button>
          <button type="button" class="icon-btn" title="关闭" @click="ui.memoryOpen = false">
            <AppIcon name="close" :size="18" />
          </button>
        </div>
      </header>

      <p class="drawer-intro">助手记住的偏好、身份与历史问题会跨会话保留。你可以随时删除任意一条，删除后立即失效。</p>

      <div v-if="chat.memoriesError" class="error-banner" role="alert">
        <strong>刷新失败</strong>
        <p>{{ chat.memoriesError }}</p>
        <small v-if="chat.memories.length">已保留上次加载的 {{ chat.memories.length }} 条记忆，不会因网络抖动误显示为空。</small>
      </div>

      <div v-if="chat.memoriesLoading && !chat.memories.length" class="state-panel">
        <div class="spinner-ring"></div>
        <p>正在加载记忆…</p>
      </div>

      <div v-else-if="!chat.memories.length && !chat.memoriesError" class="state-panel">
        <strong>还没有长期记忆</strong>
        <p>多聊几轮后，助手会把重要的偏好与历史问题整理到这里。</p>
      </div>

      <div v-else class="memory-groups">
        <section v-for="group in groups" :key="group.kind" class="memory-group">
          <div class="memory-group-head">
            <AppIcon :name="group.icon" :size="16" />
            <h3>{{ group.label }}</h3>
            <span class="count-badge">{{ group.items.length }}</span>
          </div>
          <div v-for="item in group.items" :key="item.id" class="memory-card">
            <p>{{ item.content }}</p>
            <div class="memory-meta-row">
              <div class="importance-bar"><i :style="{ width: `${importancePct(item)}%` }"></i></div>
              <span>重要度 {{ importancePct(item) }}%</span>
              <button type="button" class="text-danger-btn" title="删除这条记忆" @click="chat.removeMemory(item.id)">删除</button>
            </div>
          </div>
        </section>
      </div>
    </aside>
  </div>
</template>
