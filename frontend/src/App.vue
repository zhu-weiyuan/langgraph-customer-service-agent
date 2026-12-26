<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import SessionSidebar from './components/SessionSidebar.vue'
import MessageList from './components/MessageList.vue'
import ChatInput from './components/ChatInput.vue'
import AnalyticsPanel from './components/AnalyticsPanel.vue'
import StatusBar from './components/StatusBar.vue'
import ToastStack from './components/ToastStack.vue'
import LoginModal from './components/LoginModal.vue'
import MemoryPanel from './components/MemoryPanel.vue'
import VoiceInput from './components/VoiceInput.vue'
import DeviceCatalogView from './components/DeviceCatalogView.vue'
import AppIcon from './components/AppIcon.vue'
import { useChatStore } from './stores/chat'
import { useUiStore } from './stores/ui'

type ViewKey = 'chat' | 'catalog' | 'insights'

const store = useChatStore()
const ui = useUiStore()

const activeView = ref<ViewKey>('chat')
const sessionRailOpen = ref(true)
const chatInput = ref<InstanceType<typeof ChatInput> | null>(null)
const memoryCount = computed(() => store.memories.length)

const NAV_ITEMS: Array<{ key: ViewKey; label: string; icon: string; title: string; subtitle: string }> = [
  { key: 'chat', label: '对话', icon: 'chat', title: '售后对话工作台', subtitle: '流式回复 · 参数检索 · 人机协同' },
  { key: 'catalog', label: '机型库', icon: 'phone', title: '近一年机型资料库', subtitle: '小米 / REDMI · 结构化参数与 SKU 价格' },
  { key: 'insights', label: '洞察', icon: 'chart', title: '服务运营洞察', subtitle: '依赖健康度 · 接口延迟 · 意图与满意度' },
]

const currentNav = computed(() => NAV_ITEMS.find((n) => n.key === activeView.value) || NAV_ITEMS[0])

function onSuggest(text: string) {
  chatInput.value?.setText(text)
}

function onVoiceExchange(transcript: string, reply: string) {
  store.applyVoiceExchange(transcript, reply)
}

function onSelectSession(sessionId: string) {
  ui.sidebarOpen = false
  activeView.value = 'chat'
  void store.selectSession(sessionId)
}

function onNewSession() {
  ui.sidebarOpen = false
  activeView.value = 'chat'
  store.newSession()
}

async function askInChat(text: string) {
  activeView.value = 'chat'
  // Start a clean conversation so phone consultations do not inherit an unrelated ticket context.
  store.newSession()
  await nextTick()
  chatInput.value?.setText('')
  void store.send(text)
}

async function afterAuth() {
  if (await ui.verifyMe()) {
    await store.bootstrap()
    return
  }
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
  if (event.key === 'Escape') {
    ui.sidebarOpen = false
  }
}

async function refreshInsights() {
  await Promise.all([store.reloadAnalytics(), store.reloadObservability()])
}

watch(() => ui.memoryOpen, (open) => {
  if (open) void store.reloadMemories()
})

onMounted(() => {
  ui.startHealthPolling()
  window.addEventListener('keydown', onKeydown)
  ui.restoreAuth()
  void afterAuth()
})

onBeforeUnmount(() => {
  ui.stopHealthPolling()
  window.removeEventListener('keydown', onKeydown)
})
</script>

