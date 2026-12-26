<script setup lang="ts">
import { computed } from 'vue'
import { useUiStore } from '../stores/ui'
import AppIcon from './AppIcon.vue'

const ui = useUiStore()

const healthClass = computed(() => {
  if (ui.healthOk === null) return 'unknown'
  return ui.healthOk ? 'ok' : 'down'
})

const healthLabel = computed(() => {
  if (ui.healthOk === null) return '连接检测中'
  return ui.healthOk ? '服务在线' : '服务不可用'
})
</script>

<template>
  <div class="status-cluster">
    <span
      class="status-pill"
      :title="ui.healthVersion ? `版本 ${ui.healthVersion} · 已运行 ${ui.uptimeSeconds}s` : healthLabel"
    >
      <span class="status-dot" :class="healthClass"></span>
      <span class="status-label">{{ healthLabel }}</span>
    </span>
    <button
      class="icon-btn"
      type="button"
      :title="ui.theme === 'dark' ? '切换为浅色主题' : '切换为深色主题'"
      @click="ui.toggleTheme()"
    >
      <AppIcon :name="ui.theme === 'dark' ? 'sun' : 'moon'" :size="17" />
    </button>
  </div>
</template>
