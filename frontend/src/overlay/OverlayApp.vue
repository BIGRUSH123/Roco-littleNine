<script setup>
import { computed, onMounted, onUnmounted, ref } from 'vue'
import ActionBadge from './ActionBadge.vue'
import AdvisorDrawer from './AdvisorDrawer.vue'
import SkillBadge from './SkillBadge.vue'
import { useOverlayConfig } from './useOverlayConfig'

const {
  config,
  aspectKey,
  configPath,
  isTauri,
  ready: configReady,
  updateSlotPosition,
  updateExtraSlotPosition,
  updateHudPosition,
  resetPositions,
} = useOverlayConfig()

const interactive = ref(false)
const advice = ref(null)
const sessionState = ref(null)
const leadRecommendation = ref(null)
const statusText = ref('等待对局')
const lastError = ref('')
const usingDemo = ref(false)
const autoTrackRunning = ref(false)
const trackerInfo = ref(null)
const denyEvoBusy = ref(false)
const quickToast = ref('')
const nowMs = ref(Date.now())

let pollTimer = null
let clockTimer = null
let quickToastTimer = null
let pollSeq = 0
let lastStateVer = ''
let isUnmounted = false
let unlistenInteractive = null
let unlistenDenyEvo = null

// HUD 拖拽状态
const draggingHud = ref(false)
let hudStartX = 0
let hudStartY = 0
let hudOriginRx = 0
let hudOriginRy = 0

const DEMO_ADVICE = {
  win_prob: 0.642,
  value: 0.284,
  fog_of_war: true,
  top_actions: [
    {
      action_index: 0,
      kind: 'skill',
      label: '暗影冲击 (暗)',
      prob: 0.56,
      skill_slot: 0,
      skill_name: '暗影冲击',
      branch: 1,
      branch_name: '暗',
    },
    {
      action_index: 2,
      kind: 'skill',
      label: '蓄能守护',
      prob: 0.24,
      skill_slot: 2,
      skill_name: '蓄能守护',
    },
    {
      action_index: 12,
      kind: 'switch',
      label: '换宠 → 迪莫',
      prob: 0.14,
      switch_index: 2,
      switch_name: '迪莫',
    },
    {
      action_index: 1,
      kind: 'skill',
      label: '极速突袭',
      prob: 0.06,
      skill_slot: 1,
      skill_name: '极速突袭',
    },
  ],
  notes: ['示例预览（按 Alt+Q 拖动校准位置）'],
}

const topActions = computed(() => advice.value?.top_actions ?? [])
const bestAction = computed(() => topActions.value[0] ?? null)
const postItemAdvice = computed(() => advice.value?.post_item ?? null)
const postItemActions = computed(() => postItemAdvice.value?.top_actions ?? [])
const postItemBest = computed(() => postItemActions.value[0] ?? null)
const isItemTop1 = computed(() =>
  Boolean(bestAction.value && (bestAction.value.kind === 'item' || bestAction.value.kind === 'item_variant')),
)
// 当模型 Top-1 推荐使用道具时，技能/聚能/换宠角标直接显示“点完道具后的同回合下一步推荐”
const followUpActionsSource = computed(() =>
  isItemTop1.value && postItemActions.value.length > 0 ? postItemActions.value : topActions.value,
)
const followUpBest = computed(() =>
  isItemTop1.value && postItemBest.value ? postItemBest.value : bestAction.value,
)
const itemFollowUpHint = computed(() => {
  const nxt = postItemBest.value
  if (!nxt) return ''
  const shortName = nxt.skill_name || nxt.switch_name || String(nxt.label || '').replace(/^换宠\s*→\s*/, '')
  return `接 ${shortName} ${Math.round((nxt.prob || 0) * 100)}%`
})