<template>
  <div class="app-root">
    <LoginModal v-if="!ui.auth.isLoggedIn" @authenticated="() => void afterAuth()" />

    <div v-else class="app-shell">
      <nav class="app-rail" aria-label="主导航">
        <div class="rail-brand" title="Aster 智能服务">A</div>
        <div class="rail-nav">
          <button
            v-for="item in NAV_ITEMS"
            :key="item.key"
            type="button"
            class="rail-btn"
            :class="{ active: activeView === item.key }"
            :title="item.title"
            @click="activeView = item.key"
          >
            <AppIcon :name="item.icon" :size="20" />
            <span>{{ item.label }}</span>
          </button>
        </div>
        <div class="rail-bottom">
          <button type="button" class="rail-btn" title="我的长期记忆" @click="ui.toggleMemory()">
            <AppIcon name="brain" :size="20" />
            <span>记忆</span>
          </button>
          <button
            type="button"
            class="rail-avatar"
            :title="`退出登录：${ui.auth.username}`"
            @click="onLogout"
          >
            {{ ui.auth.username.slice(0, 1).toUpperCase() }}
          </button>
        </div>
      </nav>

      <div class="shell-main">
        <header class="topbar">
          <div class="topbar-left">
            <button type="button" class="icon-btn mobile-only-btn" title="打开会话列表" @click="ui.sidebarOpen = true">
              <AppIcon name="menu" :size="19" />
            </button>
            <button
              v-if="activeView === 'chat'"
              type="button"
              class="icon-btn desktop-only-btn"
              :title="sessionRailOpen ? '收起会话栏' : '展开会话栏'"
              @click="sessionRailOpen = !sessionRailOpen"
            >
              <AppIcon name="panel" :size="18" />
            </button>
            <div class="topbar-titles">
              <h1>{{ currentNav.title }}</h1>
              <p>{{ currentNav.subtitle }}</p>
            </div>
          </div>

          <div class="topbar-right">
            <StatusBar />
            <button type="button" class="btn-ghost sm memory-top-btn" @click="ui.toggleMemory()">
              <AppIcon name="brain" :size="15" />
              记忆
              <span v-if="memoryCount" class="count-badge">{{ memoryCount }}</span>
            </button>
            <div class="user-chip" :title="`当前用户：${ui.auth.username}`">
              <span class="user-avatar">{{ ui.auth.username.slice(0, 1).toUpperCase() }}</span>
              <span class="user-name">{{ ui.auth.username }}</span>
              <button type="button" class="logout-btn" title="退出登录" @click="onLogout">
                <AppIcon name="logout" :size="15" />
              </button>
            </div>
          </div>
        </header>

        <main class="view-host">
          <section v-show="activeView === 'chat'" class="chat-workspace">
            <div v-if="ui.sidebarOpen" class="mobile-sidebar-backdrop" @click="ui.sidebarOpen = false"></div>
            <div class="session-pane" :class="{ 'desktop-collapsed': !sessionRailOpen, 'mobile-open': ui.sidebarOpen }">
              <SessionSidebar
                :sessions="store.filteredSessions"
                :active-session-id="store.sessionId"
                :search="store.sessionSearch"
                :available="store.sessionsAvailable"
                @select="onSelectSession"
                @new-session="onNewSession"
                @update-search="store.sessionSearch = $event"
              />
            </div>

            <div class="chat-main-col">
              <MessageList
                :messages="store.messages"
                :recommendations="store.recommendations"
                @suggest="onSuggest"
              />
              <div class="composer-dock">
                <div class="composer-inner">
                  <div class="voice-strip">
                    <VoiceInput
                      :session-id="store.sessionId"
                      :access-token="ui.auth.token"
                      :disabled="store.loading"
                      :session-ready="store.sessions.some((item) => item.session_id === store.sessionId)"
                      @exchange="onVoiceExchange"
                    />
                  </div>
                  <ChatInput
                    ref="chatInput"
                    :loading="store.loading"
                    :can-cancel="store.canCancel"
                    @send="store.send"
                    @cancel="store.cancelStreaming()"
                  />
                </div>
              </div>
            </div>
          </section>

          <section v-show="activeView === 'catalog'" class="scroll-page">
            <DeviceCatalogView @ask="(text: string) => void askInChat(text)" />
          </section>

          <section v-show="activeView === 'insights'" class="scroll-page">
            <AnalyticsPanel
              :analytics="store.analytics"
              :available="store.analyticsAvailable"
              :observability="store.observability"
              :observability-loading="store.observabilityLoading"
              @refresh="refreshInsights"
            />
          </section>
        </main>
      </div>

      <MemoryPanel v-if="ui.memoryOpen" />
    </div>

    <ToastStack />
  </div>
</template>
