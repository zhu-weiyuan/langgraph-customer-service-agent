<script setup lang="ts">
import { computed } from 'vue'
import type { AnalyticsData, ObservabilitySnapshot, PrometheusSample } from '../api/client'
import AppIcon from './AppIcon.vue'

const props = defineProps<{
  analytics: AnalyticsData | null
  available: boolean
  observability: ObservabilitySnapshot | null
  observabilityLoading: boolean
}>()
const emit = defineEmits<{ refresh: [] }>()

interface BarDatum { key: string; label: string; count: number; color: string }

const INTENT_META: Record<string, { label: string; color: string }> = {
  consult: { label: '咨询', color: '#3b6ef6' },
  complaint: { label: '投诉', color: '#e5484d' },
  chat: { label: '闲聊', color: '#12a594' },
  ending: { label: '结束', color: '#e09315' },
}
const EMOTION_META: Record<string, { label: string; color: string }> = {
  neutral: { label: '平静', color: '#64748b' },
  angry: { label: '愤怒', color: '#e5484d' },
  sad: { label: '难过', color: '#7c6ff6' },
  anxious: { label: '焦虑', color: '#f08a38' },
  happy: { label: '开心', color: '#12a594' },
  positive: { label: '积极', color: '#12a594' },
  negative: { label: '消极', color: '#e5484d' },
}

function toBars(record: Record<string, number> | undefined, meta: Record<string, { label: string; color: string }>): BarDatum[] {
  if (!record) return []
  return Object.entries(record)
    .map(([key, count]) => ({ key, label: meta[key]?.label ?? key, count, color: meta[key]?.color ?? '#3b6ef6' }))
    .sort((a, b) => b.count - a.count)
}

const intentBars = computed(() => toBars(props.analytics?.intents, INTENT_META))
const emotionBars = computed(() => toBars(props.analytics?.emotions, EMOTION_META))
const endpointBars = computed(() => Object.entries(props.observability?.metrics.endpoint_requests ?? {}).sort((a, b) => b[1] - a[1]).slice(0, 8))
const readyChecks = computed(() => Object.entries(props.observability?.readiness.checks ?? {}))

const BAR_H = 30
const CHART_W = 420
const LABEL_W = 64
const COUNT_W = 40

function chartHeight(bars: BarDatum[]): number { return Math.max(bars.length * BAR_H, BAR_H) }
function barWidth(bars: BarDatum[], count: number): number {
  const max = Math.max(...bars.map((b) => b.count), 1)
  return Math.max((count / max) * (CHART_W - LABEL_W - COUNT_W), 3)
}

const avgRating = computed(() => props.analytics?.ratings?.average ?? 0)
const starLine = computed(() => '★★★★★'.slice(0, Math.round(avgRating.value)).padEnd(5, '☆'))

function fmt(value: number | undefined, digits = 0): string {
  if (value === undefined || !Number.isFinite(value)) return '—'
  return value.toLocaleString('zh-CN', { maximumFractionDigits: digits })
}
function formatUptime(seconds: number | undefined): string {
  if (!seconds || seconds < 60) return `${fmt(seconds ?? 0)} 秒`
  const m = Math.floor(seconds / 60)
  if (m < 60) return `${m} 分钟`
  const h = Math.floor(m / 60)
  return h < 24 ? `${h} 小时` : `${Math.floor(h / 24)} 天 ${h % 24} 小时`
}
function statusText(ok: boolean | undefined): string { return ok === undefined ? '未知' : ok ? '正常' : '异常' }
function statusClass(ok: boolean | undefined): string { return ok === undefined ? 'unknown' : ok ? 'ok' : 'bad' }
function sampleLabels(sample: PrometheusSample): string {
  const labels = Object.entries(sample.labels)
  return labels.length ? labels.map(([k, v]) => `${k}=${v}`).join(' · ') : '无标签'
}
</script>

