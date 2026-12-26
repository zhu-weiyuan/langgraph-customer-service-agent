<script setup lang="ts">
withDefaults(defineProps<{ name: string; size?: number; strokeWidth?: number }>(), {
  size: 18,
  strokeWidth: 1.8,
})

const PATHS: Record<string, string> = {
  chat: 'M21 11.5a8.5 8.5 0 0 1-12.4 7.5L3 21l1.8-5.2A8.5 8.5 0 1 1 21 11.5Z',
  phone: 'M8 2h8a2 2 0 0 1 2 2v16a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2Zm2 16h4',
  chart: 'M4 20V10m6 10V4m6 16v-7m4 7H2',
  plus: 'M12 5v14M5 12h14',
  search: 'M11 19a8 8 0 1 0 0-16 8 8 0 0 0 0 16Zm10 2-4.35-4.35',
  sun: 'M12 17a5 5 0 1 0 0-10 5 5 0 0 0 0 10Zm0-15v2m0 16v2M4.9 4.9l1.4 1.4m11.4 11.4 1.4 1.4M2 12h2m16 0h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4',
  moon: 'M21 12.8A9 9 0 1 1 11.2 3 7 7 0 0 0 21 12.8Z',
  panel: 'M3 4h18v16H3zM9 4v16',
  send: 'M22 2 11 13M22 2l-7 20-4-9-9-4 20-7Z',
  stop: 'M7 7h10v10H7z',
  refresh: 'M21 12a9 9 0 1 1-2.64-6.36M21 3v6h-6',
  close: 'M18 6 6 18M6 6l12 12',
  check: 'm20 6-11 11-5-5',
  info: 'M12 22a10 10 0 1 0 0-20 10 10 0 0 0 0 20Zm0-6v-4m0-4h.01',
  alert: 'M10.3 3.9 1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0ZM12 9v4m0 4h.01',
  menu: 'M4 6h16M4 12h16M4 18h16',
  logout: 'M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4m7 14 5-5-5-5m5 5H9',
  compare: 'M8 3v18M16 3v18M3 8h5m8 0h5M3 16h5m8 0h5',
  external: 'M14 3h7v7m0-7L10 14M21 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h6',
  chevron: 'm6 9 6 6 6-6',
  zap: 'M13 2 3 14h9l-1 8 10-12h-9l1-8Z',
  shield: 'M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10Z',
  wifi: 'M5 12.5a11 11 0 0 1 14 0M8.5 16a5.5 5.5 0 0 1 7 0M12 20h.01',
  truck: 'M1 4h14v12H1zM15 9h4l4 4v3h-8V9Zm-11 11a2 2 0 1 0 0-4 2 2 0 0 0 0 4Zm15 0a2 2 0 1 0 0-4 2 2 0 0 0 0 4Z',
  brain: 'M9 4a3 3 0 0 0-3 3 3 3 0 0 0-2 5 3 3 0 0 0 2 5 3 3 0 0 0 5 2V5a2 2 0 0 0-2-1Zm6 0a3 3 0 0 1 3 3 3 3 0 0 1 2 5 3 3 0 0 1-2 5 3 3 0 0 1-5 2',
  spark: 'M12 3v4m0 10v4m9-9h-4M7 12H3m15.4-6.4-2.8 2.8M8.4 15.6l-2.8 2.8m12.8 0-2.8-2.8M8.4 8.4 5.6 5.6',
  up: 'M12 19V5m-7 7 7-7 7 7',
  thumbUp: 'M7 10v12H3V10h4Zm0 12h9.5a2 2 0 0 0 2-1.7l1.2-7a2 2 0 0 0-2-2.3H14V5a3 3 0 0 0-3-3l-4 8',
  thumbDown: 'M17 14V2h4v12h-4Zm0-12H7.5a2 2 0 0 0-2 1.7l-1.2 7a2 2 0 0 0 2 2.3H10v6a3 3 0 0 0 3 3l4-8',
}
</script>

<template>
  <svg
    :width="size"
    :height="size"
    viewBox="0 0 24 24"
    fill="none"
    stroke="currentColor"
    :stroke-width="strokeWidth"
    stroke-linecap="round"
    stroke-linejoin="round"
    aria-hidden="true"
  >
    <path :d="PATHS[name] || PATHS.info" />
  </svg>
</template>
