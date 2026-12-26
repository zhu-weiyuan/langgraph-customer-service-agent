<script setup lang="ts">
import { ref } from 'vue'
import type { RagSource } from '../api/client'
import AppIcon from './AppIcon.vue'

const props = defineProps<{ sources: RagSource[] }>()
const open = ref(false)
const expanded = ref<number | null>(null)

function labelOf(source: RagSource, index: number): string {
  return source.title || source.source || source.url || `来源 ${index + 1}`
}
</script>

<template>
  <div class="sources-block">
    <button class="sources-toggle" type="button" @click="open = !open">
      <AppIcon name="chevron" :size="13" :class="{ rotated: open }" />
      <span>参考来源 · {{ props.sources.length }}</span>
    </button>
    <div v-if="open" class="sources-panel">
      <div class="source-list">
        <template v-for="(source, index) in props.sources" :key="index">
          <a
            v-if="source.url"
            class="source-item"
            :href="source.url"
            target="_blank"
            rel="noopener noreferrer"
          >
            <span class="source-num">{{ index + 1 }}</span>
            <span>{{ labelOf(source, index) }}</span>
            <AppIcon name="external" :size="12" />
          </a>
          <button v-else type="button" class="source-item" @click="expanded = expanded === index ? null : index">
            <span class="source-num">{{ index + 1 }}</span>
            <span>{{ labelOf(source, index) }}</span>
            <small v-if="typeof source.score === 'number'">{{ source.score.toFixed(2) }}</small>
          </button>
        </template>
      </div>
      <p v-if="expanded !== null && props.sources[expanded]?.snippet" class="source-snippet">
        {{ props.sources[expanded]?.snippet }}
      </p>
    </div>
  </div>
</template>
