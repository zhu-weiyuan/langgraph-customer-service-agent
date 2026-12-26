<script setup lang="ts">
import { useUiStore } from '../stores/ui'
import AppIcon from './AppIcon.vue'

const ui = useUiStore()
const ICONS: Record<string, string> = { success: 'check', error: 'alert', info: 'info' }
</script>

<template>
  <div class="toast-stack" aria-live="polite">
    <div v-for="toast in ui.toasts" :key="toast.id" class="toast-item" :class="toast.kind">
      <AppIcon :name="ICONS[toast.kind] || 'info'" :size="17" />
      <span>{{ toast.text }}</span>
      <button type="button" aria-label="关闭提示" @click="ui.dismissToast(toast.id)">
        <AppIcon name="close" :size="14" />
      </button>
    </div>
  </div>
</template>