const activeOwnSprite = computed(() => {
  const team = sessionState.value?.own_team
  const idx = sessionState.value?.own_active_index
  if (!Array.isArray(team) || !Number.isInteger(idx) || idx < 0 || idx >= team.length) return null
  return team[idx]
})
const activeOwnSkills = computed(() => activeOwnSprite.value?.skills ?? [])
const isForcedSwitch = computed(() => Boolean(activeOwnSprite.value?.is_fainted))
const isActiveOwnLeaderBloodline = computed(() => {
  const sp = activeOwnSprite.value
  if (!sp || sp.is_fainted) return false
  if (sp.can_leader_evolve !== undefined) return Boolean(sp.can_leader_evolve)
  return sp.bloodline === '首领'
})

const skillActionsBySlot = computed(() => {
  const map = [[], [], [], []]
  for (const act of followUpActionsSource.value) {
    if (act.kind === 'skill' && Number.isInteger(act.skill_slot) && act.skill_slot >= 0 && act.skill_slot < 4) {
      map[act.skill_slot].push(act)
    }
  }
  for (const list of map) {
    list.sort((a, b) => (b.prob || 0) - (a.prob || 0))
  }
  return map
})

const extraActionsByKey = computed(() => {
  const map = { gather: [], item: [], switch: [] }
  for (const act of topActions.value) {
    if (act.kind === 'item' || act.kind === 'item_variant') {
      map.item.push(act)
    }
  }
  for (const act of followUpActionsSource.value) {
    if (act.kind === 'gather') {
      map.gather.push(act)
    } else if (act.kind === 'switch') {
      map.switch.push(act)
    }
  }
  for (const list of Object.values(map)) {
    list.sort((a, b) => (b.prob || 0) - (a.prob || 0))
  }
  return map
})

function isExtraTop1(actionKey) {
  if (actionKey === 'item') return isItemTop1.value
  const best = followUpBest.value
  if (!best) return false
  if (actionKey === 'gather') return best.kind === 'gather'
  if (actionKey === 'switch') return best.kind === 'switch'
  return false
}

const top1CapsuleText = computed(() => {
  const act = bestAction.value
  if (!act) return ''
  const raw = String(act.label || '').replace(/（[^）]*）/g, '').trim()
  return raw || act.skill_name || act.switch_name || '推荐操作'
})

const winProbPct = computed(() => {
  if (advice.value?.win_prob == null) return null
  return Math.min(100, Math.max(0, Number(advice.value.win_prob) * 100))
})

const winProbText = computed(() => {
  if (winProbPct.value == null) return '--%'
  return `${winProbPct.value.toFixed(1)}%`
})

const winProbColorClass = computed(() => {
  if (winProbPct.value == null) return 'text-[#e6be74]'
  if (winProbPct.value >= 58) return 'text-[#5ad8a6]'
  if (winProbPct.value <= 42) return 'text-[#f06d7a]'
  return 'text-[#f8dfa3]'
})

const winBarColorClass = computed(() => {
  if (winProbPct.value == null) return 'bg-[#e6be74]/40'
  if (winProbPct.value >= 58) return 'bg-gradient-to-r from-[#2ba87c] to-[#5ad8a6]'
  if (winProbPct.value <= 42) return 'bg-gradient-to-r from-[#c94a58] to-[#f06d7a]'
  return 'bg-gradient-to-r from-[#c9953b] to-[#f8dfa3]'
})

const turnLabel = computed(() => {
  const turn = sessionState.value?.turn
  if (turn == null) return ''
  return `第 ${turn} 回合`
})

const activityLabel = computed(() => {
  if (usingDemo.value) return '示例预览'
  if (lastError.value) return statusText.value
  if (autoTrackRunning.value) {
    if (trackerInfo.value?.running && trackerInfo.value?.activity) {
      return trackerInfo.value.activity
    }
    return '追踪运行中...'
  }
  return statusText.value
})

const activityBusy = computed(
  () =>
    !usingDemo.value &&
    !lastError.value &&
    autoTrackRunning.value &&
    Boolean(trackerInfo.value?.running ? trackerInfo.value?.busy : true),
)

const commitAgeSec = computed(() => {
  const ts = Number(trackerInfo.value?.last_commit_at || 0)
  if (!ts || usingDemo.value) return null
  return Math.max(0, (nowMs.value - ts * 1000) / 1000)
})

