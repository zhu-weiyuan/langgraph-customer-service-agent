<script setup lang="ts">
import { computed, nextTick, ref } from 'vue'
import AppIcon from './AppIcon.vue'

const MAX_LENGTH = 4000
const props = defineProps<{ loading: boolean; canCancel: boolean }>()
const emit = defineEmits<{ send: [message: string]; cancel: [] }>()

const text = ref('')
const textareaEl = ref<HTMLTextAreaElement | null>(null)
const remaining = computed(() => MAX_LENGTH - text.value.length)

const QUICK_PROMPTS = [
  { label: '售后保障', text: '保修期是多久？可以退换吗？' },
  { label: '查询物流', text: '我的订单什么时候能到？' },
  { label: 'Wi-Fi 连接', text: '小米手机怎么连接 Wi-Fi？' },
  { label: '近一年新品', text: '帮我推荐两款近一年新出的大电池红米手机' },
]

function resize() {
  void nextTick(() => {
    const el = textareaEl.value
    if (!el) return
    el.style.height = 'auto'
    el.style.height = `${Math.min(el.scrollHeight, 180)}px`
  })
}

function submit() {
  const value = text.value.trim()
  if (!value || props.loading || value.length > MAX_LENGTH) return
  emit('send', value)
  text.value = ''
  resize()
}

function setText(value: string) {
  text.value = value
  resize()
  textareaEl.value?.focus()
}

function pickPrompt(value: string) {
  setText(value)
}

defineExpose({ setText })
</script>

<template>
  <div class="composer-zone">
    <div class="quick-prompts">
      <button
        v-for="prompt in QUICK_PROMPTS"
        :key="prompt.label"
        type="button"
        class="prompt-chip"
        :disabled="props.loading"
        @click="pickPrompt(prompt.text)"
      >
        {{ prompt.label }}
      </button>
    </div>
    <div class="input-bar" :class="{ busy: props.loading }">
      <textarea
        ref="textareaEl"
        v-model="text"
        rows="1"
        :maxlength="MAX_LENGTH"
        placeholder="输入问题或机型需求，例如：2500 元以内哪款红米续航和快充最均衡？"
        @input="resize"
        @keydown.enter.exact.prevent="submit"
      />
      <button v-if="props.canCancel" class="stop-btn" type="button" title="停止生成" @click="emit('cancel')">
        <AppIcon name="stop" :size="15" />
        <span>停止</span>
      </button>
      <button
        v-else
        class="send-btn"
        type="button"
        :disabled="props.loading || !text.trim()"
        title="发送 (Enter)"
        @click="submit"
      >
        <AppIcon :name="props.loading ? 'refresh' : 'send'" :size="17" :class="{ spinning: props.loading }" />
      </button>
    </div>
    <div class="composer-footnote">
      <span>Enter 发送 · Shift+Enter 换行</span>
      <em v-if="text.length > 3000" class="char-count" :class="{ limit: remaining < 200 }">{{ text.length }}/{{ MAX_LENGTH }}</em>
    </div>
  </div>
</template>
