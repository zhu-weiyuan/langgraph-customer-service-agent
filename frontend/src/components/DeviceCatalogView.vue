<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useCatalogStore } from '../stores/catalog'
import type { PhoneModel } from '../api/client'
import AppIcon from './AppIcon.vue'

const emit = defineEmits<{ ask: [text: string] }>()
const store = useCatalogStore()

const queryInput = ref('')
const compareOpen = ref(false)
let debounceTimer = 0

watch(queryInput, (val) => {
  window.clearTimeout(debounceTimer)
  debounceTimer = window.setTimeout(() => {
    if (store.filters.q !== val) {
      store.filters.q = val
      void store.loadModels()
    }
  }, 260)
})

onBeforeUnmount(() => window.clearTimeout(debounceTimer))

onMounted(async () => {
  await store.ensureMeta()
  if (!store.items.length && !store.loading) await store.loadModels()
})

function applyFilters() {
  void store.loadModels()
}

function resetAll() {
  queryInput.value = ''
  store.resetFilters()
}

function priceOf(m: PhoneModel): string {
  const p = m.reference_price_cny ?? m.official_snapshot_price_cny
  return p ? p.toLocaleString('zh-CN') : '待定'
}

function priceBasisLabel(m: PhoneModel): string {
  if (m.official_snapshot_price_cny) return '官网快照价'
  if (m.variants.some((v) => v.latest_verified_price_cny)) return '后续官方价'
  return '首发指导价'
}

function networkBadge(m: PhoneModel): string {
  return m.network === '4G' ? '仅 4G' : '5G'
}

function memoryComboText(m: PhoneModel): string {
  const labels = Array.from(new Set(
    m.variants
      .map((v) => v.storage_label || `${v.ram_gb}GB+${v.storage_gb}GB`)
      .filter(Boolean),
  ))
  const ufs = (m.ram_storage_summary.match(/UFS\s*\d+(?:\.\d+)?/i) || [''])[0]
  if (labels.length) return labels.join(' / ') + (ufs ? `（${ufs.toUpperCase()}）` : '')
  return m.ram_storage_summary
}

function storageShort(m: PhoneModel): string {
  const combos = Array.from(new Set(m.variants.map((v) => v.storage_label).filter(Boolean)))
  if (combos.length) return `${combos.slice(0, 4).join(' / ')}${combos.length > 4 ? ` 等${combos.length}档` : ''}`
  return m.ram_storage_summary.slice(0, 28)
}

const compareRows = computed(() => {
  const list = store.compareItems
  const val = (fn: (m: PhoneModel) => string) => list.map(fn)
  return [
    { label: '发布时间口径', cells: val((m) => m.release_date_text) },
    { label: '渠道属性', cells: val((m) => m.channel_type) },
    { label: '处理器 SoC', cells: val((m) => m.soc) },
    { label: '屏幕规格', cells: val((m) => m.display_summary) },
    { label: '电池容量', cells: val((m) => `${m.battery_mah ?? '—'} mAh`) },
    { label: '有线快充', cells: val((m) => (m.wired_charge_w ? `最高 ${m.wired_charge_w}W` : '官方未标明')) },
    { label: '无线充电', cells: val((m) => (m.wireless_charge_w ? `${m.wireless_charge_w}W` : '未列入无线充电配置')) },
    { label: '内存与存储', cells: val(memoryComboText) },
    { label: '影像摘要', cells: val((m) => m.camera_summary) },
    { label: '防护等级', cells: val((m) => m.protection_rating || '以官方页为准') },
    { label: '机身重量', cells: val((m) => (m.weight_g ? `${m.weight_g} g` : '以官方页为准')) },
    { label: '参考价格与口径', cells: val((m) => `¥${priceOf(m)}（${priceBasisLabel(m)}）：${m.price_snapshot_note}`) },
  ]
})

function askSingle(m: PhoneModel) {
  emit('ask', `请介绍一下 ${m.model_name} 的核心配置、价格口径和适合人群，引用来源时区分官方参数页与第三方报道。`)
}

function askComparison() {
  const names = store.compareItems.map((m) => m.model_name).join('、')
  if (!names) return
  compareOpen.value = false
  emit('ask', `请对比这几款机型：${names}。从处理器、屏幕、电池与充电、拍照、重量和预算角度给出明确选购建议；注意区分首发价、首销优惠价和官网当前快照价。`)
}
</script>

