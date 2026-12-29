<script setup>
import { computed, ref } from 'vue'

const props = defineProps({
  actionKey: { type: String, required: true },
  label: { type: String, required: true },
  rx: { type: Number, required: true },
  ry: { type: Number, required: true },
  interactive: { type: Boolean, default: false },
  hasAdvice: { type: Boolean, default: false },
  /** 该类别对应的所有合法推荐条目（已按概率降序排列） */
  actions: { type: Array, default: () => [] },
  /** 该类别是否包含全局 Top-1 推荐 */
  isTop1: { type: Boolean, default: false },
  /** 道具角标专用：点完道具后的同回合下一步推荐提示 */
  followUpHint: { type: String, default: '' },
})

const emit = defineEmits(['move'])

const dragging = ref(false)
let dragStartX = 0
let dragStartY = 0
let originRx = 0
let originRy = 0

const totalProb = computed(() =>
  props.actions.reduce((sum, item) => sum + Number(item.prob || 0), 0),
)

const barWidthPct = computed(() =>
  props.hasAdvice ? Math.min(100, Math.max(0, totalProb.value * 100)) : 0,
)

const probText = computed(() => {
  if (!props.hasAdvice) return '--%'
  const pct = totalProb.value * 100
  if (pct > 0 && pct < 0.5) return '<1%'
  return `${Math.round(pct)}%`
})

const shouldRender = computed(() => props.interactive || props.hasAdvice)

const detailItems = computed(() => {
  if (!props.actions.length) return []
  if (props.actionKey === 'switch') {
    return props.actions.slice(0, 2).map((a) => ({
      key: `${a.action_index}`,
      name: a.switch_name || String(a.label || '').replace(/^换宠\s*→\s*/, ''),
      prob: Number(a.prob || 0),
    }))
  }
  if (props.actionKey === 'gather') {
    const hasBranches = props.actions.length > 1 || props.actions.some((a) => a.branch_name)
    if (!hasBranches) return []
    return props.actions.slice(0, 2).map((a) => ({
      key: `${a.action_index}-${a.branch ?? 0}`,
      name: a.branch_name || a.label || '聚能',
      prob: Number(a.prob || 0),
    }))
  }
  if (props.actionKey === 'item') {
    return props.actions.slice(0, 2).map((a) => ({
      key: `${a.action_index}`,
      name: String(a.label || '道具').replace(/^道具[:：]?\s*/, ''),
      prob: Number(a.prob || 0),
    }))
  }
  return []
})

const surfaceClass = computed(() => {
  if (props.isTop1) return 'ov-top1-card text-[#f8dfa3]'
  if (totalProb.value >= 0.2) return 'ov-strong-card text-[#7ee8be]'
  if (totalProb.value >= 0.05) return 'ov-glass text-[#a8e2ff]'
  return 'ov-muted-card text-[#9d97ac]'
})

const barColorClass = computed(() => {
  if (props.isTop1) return 'bg-gradient-to-r from-[#d4a046] to-[#f8dfa3]'
  if (totalProb.value >= 0.2) return 'bg-gradient-to-r from-[#2ba87c] to-[#5ad8a6]'
  return 'bg-gradient-to-r from-[#67d4ff]/60 to-[#9be3ff]/80'
})

function onPointerDown(e) {
  if (!props.interactive) return
  e.preventDefault()
  e.stopPropagation()
  dragging.value = true
  dragStartX = e.clientX
  dragStartY = e.clientY
  originRx = props.rx
  originRy = props.ry
  e.currentTarget.setPointerCapture(e.pointerId)
}

function onPointerMove(e) {
  if (!dragging.value) return
  const vw = window.innerWidth || 1
  const vh = window.innerHeight || 1
  const nextRx = originRx + ((e.clientX - dragStartX) / vw) * 100
  const nextRy = originRy + ((e.clientY - dragStartY) / vh) * 100
  emit('move', { actionKey: props.actionKey, rx: nextRx, ry: nextRy })
}

function onPointerUp(e) {
  if (!dragging.value) return
  dragging.value = false
  if (e.currentTarget.hasPointerCapture(e.pointerId)) {
    e.currentTarget.releasePointerCapture(e.pointerId)
  }
}
</script>