const commitAgeText = computed(() => {
  const s = commitAgeSec.value
  if (s == null) return ''
  return s < 10 ? `${s.toFixed(1)}s前` : `${Math.round(s)}s前`
})

const commitAgeStale = computed(() => {
  const s = commitAgeSec.value
  return s != null && s >= 15 && activityBusy.value
})

const latencyLabel = computed(() => {
  if (usingDemo.value || !autoTrackRunning.value) return ''
  const ocr = Number(trackerInfo.value?.last_ocr_ms || 0)
  if (ocr <= 0) return ''
  if (ocr >= 1800) return `识别偏慢 ${(ocr / 1000).toFixed(1)}s`
  return `OCR ${ocr}ms`
})

const latencySlow = computed(() => Number(trackerInfo.value?.last_ocr_ms || 0) >= 1800)

function applyTrackerStatus(st) {
  if (!st || typeof st !== 'object') return
  const running = Boolean(st.running)
  autoTrackRunning.value = running
  trackerInfo.value = {
    running,
    phase: st.phase || '',
    activity: st.activity || '',
    busy: Boolean(st.activity_busy ?? st.busy),
    frame_count: Number(st.frame_count || 0),
    last_error: st.last_error || '',
    last_ocr_ms: Number(st.last_ocr_ms || 0),
    last_infer_ms: Number(st.last_infer_ms || 0),
    last_cap_ms: Number(st.last_cap_ms || 0),
    last_scan_mode: st.last_scan_mode || '',
    last_commit_at: Number(st.last_commit_at || 0),
    pending_toasts: Array.isArray(st.pending_toasts) ? st.pending_toasts : [],
    slow_warn: Boolean(st.slow_warn),
  }
  if (running && st.lead_recommendation && !advice.value) {
    leadRecommendation.value = st.lead_recommendation
  }
}

function handleSessionUpdated(data) {
  if (!data) return
  usingDemo.value = false
  if (data.session_id) {
    config.sessionId = data.session_id
  }
  if (data.state) {
    sessionState.value = data.state
  }
  if (data.advice) {
    advice.value = data.advice
  }
  const turn = data?.state?.turn
  statusText.value = turn != null ? `第 ${turn} 回合` : '已更新'
  lastError.value = ''
}

function scheduleNextPoll() {
  if (isUnmounted) return
  if (pollTimer) clearTimeout(pollTimer)
  const delay = Math.max(150, Number(config.pollMs) || 350)
  pollTimer = window.setTimeout(async () => {
    await fetchSessionAdvice()
    scheduleNextPoll()
  }, delay)
}