<template>
  <section class="catalog-view">
    <header class="catalog-hero">
      <div>
        <div class="page-eyebrow">结构化知识底座 · 官方参数交叉核验</div>
        <h1>近一年小米 / 红米机型库</h1>
        <p class="hero-sub">
          收录窗口 {{ store.windowStart || '2025-12-25' }} 至 {{ store.windowEnd || '2026-12-25' }}（中国大陆正式公开机型）· 数据核对日 {{ store.capturedAt || '2026-12-25' }}
        </p>
      </div>
      <div class="source-chip-row">
        <span class="db-source-badge" :class="store.source === 'postgres' ? 'pg' : 'snap'">
          <span class="dot"></span>
          {{ store.source === 'postgres' ? 'PostgreSQL 数据库' : store.source === 'snapshot' ? '本地审核快照' : '连接中…' }}
        </span>
      </div>
    </header>

    <div v-if="store.summary" class="kpi-strip">
      <div class="kpi-card">
        <span>基础机型</span>
        <strong>{{ store.summary.base_count ?? 0 }}<small> 款</small></strong>
        <em>小米 {{ store.summary.xiaomi_base_count ?? 0 }} · REDMI {{ store.summary.redmi_base_count ?? 0 }}</em>
      </div>
      <div class="kpi-card">
        <span>特别版 / 焕新版</span>
        <strong>{{ store.summary.special_edition_count ?? 0 }}<small> 个</small></strong>
        <em>独立卡片收录，并关联基础机型</em>
      </div>
      <div class="kpi-card">
        <span>官网参数页直采</span>
        <strong>{{ store.summary.official_specs_backed_count ?? 0 }}<small> / {{ store.summary.entry_count ?? 0 }}</small></strong>
        <em>其余为渠道上架多方交叉核验</em>
      </div>
      <div class="kpi-card accent-kpi">
        <span>当前筛选结果</span>
        <strong>{{ store.total }}<small> 条</small></strong>
        <em>已加入对比 {{ store.compareIds.length }} / 3</em>
      </div>
    </div>

    <details v-if="store.meta?.coverage_notes?.length" class="scope-box">
      <summary>收录口径与避坑说明（为什么没混入某些“新机型”？）<AppIcon name="chevron" :size="14" /></summary>
      <ul>
        <li v-for="(note, idx) in store.meta.coverage_notes" :key="idx">{{ note }}</li>
      </ul>
    </details>

    <div class="filter-bar">
      <div class="filter-row main-filters">
        <label class="catalog-search">
          <AppIcon name="search" :size="16" />
          <input v-model="queryInput" type="search" placeholder="搜索型号、别名、处理器或场景，如 K100、天玑、长续航…" />
        </label>

        <div class="segmented" role="group" aria-label="品牌筛选">
          <button type="button" :class="{ active: store.filters.brand === 'all' }" @click="store.filters.brand = 'all'; applyFilters()">全部</button>
          <button type="button" :class="{ active: store.filters.brand === 'Xiaomi' }" @click="store.filters.brand = 'Xiaomi'; applyFilters()">Xiaomi 小米</button>
          <button type="button" :class="{ active: store.filters.brand === 'REDMI' }" @click="store.filters.brand = 'REDMI'; applyFilters()">REDMI 红米</button>
        </div>

        <div class="segmented" role="group" aria-label="条目类型">
          <button type="button" :class="{ active: store.filters.catalog_kind === 'all' }" @click="store.filters.catalog_kind = 'all'; applyFilters()">全部条目</button>
          <button type="button" :class="{ active: store.filters.catalog_kind === 'base' }" @click="store.filters.catalog_kind = 'base'; applyFilters()">基础机型</button>
          <button type="button" :class="{ active: store.filters.catalog_kind === 'special_edition' }" @click="store.filters.catalog_kind = 'special_edition'; applyFilters()">特别版</button>
        </div>
      </div>

      <div class="filter-row secondary-filters">
        <label class="select-wrap">
          <span>系列</span>
          <select v-model="store.filters.series" @change="applyFilters">
            <option value="all">全部系列</option>
            <option v-for="[name, count] in (store.meta?.series || [])" :key="name" :value="name">{{ name }}（{{ count }}）</option>
          </select>
        </label>

        <label class="select-wrap">
          <span>网络</span>
          <select v-model="store.filters.network" @change="applyFilters">
            <option value="all">不限网络</option>
            <option value="5G">5G</option>
            <option value="4G">4G</option>
          </select>
        </label>

        <label class="select-wrap">
          <span>预算上限</span>
          <select v-model="store.filters.max_price" @change="applyFilters">
            <option :value="null">不限价格</option>
            <option :value="1500">1500 元以内</option>
            <option :value="2000">2000 元以内</option>
            <option :value="3000">3000 元以内</option>
            <option :value="4500">4500 元以内</option>
            <option :value="7000">7000 元以内</option>
          </select>
        </label>

        <label class="select-wrap">
          <span>电池下限</span>
          <select v-model="store.filters.min_battery" @change="applyFilters">
            <option :value="null">不限电池</option>
            <option :value="7000">7000mAh 起</option>
            <option :value="8000">8000mAh 起</option>
            <option :value="9000">9000mAh 起</option>
          </select>
        </label>

        <label class="check-pill" :class="{ active: store.filters.wireless_only }">
          <input v-model="store.filters.wireless_only" type="checkbox" @change="applyFilters" />
          支持无线充电
        </label>

        <label class="select-wrap sort-select">
          <span>排序</span>
          <select v-model="store.filters.sort" @change="applyFilters">
            <option value="newest">最近发布/上架</option>
            <option value="price_asc">参考价格从低到高</option>
            <option value="price_desc">参考价格从高到低</option>
            <option value="battery_desc">电池容量从大到小</option>
          </select>
        </label>

        <button type="button" class="btn-ghost sm reset-btn" @click="resetAll">重置</button>
      </div>
    </div>

    <p class="price-notice">
      <AppIcon name="info" :size="14" />
      <span>{{ store.meta?.price_notice || '价格含首发指导价、首销优惠价与后续官方调价等多种口径，卡片已逐项标注。' }}</span>
    </p>

    <div v-if="store.error" class="state-panel error-state" role="alert">
      <strong>机型数据加载失败</strong>
      <p>{{ store.error }}</p>
      <button type="button" class="btn-primary sm" @click="applyFilters">重新加载</button>
    </div>

    <div v-else-if="store.loading && !store.items.length" class="state-panel">
      <div class="spinner-ring"></div>
      <p>正在读取机型参数与 SKU 价格…</p>
    </div>

    <div v-else-if="!store.items.length" class="state-panel">
      <strong>没有符合当前筛选条件的机型</strong>
      <p>试试放宽预算上限、电池下限或清空搜索关键词。</p>
      <button type="button" class="btn-ghost sm" @click="resetAll">清空筛选条件</button>
    </div>

    <div v-else class="device-grid" :class="{ refreshing: store.loading }">
      <article v-for="m in store.items" :key="m.model_id" class="device-card">
        <div class="dc-badges">
          <span class="brand-pill" :class="m.brand === 'Xiaomi' ? 'xiaomi' : 'redmi'">{{ m.brand }}</span>
          <span v-if="m.catalog_kind === 'special_edition'" class="kind-pill special">特别/焕新版</span>
          <span v-if="m.channel_type !== '公开零售'" class="kind-pill channel">{{ m.channel_type }}</span>
          <span class="net-pill" :class="{ warn: m.network === '4G' }">{{ networkBadge(m) }}</span>
        </div>

        <h3 class="dc-title">{{ m.model_name }}</h3>
        <p class="dc-meta-line">
          <span>{{ m.release_date_text }}</span>
          <span v-if="m.date_precision === 'month'" class="precision-tag" title="未核实到官方精确发布日，仅精确到月份">月份口径</span>
          <span class="sep">·</span>
          <span>{{ m.series_position }}</span>
        </p>

        <div class="dc-price-row">
          <div>
            <div class="dc-price"><small>¥</small>{{ priceOf(m) }}<em>起</em></div>
            <span class="price-basis-tag">{{ priceBasisLabel(m) }}</span>
          </div>
          <div class="dc-scenarios">
            <span v-for="tag in m.target_scenarios.slice(0, 2)" :key="tag">{{ tag }}</span>
          </div>
        </div>

        <dl class="dc-specs">
          <div class="spec-wide">
            <dt>处理器</dt>
            <dd>{{ m.soc }}</dd>
          </div>
          <div>
            <dt>电池</dt>
            <dd>{{ m.battery_mah ?? '—' }} mAh</dd>
          </div>
          <div>
            <dt>快充</dt>
            <dd>{{ m.wired_charge_w ? `${m.wired_charge_w}W` : '—' }} 有线<small v-if="m.wireless_charge_w"> + {{ m.wireless_charge_w }}W 无线</small><small v-else> · 未列无线充</small></dd>
          </div>
          <div class="spec-wide">
            <dt>屏幕</dt>
            <dd>{{ m.display_summary }}</dd>
          </div>
          <div class="spec-wide">
            <dt>存储</dt>
            <dd>{{ storageShort(m) }}</dd>
          </div>
        </dl>

        <details class="sku-details">
          <summary>容量与价格分档（{{ m.variants.length }}）及来源说明<AppIcon name="chevron" :size="13" /></summary>
          <div class="sku-table-wrap">
            <table v-if="m.variants.length" class="sku-table">
              <thead>
                <tr><th>版本</th><th>首发指导价</th><th>首销优惠</th><th>后续核实价</th></tr>
              </thead>
              <tbody>
                <tr v-for="v in m.variants" :key="v.variant_id">
                  <td>{{ v.storage_label }}<small v-if="v.edition_name !== '标准版'">（{{ v.edition_name }}）</small></td>
                  <td>{{ v.msrp_price_cny ? `¥${v.msrp_price_cny}` : '—' }}</td>
                  <td>{{ v.launch_deal_price_cny ? `¥${v.launch_deal_price_cny}` : '—' }}</td>
                  <td>{{ v.latest_verified_price_cny ? `¥${v.latest_verified_price_cny}` : '—' }}</td>
                </tr>
              </tbody>
            </table>
            <p v-else class="muted-note">各容量分档官方价未完整核实，宁可留空也不编造；仅保留上方有来源的参考价。</p>
          </div>
          <p class="dc-note">{{ m.notes }}</p>
          <p class="dc-note price-note-text">{{ m.price_snapshot_note }}</p>
        </details>

        <div class="dc-actions">
          <button
            type="button"
            class="btn-ghost sm compare-toggle"
            :class="{ selected: store.compareIds.includes(m.model_id) }"
            @click="store.toggleCompare(m.model_id)"
          >
            <AppIcon :name="store.compareIds.includes(m.model_id) ? 'check' : 'compare'" :size="14" />
            {{ store.compareIds.includes(m.model_id) ? '已选对比' : '加入对比' }}
          </button>
          <button type="button" class="btn-primary sm ask-btn" @click="askSingle(m)">
            问客服这款
            <AppIcon name="send" :size="13" />
          </button>
          <a
            v-if="m.official_spec_url || m.price_source_url"
            class="icon-link"
            :href="m.official_spec_url || m.price_source_url"
            target="_blank"
            rel="noopener noreferrer"
            title="打开外部核验来源"
          >
            <AppIcon name="external" :size="15" />
          </a>
        </div>
      </article>
    </div>

    <Transition name="slide-up">
      <div v-if="store.compareIds.length" class="compare-tray">
        <div class="tray-left">
          <strong>机型对比</strong>
          <div class="tray-chips">
            <span v-for="item in store.compareItems" :key="item.model_id" class="tray-chip">
              {{ item.model_name }}
              <button type="button" :aria-label="`移除 ${item.model_name}`" @click="store.toggleCompare(item.model_id)">
                <AppIcon name="close" :size="12" />
              </button>
            </span>
            <span v-if="store.compareIds.length < 2" class="tray-hint">再选至少 1 款即可生成对比表</span>
          </div>
        </div>
        <div class="tray-actions">
          <button type="button" class="btn-ghost sm" :disabled="!store.compareIds.length" @click="store.compareIds = []">清空</button>
          <button type="button" class="btn-primary sm" :disabled="store.compareItems.length < 2" @click="compareOpen = true">
            查看对比表 ({{ store.compareItems.length }})
          </button>
        </div>
      </div>
    </Transition>

    <div v-if="compareOpen" class="modal-backdrop" @click.self="compareOpen = false">
      <div class="compare-modal" role="dialog" aria-modal="true" aria-label="机型参数对比">
        <header class="compare-modal-head">
          <div>
            <h2>参数并排对比</h2>
            <p>所有参数来自结构化机型库；分档价格详见各卡片内表格。</p>
          </div>
          <button type="button" class="icon-btn" aria-label="关闭对比表" @click="compareOpen = false"><AppIcon name="close" :size="18" /></button>
        </header>
        <div class="compare-table-scroll">
          <table class="compare-table">
            <thead>
              <tr>
                <th>对比维度</th>
                <th v-for="m in store.compareItems" :key="m.model_id">
                  {{ m.model_name }}
                  <small>{{ m.brand }} · {{ m.series_position }}</small>
                </th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="row in compareRows" :key="row.label">
                <th>{{ row.label }}</th>
                <td v-for="(cell, idx) in row.cells" :key="idx">{{ cell }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <footer class="compare-modal-foot">
          <button type="button" class="btn-ghost" @click="compareOpen = false">返回继续挑选</button>
          <button type="button" class="btn-primary" @click="askComparison">让客服基于参数帮我选</button>
        </footer>
      </div>
    </div>
  </section>
</template>