<template>
  <div
    v-if="shouldRender"
    class="fixed -translate-x-1/2 -translate-y-1/2 transition-transform duration-150"
    :class="[
      interactive ? 'cursor-grab active:cursor-grabbing pointer-events-auto' : 'pointer-events-none',
      dragging ? 'z-50 scale-105' : 'z-20',
    ]"
    :style="{ left: `${rx}%`, top: `${ry}%` }"
    @pointerdown="onPointerDown"
    @pointermove="onPointerMove"
    @pointerup="onPointerUp"
    @pointercancel="onPointerUp"
  >
    <div
      class="relative min-w-[88px] overflow-hidden rounded-xl px-2.5 pt-1.5 pb-2 transition-all duration-200"
      :class="[surfaceClass, interactive ? 'ov-calibrate-ring' : '']"
    >
      <div class="flex items-center justify-between gap-2">
        <span class="inline-flex items-center gap-1 rounded-md bg-white/[0.09] px-1.5 py-0.5 text-[10px] font-semibold text-[#f6f1e7]">
          <!-- 聚能图标 -->
          <svg
            v-if="actionKey === 'gather'"
            class="h-3 w-3 shrink-0 text-[#f8dfa3]"
            viewBox="0 0 24 24"
            fill="none"
            stroke="currentColor"
            stroke-width="2.2"
            stroke-linecap="round"
            stroke-linejoin="round"
          >
            <polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2" />
          </svg>
          <!-- 道具图标 -->
          <svg
            v-else-if="actionKey === 'item'"
            class="h-3 w-3 shrink-0 text-[#67d4ff]"
            viewBox="0 0 24 24"
            fill="none"
            stroke="currentColor"
            stroke-width="2.2"
            stroke-linecap="round"
            stroke-linejoin="round"
          >
            <path d="M12 2L4 9l8 13 8-13-8-7z" />
            <path d="M4 9h16" />
          </svg>
          <!-- 换宠图标 -->
          <svg
            v-else
            class="h-3 w-3 shrink-0 text-[#5ad8a6]"
            viewBox="0 0 24 24"
            fill="none"
            stroke="currentColor"
            stroke-width="2.2"
            stroke-linecap="round"
            stroke-linejoin="round"
          >
            <path d="M16 3l4 4-4 4" />
            <path d="M20 7H4" />
            <path d="M8 21l-4-4 4-4" />
            <path d="M4 17h16" />
          </svg>
          <span>{{ label }}</span>
        </span>
        <span class="ov-font-mono text-[15px] leading-none font-extrabold tracking-tight">
          {{ probText }}
        </span>
      </div>

      <!-- 细项（换宠目标 / 道具名 / 聚能分支） -->
      <div
        v-if="detailItems.length > 0"
        class="mt-1.5 flex flex-col gap-0.5 border-t border-white/10 pt-1"
      >
        <div
          v-for="item in detailItems"
          :key="item.key"
          class="flex items-center justify-between gap-2 rounded bg-white/[0.07] px-1.5 py-0.5 text-[10px]"
        >
          <span class="max-w-[78px] truncate text-[#f6f1e7]/90">{{ item.name }}</span>
          <span class="ov-font-mono font-semibold text-[#f6f1e7]">
            {{ item.prob > 0 && item.prob < 0.005 ? '<1%' : `${Math.round(item.prob * 100)}%` }}
          </span>
        </div>
      </div>

      <div
        v-if="followUpHint"
        class="mt-1.5 max-w-[144px] truncate rounded-md border border-[#67d4ff]/35 bg-[#67d4ff]/15 px-1.5 py-0.5 text-[10px] font-semibold text-[#a8e5ff]"
      >
        {{ followUpHint }}
      </div>

      <div v-if="interactive" class="ov-font-mono mt-1.5 text-center text-[9px] text-[#67d4ff]/90">
        {{ rx.toFixed(1) }}%, {{ ry.toFixed(1) }}%
      </div>

      <!-- 底部概率进度条 -->
      <div class="absolute inset-x-0 bottom-0 h-[2.5px] bg-white/[0.07]">
        <div
          class="h-full transition-all duration-300 ease-out"
          :class="barColorClass"
          :style="{ width: `${barWidthPct}%` }"
        />
      </div>
    </div>
  </div>
</template>