async function fetchSessionAdvice() {
  if (usingDemo.value || isUnmounted) return
  const seq = ++pollSeq
  const base = config.apiBase.replace(/\/+$/, '')
  const sid = autoTrackRunning.value ? '' : config.sessionId.trim()
  const sinceParam = !sid && lastStateVer ? `?since=${encodeURIComponent(lastStateVer)}` : ''
  const url = sid
    ? `${base}/api/advisor/session/${encodeURIComponent(sid)}`
    : `${base}/api/advisor/latest${sinceParam}`
  try {
    const res = await fetch(url)
    if (seq !== pollSeq || isUnmounted || usingDemo.value) return
    if (!res.ok) {
      lastStateVer = ''
      if (sid && res.status === 404) {
        // 后端重启或上局已自动重置：立刻清空过期 sessionId，下次轮询自动切回 /api/advisor/latest，不再报 404
        config.sessionId = ''
        advice.value = null
        sessionState.value = null
        statusText.value = autoTrackRunning.value ? '追踪待命中' : '等待对局 · Alt+Q'
        lastError.value = ''
      } else {
        lastError.value = `服务响应异常（${res.status}）`
        statusText.value = '连接异常'
      }
      return
    }
    const data = await res.json()
    if (seq !== pollSeq || isUnmounted || usingDemo.value) return
    if (data?.unchanged) {
      lastError.value = ''
      return
    }
    if (typeof data?.state_ver === 'string') {
      lastStateVer = data.state_ver
    }
    if (typeof data?.auto_track_running === 'boolean') {
      autoTrackRunning.value = data.auto_track_running
    }
    if (data?.tracker && typeof data.tracker === 'object') {
      applyTrackerStatus(data.tracker)
    } else if (autoTrackRunning.value) {
      // 兼容旧版 /api/advisor/latest 未返回 tracker 字段时，补查一次实时状态
      try {
        const stRes = await fetch(`${base}/api/advisor/auto-track/status`)
        if (stRes.ok && seq === pollSeq && !isUnmounted && !usingDemo.value) {
          applyTrackerStatus(await stRes.json())
        }
      } catch {
        // ignore
      }
    }
    if (!data?.session_id) {
      // 对局结束或处于战前选首发阶段：同步清空旧对局角标，并展示首发推荐（若有）
      if (config.sessionId) config.sessionId = ''
      advice.value = null
      sessionState.value = null
      leadRecommendation.value = data?.lead_recommendation ?? null
      statusText.value = leadRecommendation.value?.candidates?.length
        ? `首发推荐 · ${leadRecommendation.value.mode === 'open_preview' ? '明牌' : '盲选'}`
        : autoTrackRunning.value
          ? '追踪待命中'
          : '等待对局 · Alt+Q'
      lastError.value = ''
      return
    }
    leadRecommendation.value = null
    if (autoTrackRunning.value) {
      if (config.sessionId !== data.session_id) {
        config.sessionId = data.session_id
      }
    } else if (!sid && data.session_id) {
      config.sessionId = data.session_id
    }
    if (data.state) {
      sessionState.value = data.state
    }
    const history = Array.isArray(data.history) ? data.history : []
    const latest = history.length > 0 ? history[history.length - 1] : null
    if (latest?.advice) {
      advice.value = latest.advice
      statusText.value = `第 ${data.state?.turn ?? latest.turn ?? history.length} 回合`
    } else if (data.advice) {
      advice.value = data.advice
      statusText.value = `第 ${data.state?.turn ?? 0} 回合`
    } else {
      advice.value = null
      statusText.value = data?.awaiting_skills ? '等待读取技能' : '已连接，等待回合'
    }
    lastError.value = ''
  } catch (err) {
    if (seq !== pollSeq || isUnmounted || usingDemo.value) return
    lastStateVer = ''
    lastError.value = '无法连接本地服务，请确认后端已启动'
    statusText.value = '未连接服务'
  }
}

function toggleDemo() {
  if (usingDemo.value) {
    usingDemo.value = false
    advice.value = null
    statusText.value = config.sessionId ? '同步中...' : '等待对局 · Alt+Q'
    fetchSessionAdvice()
  } else {
    usingDemo.value = true
    advice.value = DEMO_ADVICE
    statusText.value = '示例预览'
    lastError.value = ''
  }
}

async function applyTargetTitle() {
  if (!isTauri) return
  try {
    const { invoke } = await import('@tauri-apps/api/core')
    await invoke('set_target_title', { title: config.targetTitle.trim() || '洛克王国' })
  } catch (err) {
    lastError.value = String(err)
  }
}

async function lockAndPassThrough() {
  if (isTauri) {
    try {
      const { invoke } = await import('@tauri-apps/api/core')
      await invoke('set_interactive_mode', { enabled: false })
      return
    } catch {
      // fallback below
    }
  }
  interactive.value = false
}

function onHudPointerDown(e) {
  if (!interactive.value) return
  e.preventDefault()
  draggingHud.value = true
  hudStartX = e.clientX
  hudStartY = e.clientY
  hudOriginRx = config.hudPos.rx
  hudOriginRy = config.hudPos.ry
  e.currentTarget.setPointerCapture(e.pointerId)
}

