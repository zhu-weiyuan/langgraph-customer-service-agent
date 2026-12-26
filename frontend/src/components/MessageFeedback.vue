<script setup lang="ts">
import type { UiMessage } from '../stores/chat'
import { useChatStore } from '../stores/chat'
import AppIcon from './AppIcon.vue'

const props = defineProps<{ message: UiMessage }>()
const store = useChatStore()

function closeComment() {
  const feedback = props.message.feedback
  if (feedback) feedback.commentOpen = false
}
</script>

<template>
  <div v-if="props.message.feedback" class="feedback-wrap">
    <div class="feedback-bar">
      <button
        type="button"
        class="fb-btn"
        :class="{ active: props.message.feedback.reaction === '👍' }"
        title="有帮助"
        @click="store.react(props.message.id, '👍')"
      >
        <AppIcon name="thumbUp" :size="14" />
      </button>
      <button
        type="button"
        class="fb-btn"
        :class="{ active: props.message.feedback.reaction === '👎' }"
        title="没帮助"
        @click="store.react(props.message.id, '👎')"
      >
        <AppIcon name="thumbDown" :size="14" />
      </button>
      <span class="fb-divider"></span>
      <button
        v-for="star in 5"
        :key="star"
        type="button"
        class="star-btn"
        :class="{ active: star <= props.message.feedback.stars }"
        :title="`${star} 星`"
        @click="store.rate(props.message.id, star)"
      >★</button>
      <span v-if="props.message.feedback.commentSubmitted || props.message.feedback.stars > 0" class="fb-thanks">感谢反馈</span>
    </div>

    <div v-if="props.message.feedback.commentOpen && !props.message.feedback.commentSubmitted" class="comment-box">
      <textarea
        v-model="props.message.feedback.comment"
        rows="2"
        maxlength="1000"
        placeholder="哪一点没帮到你？详细描述会帮助我们改进检索与提示词…"
      ></textarea>
      <div class="comment-actions">
        <button class="btn-ghost sm" type="button" @click="closeComment">取消</button>
        <button
          class="btn-primary sm"
          type="button"
          :disabled="!props.message.feedback.comment.trim()"
          @click="store.submitComment(props.message.id)"
        >提交意见</button>
      </div>
    </div>
  </div>
</template>
