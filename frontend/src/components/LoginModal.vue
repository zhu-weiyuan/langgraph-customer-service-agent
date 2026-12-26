<script setup lang="ts">
import { ref } from 'vue'
import { useUiStore } from '../stores/ui'
import AppIcon from './AppIcon.vue'

const emit = defineEmits<{ authenticated: [] }>()
const ui = useUiStore()

const mode = ref<'login' | 'register'>('login')
const username = ref('')
const password = ref('')
const displayName = ref('')
const usePassword = ref(false)
const submitting = ref(false)

async function submit() {
  if (submitting.value) return
  const name = username.value.trim()
  if (!name) {
    ui.toast('error', '请输入用户名')
    return
  }
  submitting.value = true
  try {
    const ok = mode.value === 'login'
      ? await ui.login(name, usePassword.value ? password.value : undefined)
      : await ui.register(name, usePassword.value ? password.value : undefined, displayName.value.trim() || name)
    if (ok) emit('authenticated')
  } finally {
    submitting.value = false
  }
}

function switchMode(next: 'login' | 'register') {
  mode.value = next
  usePassword.value = next === 'register'
}
</script>

<template>
  <section class="auth-screen">
    <div class="auth-brand-pane">
      <div class="brand-badge"><AppIcon name="spark" :size="22" /></div>
      <h1>Aster 智能服务工作台</h1>
      <p class="auth-lead">把对话式售后、官方参数核验过的机型资料库和实时运营洞察放在同一个工作台里。</p>
      <ul class="auth-feature-list">
        <li><AppIcon name="chat" :size="18" /><span>流式对话、情绪识别、超轮次自动转人工</span></li>
        <li><AppIcon name="phone" :size="18" /><span>近一年小米 / 红米机型库，参数与价格口径可追溯</span></li>
        <li><AppIcon name="brain" :size="18" /><span>长期记忆隔离与透明的用户删除权</span></li>
      </ul>
    </div>

    <form class="auth-form-card" @submit.prevent="submit">
      <div class="auth-tabs" role="tablist">
        <button type="button" role="tab" :aria-selected="mode === 'login'" :class="{ active: mode === 'login' }" @click="switchMode('login')">登录</button>
        <button type="button" role="tab" :aria-selected="mode === 'register'" :class="{ active: mode === 'register' }" @click="switchMode('register')">注册账号</button>
      </div>

      <h2>{{ mode === 'login' ? '欢迎回来' : '创建服务账号' }}</h2>
      <p class="auth-hint">
        {{ mode === 'login' ? '使用账号密码登录可同步历史会话与长期记忆。' : '注册后即可拥有独立的会话记录与长期记忆空间。' }}
      </p>

      <label class="field">
        <span>用户名</span>
        <input v-model="username" type="text" autocomplete="username" placeholder="例如 alice" maxlength="128" autofocus />
      </label>

      <label v-if="mode === 'register'" class="field">
        <span>显示名称（选填）</span>
        <input v-model="displayName" type="text" placeholder="默认使用用户名" maxlength="128" />
      </label>

      <template v-if="usePassword">
        <label class="field">
          <span>密码</span>
          <input v-model="password" type="password" :autocomplete="mode === 'login' ? 'current-password' : 'new-password'" placeholder="输入密码" maxlength="256" />
        </label>
      </template>

      <label v-if="mode === 'login'" class="checkbox-line">
        <input v-model="usePassword" type="checkbox" />
        <span>使用密码登录（生产环境必须勾选）</span>
      </label>

      <button class="btn-primary auth-submit" type="submit" :disabled="submitting">
        {{ submitting ? '请稍候…' : mode === 'login' ? '登录工作台' : '注册并登录' }}
      </button>
      <p class="auth-footnote">访问令牌仅保存在内存中，刷新页面通过安全 Cookie 自动续期。</p>
    </form>
  </section>
</template>
