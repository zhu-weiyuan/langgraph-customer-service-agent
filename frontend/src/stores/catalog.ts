import { defineStore } from 'pinia'
import {
  fetchPhoneCatalog,
  fetchPhoneCatalogMeta,
  type CatalogMeta,
  type PhoneCatalogQuery,
  type PhoneModel,
} from '../api/client'
import { useUiStore } from './ui'

export interface CatalogFilters {
  q: string
  brand: 'all' | 'Xiaomi' | 'REDMI'
  catalog_kind: 'all' | 'base' | 'special_edition'
  series: string
  network: 'all' | '5G' | '4G'
  max_price: number | null
  min_battery: number | null
  wireless_only: boolean
  sort: string
}

const DEFAULT_FILTERS: CatalogFilters = {
  q: '',
  brand: 'all',
  catalog_kind: 'all',
  series: 'all',
  network: 'all',
  max_price: null,
  min_battery: null,
  wireless_only: false,
  sort: 'newest',
}

export const useCatalogStore = defineStore('catalog', {
  state: () => ({
    items: [] as PhoneModel[],
    meta: null as CatalogMeta | null,
    total: 0,
    summary: null as Record<string, number> | null,
    source: '',
    windowStart: '',
    windowEnd: '',
    capturedAt: '',
    loading: false,
    error: '',
    filters: { ...DEFAULT_FILTERS } as CatalogFilters,
    compareIds: [] as string[],
  }),
  getters: {
    compareItems(state): PhoneModel[] {
      return state.compareIds
        .map((id) => state.items.find((m) => m.model_id === id))
        .filter((m): m is PhoneModel => Boolean(m))
    },
  },
  actions: {
    async ensureMeta() {
      if (this.meta) return
      try {
        this.meta = await fetchPhoneCatalogMeta()
      } catch {
        // Meta is supplementary; model cards can still load independently.
      }
    },
    async loadModels() {
      this.loading = true
      this.error = ''
      try {
        const query: PhoneCatalogQuery = { limit: 60, sort: this.filters.sort }
        const f = this.filters
        if (f.q.trim()) query.q = f.q.trim()
        if (f.brand !== 'all') query.brand = f.brand
        if (f.catalog_kind !== 'all') query.catalog_kind = f.catalog_kind
        if (f.series !== 'all') query.series = f.series
        if (f.network !== 'all') query.network = f.network
        if (f.max_price !== null) query.max_price = f.max_price
        if (f.min_battery !== null) query.min_battery = f.min_battery
        if (f.wireless_only) query.wireless_only = true
        const res = await fetchPhoneCatalog(query)
        this.items = res.items
        this.total = res.total
        this.summary = res.summary
        this.source = res.source
        this.windowStart = res.window.start
        this.windowEnd = res.window.end
        this.capturedAt = res.captured_at
        // Prune selections that are filtered out or no longer present.
        const ids = new Set(res.items.map((m) => m.model_id))
        this.compareIds = this.compareIds.filter((id) => ids.has(id))
      } catch (err) {
        this.error = err instanceof Error ? err.message : '机型资料加载失败'
      } finally {
        this.loading = false
      }
    },
    resetFilters() {
      this.filters = { ...DEFAULT_FILTERS }
      void this.loadModels()
    },
    toggleCompare(modelId: string) {
      const idx = this.compareIds.indexOf(modelId)
      if (idx >= 0) {
        this.compareIds.splice(idx, 1)
        return
      }
      if (this.compareIds.length >= 3) {
        useUiStore().toast('info', '最多同时对比 3 款机型，先移除一款再继续添加')
        return
      }
      this.compareIds.push(modelId)
    },
  },
})
