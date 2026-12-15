<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import SessionSidebar from './components/SessionSidebar.vue'
import MessageList from './components/MessageList.vue'
import ChatInput from './components/ChatInput.vue'
import AnalyticsPanel from './components/AnalyticsPanel.vue'
import StatusBar from './components/StatusBar.vue'
import ToastStack from './components/ToastStack.vue'
import LoginModal from './components/LoginModal.vue'
import MemoryPanel from './components/MemoryPanel.vue'
import VoiceInput from './components/VoiceInput.vue'
import { useChatStore } from './stores/chat'
import { useUiStore } from './stores/ui'

const store = useChatStore()
const ui = useUiStore()

const chatInput = ref<InstanceType<typeof ChatInput> | null>(null)
const messageCount = computed(() => store.messages.length)
const memoryCount = computed(() => store.memories.length)

function onSuggest(text: string) {
  chatInput.value?.setText(text)
}

/** The voice backend persists the turn; keep the on-screen list in sync immediately. */
function onVoiceExchange(transcript: string, reply: string) {
  store.applyVoiceExchange(transcript, reply)
}

function onSelectSession(sessionId: string) {
  ui.sidebarOpen = false
  void store.selectSession(sessionId)
}

function onNewSession() {
  ui.sidebarOpen = false
  store.newSession()
}

/** Called after a successful login (from LoginModal) or a restored session. */
async function afterAuth() {
  if (await ui.verifyMe()) {
    await store.bootstrap()
    return
  }
  // Never bootstrap as an anonymous user after authentication failed; that
  // would make PostgreSQL-backed history appear to have disappeared.
  ui.clearAuth()
  ui.toast('error', '登录状态验证失败，请重新登录')
}

function onLogout() {
  ui.logout()
  store.resetForUser()
}

function onKeydown(event: KeyboardEvent) {
  if (!ui.auth.isLoggedIn) return
  if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 'k') {
    event.preventDefault()
    onNewSession()
  }
}

/** Refresh both independent data sources behind the Insights panel. */
async function refreshInsights() {
  await Promise.all([store.reloadAnalytics(), store.reloadObservability()])
}

onMounted(() => {
  ui.startHealthPolling()
  window.addEventListener('keydown', onKeydown)
  // The HttpOnly refresh cookie is the source of truth. Do this even if the
  // browser has no localStorage/cookie display hints, otherwise a valid server
  // session cannot restore PostgreSQL conversation history after a hard reload.
  ui.restoreAuth()
  void afterAuth()
})

onBeforeUnmount(() => {
  ui.stopHealthPolling()
  window.removeEventListener('keydown', onKeydown)
})
</script>

<template>
  <div class="app-shell">
    <div class="ambient ambient-one"></div>
    <div class="ambient ambient-two"></div>

    <!-- Not logged in: the login gate is the whole screen. -->
    <LoginModal v-if="!ui.auth.isLoggedIn" @authenticated="() => void afterAuth()" />

    <template v-else>
      <header class="topbar">
        <div class="product-mark">
          <button class="icon-button sidebar-toggle" title="会话列表" @click="ui.toggleSidebar()">☰</button>
          <div class="logo-orb"><span>✦</span></div>
          <div>
            <div class="product-name">Aster <span>Support</span></div>
            <div class="product-subtitle">AI CUSTOMER OPERATIONS</div>
          </div>
        </div>

        <div class="topbar-actions">
          <StatusBar />
          <button
            class="icon-button"
            :class="{ active: ui.memoryOpen }"
            title="查看我的长期记忆"
            @click="ui.toggleMemory()"
          >🧠 记忆<span v-if="memoryCount" class="count-badge">{{ memoryCount }}</span></button>
          <button
            class="icon-button"
            :class="{ active: ui.analyticsOpen }"
            title="切换洞察面板"
            @click="ui.toggleAnalytics()"
          >📊 洞察</button>
          <div class="user-chip" :title="`已登录：${ui.auth.username}`">
            <span class="user-avatar-mini">{{ ui.auth.username.slice(0, 1).toUpperCase() }}</span>
            <span class="user-name">{{ ui.auth.username }}</span>
            <button class="user-logout" title="登出" @click="onLogout">登出</button>
          </div>
        </div>
      </header>

      <div class="workspace" :class="{ 'no-analytics': !ui.analyticsOpen, 'analytics-open': ui.analyticsOpen }">
        <section class="left-rail glass-panel" :class="{ open: ui.sidebarOpen }">
          <SessionSidebar
            :sessions="store.filteredSessions"
            :active-session-id="store.sessionId"
            :search="store.sessionSearch"
            :available="store.sessionsAvailable"
            @select="onSelectSession"
            @new-session="onNewSession"
            @update-search="store.sessionSearch = $event"
          />
        </section>

        <main class="conversation glass-panel">
          <div class="conversation-header">
            <div class="conversation-title">
              <div class="title-icon">◌</div>
              <div>
                <div class="eyebrow">当前会话</div>
                <h1>售后支持对话</h1>
              </div>
            </div>
            <div class="conversation-actions">
              <span class="message-count">{{ messageCount }} 条消息</span>
            </div>
          </div>

          <MessageList
            :messages="store.messages"
            :recommendations="store.recommendations"
            @suggest="onSuggest"
            @operation-completed="() => void store.reloadObservability()"
          />

          <VoiceInput
            :session-id="store.sessionId"
            :access-token="ui.auth.token"
            :disabled="store.loading"
            :session-ready="store.sessions.some((item) => item.session_id === store.sessionId)"
            @exchange="onVoiceExchange"
          />

          <ChatInput
            ref="chatInput"
            :loading="store.loading"
            :can-cancel="store.canCancel"
            @send="store.send"
            @cancel="store.cancelStreaming()"
          />
        </main>

        <section v-if="ui.analyticsOpen" class="right-rail glass-panel">
          <AnalyticsPanel
            :analytics="store.analytics"
            :available="store.analyticsAvailable"
            :observability="store.observability"
            :observability-loading="store.observabilityLoading"
            @refresh="refreshInsights"
          />
        </section>
      </div>

      <MemoryPanel v-if="ui.memoryOpen" />
    </template>

    <ToastStack />
  </div>
</template>
