<script setup>
import { computed, ref } from 'vue'

const props = defineProps({
  slotIndex: { type: Number, required: true },
  keyLabel: { type: String, required: true },
  rx: { type: Number, required: true },
  ry: { type: Number, required: true },
  interactive: { type: Boolean, default: false },
  hasAdvice: { type: Boolean, default: false },
  skillName: { type: String, default: '' },
  /** 该技能槽位对应的推荐条目数组（单效果技能 1 条，二选一技能最多 2 条） */
  actions: { type: Array, default: () => [] },
  /** 该槽位是否包含全局 Top-1 推荐 */
  isTop1: { type: Boolean, default: false },
})

const emit = defineEmits(['move'])

const dragging = ref(false)
let dragStartX = 0
let dragStartY = 0
let originRx = 0
let originRy = 0

const primaryAction = computed(() => props.actions[0] ?? null)

const totalProb = computed(() =>
  props.actions.reduce((sum, item) => sum + Number(item.prob || 0), 0),
)

const barWidthPct = computed(() =>
  props.hasAdvice || primaryAction.value ? Math.min(100, Math.max(0, totalProb.value * 100)) : 0,
)

const probPercent = computed(() => {
  if (!props.hasAdvice && !primaryAction.value) return '--%'
  if (totalProb.value > 0 && totalProb.value < 0.005) return '<1%'
  return `${Math.round(totalProb.value * 100)}%`
})

const displaySkillName = computed(() => primaryAction.value?.skill_name || props.skillName || '')

const shouldRender = computed(() => props.interactive || props.hasAdvice || totalProb.value >= 0.01)

const surfaceClass = computed(() => {
  if (props.isTop1) return 'ov-top1-card text-[#f8dfa3]'
  if (totalProb.value >= 0.2) return 'ov-strong-card text-[#7ee8be]'
  if (totalProb.value < 0.01 && !props.interactive) return 'ov-muted-card text-[#8f899f] opacity-72'
  return 'ov-glass text-[#e6e0d4]'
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
  emit('move', { slotIndex: props.slotIndex, rx: nextRx, ry: nextRy })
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
      class="relative min-w-[82px] overflow-hidden rounded-xl px-2.5 pt-1.5 pb-2 transition-all duration-200"
      :class="[surfaceClass, interactive ? 'ov-calibrate-ring' : '']"
    >
      <!-- Top-1 鎏金角标指示点 -->
      <span
        v-if="isTop1"
        class="pointer-events-none absolute top-1 right-1 h-1.5 w-1.5 rounded-full bg-[#f8dfa3] shadow-[0_0_8px_#f8dfa3]"
      />

      <div class="flex items-center justify-between gap-2">
        <span
          class="ov-keycap ov-font-mono inline-flex h-[18px] w-[18px] shrink-0 items-center justify-center rounded-[5px] text-[10px] font-bold"
          :class="isTop1 ? 'text-[#f8dfa3] border-[#e6be74]/60' : 'text-[#f6f1e7]/90'"
        >
          {{ keyLabel }}
        </span>
        <span class="ov-font-mono text-[15px] leading-none font-extrabold tracking-tight">
          {{ probPercent }}
        </span>
      </div>

      <div
        v-if="displaySkillName"
        class="mt-1 max-w-[108px] truncate text-[10.5px] leading-tight font-medium tracking-wide"
        :class="isTop1 ? 'text-[#fdf6e6]' : 'text-[#d9d3c9]/90'"
      >
        {{ displaySkillName }}
      </div>

      <!-- 二选一分支概率细分 -->
      <div
        v-if="actions.some((a) => a.branch_name)"
        class="mt-1.5 flex flex-col gap-0.5 border-t border-white/10 pt-1"
      >
        <div
          v-for="act in actions"
          :key="`${act.action_index}-${act.branch ?? 0}`"
          class="flex items-center justify-between gap-2 rounded bg-white/[0.07] px-1.5 py-0.5 text-[10px]"
        >
          <span class="truncate text-[#9ee0ff]">{{ act.branch_name || '默认' }}</span>
          <span class="ov-font-mono font-semibold text-[#f6f1e7]">
            {{ Math.round((act.prob || 0) * 100) }}%
          </span>
        </div>
      </div>

      <div v-if="interactive" class="ov-font-mono mt-1.5 text-center text-[9px] text-[#67d4ff]/90">
        {{ rx.toFixed(1) }}%, {{ ry.toFixed(1) }}%
      </div>

      <!-- 底部概率进度条：一眼扫读权重 -->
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