function onHudPointerMove(e) {
  if (!draggingHud.value) return
  const vw = window.innerWidth || 1
  const vh = window.innerHeight || 1
  updateHudPosition(
    hudOriginRx + ((e.clientX - hudStartX) / vw) * 100,
    hudOriginRy + ((e.clientY - hudStartY) / vh) * 100,
  )
}

function onHudPointerUp(e) {
  if (!draggingHud.value) return
  draggingHud.value = false
  if (e.currentTarget.hasPointerCapture(e.pointerId)) {
    e.currentTarget.releasePointerCapture(e.pointerId)
  }
}

function showQuickToast(msg, durationMs = 2600) {
  quickToast.value = msg
  if (quickToastTimer) clearTimeout(quickToastTimer)
  quickToastTimer = window.setTimeout(() => {
    quickToast.value = ''
  }, durationMs)
}

async function denyCurrentLeaderEvolution(remember = false) {
  if (denyEvoBusy.value || usingDemo.value) return
  const sid = (config.sessionId || '').trim()
  const ownSp = activeOwnSprite.value
  if (!sid || !ownSp || !isActiveOwnLeaderBloodline.value) return
  denyEvoBusy.value = true
  showQuickToast(`已标【${ownSp.name}】非首领，重算中...`, 4000)
  try {
    const base = config.apiBase.replace(/\/+$/, '')
    const res = await fetch(`${base}/api/advisor/bloodline`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        session_id: sid,
        sprite_index: ownSp.index,
        allow_leader: false,
        remember,
        top_k: 24,
        recommend: true,
      }),
    })
    const data = await res.json()
    if (!res.ok) {
      throw new Error(data?.detail || `HTTP ${res.status}`)
    }
    handleSessionUpdated(data)
    showQuickToast(`已标【${ownSp.name}】非首领并重算`, 2400)
  } catch (err) {
    showQuickToast(`重算失败: ${err?.message || '请求错误'}`, 3000)
  } finally {
    denyEvoBusy.value = false
  }
}

function onBrowserKeyDown(e) {
  if (!isTauri && e.altKey && e.key.toLowerCase() === 'q') {
    e.preventDefault()
    interactive.value = !interactive.value
  } else if (!isTauri && e.altKey && e.key.toLowerCase() === 'e') {
    e.preventDefault()
    denyCurrentLeaderEvolution(false)
  }
}

onMounted(async () => {
  window.addEventListener('keydown', onBrowserKeyDown)

  if (isTauri) {
    try {
      const { listen } = await import('@tauri-apps/api/event')
      unlistenInteractive = await listen('overlay-interactive-changed', (event) => {
        interactive.value = Boolean(event.payload)
      })
      unlistenDenyEvo = await listen('overlay-deny-leader-evo', () => {
        denyCurrentLeaderEvolution(false)
      })
    } catch {
      // ignore if outside tauri
    }
  }

  // 等待本地配置加载完成后再同步窗口标题、读取 apiBase 并启动轮询，防止覆盖已保存的配置
  await configReady
  if (isUnmounted) return

  if (isTauri) {
    await applyTargetTitle()
  }

  try {
    const base = config.apiBase.replace(/\/+$/, '')
    const res = await fetch(`${base}/api/advisor/auto-track/status`)
    if (res.ok) {
      applyTrackerStatus(await res.json())
    }
  } catch {
    // ignore if backend not started yet
  }

  await fetchSessionAdvice()
  scheduleNextPoll()
  clockTimer = window.setInterval(() => {
    nowMs.value = Date.now()
  }, 500)
})

onUnmounted(() => {
  isUnmounted = true
  window.removeEventListener('keydown', onBrowserKeyDown)
  if (pollTimer) clearTimeout(pollTimer)
  if (clockTimer) clearInterval(clockTimer)
  if (quickToastTimer) clearTimeout(quickToastTimer)
  if (unlistenInteractive) unlistenInteractive()
  if (unlistenDenyEvo) unlistenDenyEvo()
})
</script>