<template>
  <div class="insights-board">
    <header class="board-header">
      <div>
        <div class="page-eyebrow">LIVE OBSERVABILITY & SERVICE ANALYTICS</div>
        <h1>服务运营洞察</h1>
        <p class="hero-sub">聚合进程运行指标、依赖健康度、业务意图与满意度数据</p>
      </div>
      <button type="button" class="btn-ghost" :disabled="props.observabilityLoading" @click="emit('refresh')">
        <AppIcon name="refresh" :size="15" :class="{ spinning: props.observabilityLoading }" />
        刷新数据
      </button>
    </header>

    <div v-if="!props.observability && !props.analytics" class="state-panel">
      <strong>暂无观测数据</strong>
      <p>请确认后端服务已启动，然后点击右上角“刷新数据”。</p>
    </div>

    <template v-if="props.observability">
      <section class="board-card span-12">
        <div class="card-head"><h3>系统健康与依赖</h3><span class="muted-text">{{ formatUptime(props.observability.health.uptime_seconds) }} 运行时长</span></div>
        <div class="health-grid">
          <div class="health-tile">
            <span class="health-indicator" :class="statusClass(props.observability.health.ok)"></span>
            <div><strong>API 服务</strong><small>{{ statusText(props.observability.health.ok) }} · v{{ props.observability.health.version ?? '—' }}</small></div>
          </div>
          <div class="health-tile">
            <span class="health-indicator" :class="statusClass(props.observability.readiness.ready)"></span>
            <div><strong>就绪探针</strong><small>{{ statusText(props.observability.readiness.ready) }} · {{ readyChecks.length }} 项检查</small></div>
          </div>
          <div class="health-tile">
            <span class="health-indicator" :class="statusClass(props.observability.health.llm?.reachable)"></span>
            <div><strong>LLM 推理服务</strong><small>{{ statusText(props.observability.health.llm?.reachable) }}</small></div>
          </div>
          <div class="health-tile">
            <span class="health-indicator" :class="statusClass(props.observability.health.redis?.available)"></span>
            <div><strong>Redis</strong><small>{{ props.observability.health.redis?.available ? '已连接' : '降级运行' }}</small></div>
          </div>
        </div>
        <div class="chip-line">
          <span v-for="([name, check]) in readyChecks" :key="name" class="mini-chip" :class="statusClass(check.ok)">
            {{ name }}：{{ statusText(check.ok) }}
          </span>
          <span class="mini-chip">对话记录 {{ fmt(props.observability.health.database?.conversations) }}</span>
          <span class="mini-chip">并发占用 {{ fmt(props.observability.health.rate_limiter?.active_concurrency) }}/{{ fmt(props.observability.health.rate_limiter?.max_concurrency) }}</span>
        </div>
      </section>

      <section class="board-card span-12">
        <div class="card-head"><h3>运行与成本指标</h3><span class="muted-text">Prometheus 进程内累计</span></div>
        <div class="metric-tile-grid">
          <div class="stat-tile"><span>HTTP 请求总量</span><strong>{{ fmt(props.observability.metrics.requests_total) }}</strong><small>错误 {{ fmt(props.observability.metrics.errors_total) }}</small></div>
          <div class="stat-tile"><span>平均接口延迟</span><strong>{{ fmt(props.observability.metrics.avg_latency_ms) }}<i> ms</i></strong><small>HTTP 服务端均值</small></div>
          <div class="stat-tile"><span>LLM 调用次数</span><strong>{{ fmt(props.observability.metrics.llm_requests_total) }}</strong><small>失败 {{ fmt(props.observability.metrics.llm_errors_total) }}</small></div>
          <div class="stat-tile"><span>输入 / 输出 Token</span><strong>{{ fmt(props.observability.metrics.llm_input_tokens) }} / {{ fmt(props.observability.metrics.llm_output_tokens) }}</strong><small>累计消耗</small></div>
          <div class="stat-tile"><span>RAG 命中率</span><strong>{{ props.observability.metrics.rag_hit_ratio === null ? '—' : `${(props.observability.metrics.rag_hit_ratio * 100).toFixed(1)}%` }}</strong><small>命中 {{ fmt(props.observability.metrics.rag_hits_total) }} 次</small></div>
          <div class="stat-tile"><span>限流触发</span><strong>{{ fmt(props.observability.metrics.rate_limit_total) }}</strong><small>Redis {{ props.observability.health.redis?.available ? '已接入' : '降级' }}</small></div>
          <div class="stat-tile"><span>反馈事件数</span><strong>{{ fmt(props.observability.metrics.feedback_total) }}</strong><small>点赞、点踩、评分与意见</small></div>
          <div class="stat-tile"><span>估算 LLM 成本</span><strong>¥{{ props.observability.metrics.llm_cost_yuan.toFixed(2) }}</strong><small>按当前进程统计</small></div>
        </div>
      </section>

      <section v-if="endpointBars.length" class="board-card span-12">
        <div class="card-head"><h3>高频接口请求分布</h3><span class="muted-text">Top {{ endpointBars.length }}</span></div>
        <div class="endpoint-bars">
          <div v-for="([endpoint, count]) in endpointBars" :key="endpoint" class="endpoint-bar-row">
            <code>{{ endpoint }}</code>
            <div class="bar-track"><i :style="{ width: `${(count / endpointBars[0][1]) * 100}%` }"></i></div>
            <strong>{{ fmt(count) }}</strong>
          </div>
        </div>
      </section>
    </template>

    <template v-if="props.available && props.analytics">
      <section class="board-card span-4 rating-card">
        <div class="card-head"><h3>用户满意度</h3><span class="muted-text">{{ props.analytics.ratings?.total ?? 0 }} 条评分</span></div>
        <div class="big-rating">{{ avgRating ? avgRating.toFixed(1) : '—' }}<small> / 5.0</small></div>
        <div class="star-display">{{ starLine }}</div>
        <div class="stat-line-list">
          <div><span>累计会话消息</span><strong>{{ props.analytics.total_conversations ?? 0 }}</strong></div>
          <div><span>平均回复长度</span><strong>{{ Math.round(props.analytics.avg_reply_length ?? 0) }} 字</strong></div>
          <div><span>自动创建工单</span><strong>{{ props.analytics.tickets?.total ?? 0 }}</strong></div>
        </div>
      </section>

      <section class="board-card span-4">
        <div class="card-head"><h3>意图分布</h3></div>
        <svg v-if="intentBars.length" class="svg-chart" :viewBox="`0 0 ${CHART_W} ${chartHeight(intentBars)}`" role="img" aria-label="意图分布">
          <g v-for="(bar, index) in intentBars" :key="bar.key" :transform="`translate(0, ${index * BAR_H})`">
            <text :x="0" :y="BAR_H / 2 + 4" font-size="12" fill="currentColor">{{ bar.label }}</text>
            <rect :x="LABEL_W" :y="BAR_H / 2 - 7" :width="barWidth(intentBars, bar.count)" height="14" rx="4" :fill="bar.color" opacity="0.85" />
            <text :x="LABEL_W + barWidth(intentBars, bar.count) + 8" :y="BAR_H / 2 + 4" font-size="12" fill="currentColor">{{ bar.count }}</text>
          </g>
        </svg>
        <p v-else class="muted-text">开始对话后显示意图分布</p>
      </section>

      <section class="board-card span-4">
        <div class="card-head"><h3>情绪分布</h3></div>
        <svg v-if="emotionBars.length" class="svg-chart" :viewBox="`0 0 ${CHART_W} ${chartHeight(emotionBars)}`" role="img" aria-label="情绪分布">
          <g v-for="(bar, index) in emotionBars" :key="bar.key" :transform="`translate(0, ${index * BAR_H})`">
            <text :x="0" :y="BAR_H / 2 + 4" font-size="12" fill="currentColor">{{ bar.label }}</text>
            <rect :x="LABEL_W" :y="BAR_H / 2 - 7" :width="barWidth(emotionBars, bar.count)" height="14" rx="4" :fill="bar.color" opacity="0.85" />
            <text :x="LABEL_W + barWidth(emotionBars, bar.count) + 8" :y="BAR_H / 2 + 4" font-size="12" fill="currentColor">{{ bar.count }}</text>
          </g>
        </svg>
        <p v-else class="muted-text">开始对话后显示情绪分布</p>
      </section>
    </template>

    <details v-if="props.observability" class="board-card span-12 raw-details">
      <summary>查看原始 Prometheus 采样（{{ props.observability.metrics.samples.length }} 条）</summary>
      <div class="raw-table-wrap">
        <table class="sku-table">
          <thead><tr><th>指标名</th><th>标签</th><th>数值</th></tr></thead>
          <tbody>
            <tr v-for="(s, i) in props.observability.metrics.samples" :key="i">
              <td><code>{{ s.name }}</code></td><td>{{ sampleLabels(s) }}</td><td>{{ fmt(s.value, 4) }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </details>
  </div>
</template>