<template>
  <div
    class="relative h-screen w-screen overflow-hidden transition-colors duration-200"
    :class="interactive ? 'bg-[#09080f]/28 outline-2 -outline-offset-2 outline-[#67d4ff]/65' : ''"
  >
    <!-- 交互校准模式提示条 -->
    <div
      v-if="interactive"
      class="ov-glass ov-animate-enter pointer-events-none fixed left-4 top-4 z-40 flex items-center gap-2 rounded-full px-3 py-1 text-[11px] text-[#d9d3c9]"
    >
      <span class="h-2 w-2 rounded-full bg-[#67d4ff] shadow-[0_0_8px_#67d4ff]" />
      <span class="font-medium text-[#f6f1e7]">校准模式</span>
      <span class="text-[#9d97ac]">拖动角标对齐按钮 ·</span>
      <span class="ov-keycap ov-font-mono rounded px-1.5 py-0.5 text-[10px] text-[#f8dfa3]">Alt+Q</span>
      <span class="text-[#9d97ac]">收起面板</span>
    </div>

    <!-- 顶部/自定义位置胜率与非技能动作遥测胶囊 -->
    <div
      class="fixed -translate-x-1/2 -translate-y-1/2 z-30"
      :class="interactive ? 'cursor-grab active:cursor-grabbing pointer-events-auto' : 'pointer-events-none'"
      :style="{ left: `${config.hudPos.rx}%`, top: `${config.hudPos.ry}%` }"
      @pointerdown="onHudPointerDown"
      @pointermove="onHudPointerMove"
      @pointerup="onHudPointerUp"
      @pointercancel="onHudPointerUp"
    >
      <div
        class="ov-glass relative overflow-hidden rounded-full px-4 pt-1.5 pb-2 text-xs text-[#f6f1e7]"
        :class="interactive ? 'ov-calibrate-ring' : ''"
      >
        <div class="flex items-center gap-3">
          <div class="flex items-center gap-2">
            <span
              class="h-2 w-2 rounded-full"
              :class="lastError ? 'bg-[#f06d7a] shadow-[0_0_8px_#f06d7a]' : 'bg-[#5ad8a6] shadow-[0_0_8px_#5ad8a6]'"
            />
            <span class="text-[11px] tracking-wide text-[#b4aec0]">胜率</span>
            <span class="ov-font-mono text-sm font-extrabold tracking-tight" :class="winProbColorClass">
              {{ winProbText }}
            </span>
          </div>

          <div
            v-if="bestAction"
            class="flex items-center gap-1.5 rounded-full border border-[#e6be74]/70 bg-[#e6be74]/16 px-2.5 py-0.5 text-[11px] text-[#f8dfa3]"
          >
            <span class="text-[10px] font-semibold opacity-80">推荐</span>
            <span class="font-semibold">{{ top1CapsuleText }}</span>
            <span class="ov-font-mono font-bold">{{ Math.round((bestAction.prob || 0) * 100) }}%</span>
          </div>

          <span
            v-if="isItemTop1 && itemFollowUpHint"
            class="rounded-full border border-[#67d4ff]/45 bg-[#67d4ff]/16 px-2.5 py-0.5 text-[10px] font-semibold text-[#a8e5ff]"
          >
            道具后{{ itemFollowUpHint }}
          </span>

          <button
            v-if="isActiveOwnLeaderBloodline && !usingDemo"
            type="button"
            :disabled="denyEvoBusy"
            class="flex items-center gap-1 rounded-full border border-[#f06d7a]/60 bg-[#f06d7a]/16 px-2 py-0.5 text-[10px] font-semibold text-[#ffb3bb] transition hover:bg-[#f06d7a]/28 disabled:opacity-50"
            :class="interactive ? 'cursor-pointer' : ''"
            title="当前精灵被判定为首领血脉，若实际非首领按 Alt+E 立即重算"
            @click.stop="denyCurrentLeaderEvolution(false)"
          >
            <span>非首领</span>
            <span class="ov-keycap ov-font-mono rounded px-1 py-0 text-[9.5px] text-[#ffe1e4]">Alt+E</span>
          </button>

          <span
            v-if="quickToast"
            class="rounded-full border border-[#e6be74]/55 bg-[#e6be74]/18 px-2.5 py-0.5 text-[10px] font-medium text-[#f8dfa3]"
          >
            {{ quickToast }}
          </span>

          <span class="h-3 w-px bg-white/12" />
          <span
            v-if="turnLabel && !activityLabel.startsWith(turnLabel)"
            class="ov-font-mono text-[10.5px] font-semibold text-[#d9d3c9]"
          >
            {{ turnLabel }}
          </span>
          <span
            v-if="commitAgeText"
            class="ov-font-mono rounded-full border px-1.5 py-0.5 text-[9.5px] font-medium"
            :class="
              commitAgeStale
                ? 'border-[#f8dfa3]/55 bg-[#f8dfa3]/16 text-[#f8dfa3]'
                : 'border-white/12 bg-white/[0.04] text-[#b4aec0]'
            "
            title="本条推荐距离生成已过去的时间"
          >
            {{ commitAgeText }}
          </span>
          <span
            class="flex items-center gap-1.5 rounded-full border px-2 py-0.5 text-[10.5px] transition-colors"
            :class="
              lastError
                ? 'border-[#f06d7a]/40 bg-[#f06d7a]/14 text-[#ffb3bb]'
                : activityBusy
                  ? 'border-[#67d4ff]/50 bg-[#67d4ff]/16 text-[#a8e5ff] font-medium'
                  : autoTrackRunning
                    ? 'border-[#5ad8a6]/35 bg-[#5ad8a6]/10 text-[#9cf2ce]'
                    : 'border-white/10 bg-white/[0.04] text-[#9d97ac]'
            "
          >
            <span v-if="activityBusy" class="ov-spinner" />
            <span
              v-else-if="autoTrackRunning && !lastError"
              class="ov-live-dot h-1.5 w-1.5 rounded-full bg-[#5ad8a6]"
            />
            <span>{{ activityLabel }}</span>
          </span>
          <span
            v-if="latencyLabel"
            class="ov-font-mono rounded-full border px-1.5 py-0.5 text-[9.5px]"
            :class="
              latencySlow
                ? 'border-[#f59e0b]/55 bg-[#f59e0b]/18 text-[#fcd34d] font-semibold'
                : 'border-white/10 bg-white/[0.04] text-[#9d97ac]'
            "
            title="最近一次画面 OCR 识别耗时"
          >
            {{ latencyLabel }}
          </span>
        </div>

        <!-- 底部实时胜率能量条 -->
        <div class="absolute inset-x-0 bottom-0 h-[2.5px] bg-white/[0.07]">
          <div
            class="h-full transition-all duration-500 ease-out"
            :class="winBarColorClass"
            :style="{ width: `${winProbPct ?? 0}%` }"
          />
        </div>
      </div>
    </div>

    <!-- 战前选首发阶段推荐卡片（支持盲选 / 高段位明牌） -->
    <div
      v-if="!advice && leadRecommendation?.candidates?.length"
      class="ov-animate-enter pointer-events-none fixed left-1/2 top-16 z-25 -translate-x-1/2"
    >
      <div class="ov-glass-drawer rounded-2xl px-4 py-3 text-xs text-[#f6f1e7]">
        <div class="mb-2 flex items-center justify-between gap-4">
          <div class="flex items-center gap-2">
            <span class="h-1.5 w-1.5 rounded-full bg-[#f8dfa3] shadow-[0_0_8px_#f8dfa3]" />
            <span class="ov-font-display text-[13px] font-bold tracking-wide text-[#f8dfa3]">首发推荐</span>
          </div>
          <span class="rounded-full border border-[#67d4ff]/30 bg-[#67d4ff]/12 px-2 py-0.5 text-[10px] text-[#9ee0ff]">
            {{ leadRecommendation.mode === 'open_preview' ? `明牌推演 · 敌方 ${leadRecommendation.opp_preview?.length || 0} 宠` : '盲选推演' }}
          </span>
        </div>
        <div class="flex flex-wrap items-center gap-2">
          <div
            v-for="(cand, idx) in leadRecommendation.candidates"
            :key="`${cand.index}-${cand.name}`"
            class="relative overflow-hidden rounded-xl border px-2.5 pt-1.5 pb-2 text-[11px]"
            :class="
              idx === 0
                ? 'border-[#e6be74]/80 bg-[#e6be74]/16 text-[#fdf4df] font-semibold shadow-[0_0_14px_rgba(230,190,116,0.22)]'
                : idx === 1
                  ? 'border-[#5ad8a6]/55 bg-[#5ad8a6]/12 text-[#d9faec]'
                  : 'border-white/12 bg-white/[0.05] text-[#cfc9da]'
            "
          >
            <div class="flex items-center gap-1.5">
              <span class="ov-font-mono text-[10px] opacity-75">#{{ idx + 1 }}</span>
              <span>{{ cand.name }}</span>
              <span class="ov-font-mono font-bold">{{ Math.round((cand.win_prob || 0) * 100) }}%</span>
            </div>
            <div class="absolute inset-x-0 bottom-0 h-[2px] bg-white/10">
              <div
                class="h-full"
                :class="idx === 0 ? 'bg-[#f8dfa3]' : idx === 1 ? 'bg-[#5ad8a6]' : 'bg-white/35'"
                :style="{ width: `${Math.min(100, Math.round((cand.win_prob || 0) * 100))}%` }"
              />
            </div>
          </div>
        </div>
      </div>
    </div>

    <!-- 4 个技能槽位概率角标 -->
    <SkillBadge
      v-for="slot in config.slots"
      :key="slot.slot"
      :slot-index="slot.slot"
      :key-label="slot.keyLabel"
      :rx="slot.rx"
      :ry="slot.ry"
      :interactive="interactive"
      :has-advice="Boolean(advice) && !isForcedSwitch"
      :skill-name="activeOwnSkills[slot.slot] || ''"
      :actions="skillActionsBySlot[slot.slot]"
      :is-top1="followUpBest?.kind === 'skill' && followUpBest?.skill_slot === slot.slot"
      @move="({ slotIndex, rx, ry }) => updateSlotPosition(slotIndex, rx, ry)"
    />

    <!-- 聚能 / 道具 / 换宠 可拖拽概率角标 -->
    <ActionBadge
      v-for="extra in config.extraSlots"
      :key="extra.key"
      :action-key="extra.key"
      :label="extra.label"
      :rx="extra.rx"
      :ry="extra.ry"
      :interactive="interactive"
      :has-advice="Boolean(advice)"
      :actions="extraActionsByKey[extra.key] || []"
      :is-top1="isExtraTop1(extra.key)"
      :follow-up-hint="extra.key === 'item' ? itemFollowUpHint : ''"
      @move="({ actionKey, rx, ry }) => updateExtraSlotPosition(actionKey, rx, ry)"
    />

    <!-- Alt+Q 呼出的极简实战控制抽屉 -->
    <AdvisorDrawer
      v-if="interactive"
      :api-base="config.apiBase"
      :session-id="config.sessionId"
      :session-state="sessionState"
      :target-title="config.targetTitle"
      :aspect-key="aspectKey"
      :config-path="configPath"
      :using-demo="usingDemo"
      :last-error="lastError"
      @update:session-id="(v) => { config.sessionId = v; usingDemo = false; fetchSessionAdvice() }"
      @update:target-title="(v) => { config.targetTitle = v }"
      @apply-title="applyTargetTitle"
      @toggle-demo="toggleDemo"
      @reset-positions="resetPositions"
      @lock="lockAndPassThrough"
      @session-updated="handleSessionUpdated"
      @auto-track-changed="(v) => { const next = Boolean(v); if (next !== autoTrackRunning) { autoTrackRunning = next; if (next) { usingDemo = false; fetchSessionAdvice() } } }"
      @auto-track-status="(st) => { applyTrackerStatus(st); if (st?.running) { usingDemo = false; fetchSessionAdvice() } }"
    />
  </div>
</template>
