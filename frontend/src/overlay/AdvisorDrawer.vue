<script setup>
import { computed, onMounted, onUnmounted, reactive, ref, watch } from 'vue'

const props = defineProps({
  apiBase: { type: String, default: '' },
  sessionId: { type: String, default: '' },
  sessionState: { type: Object, default: null },
  targetTitle: { type: String, default: '洛克王国' },
  aspectKey: { type: String, default: '16:9' },
  configPath: { type: String, default: '' },
  usingDemo: { type: Boolean, default: false },
  lastError: { type: String, default: '' },
})

const emit = defineEmits([
  'update:sessionId',
  'update:targetTitle',
  'apply-title',
  'toggle-demo',
  'reset-positions',
  'lock',
  'session-updated',
  'auto-track-changed',
  'auto-track-status',
])

const activeTab = ref(props.sessionId ? 'sync' : 'create')
const presets = ref([])
const spriteNames = ref([])
const presetQuery = ref('')
const selectedPresetIdx = ref(0)
const createForm = reactive({
  leadIndex: 0,
  oppLead: '',
  oppTeamSize: 6,
})

const syncForm = reactive({
  ownActiveIndex: 0,
  ownHpPct: 100,
  ownEnergy: 2,
  oppActiveName: '',
  oppHpPct: 100,
  oppEnergy: 2,
  advanceTurn: true,
})

const busy = ref(false)
const localMsg = ref('')
const localErr = ref('')
const autoTrackBusy = ref(false)
const autoTrackStatus = ref({
  running: false,
  phase: 'STOPPED',
  activity: '',
  activity_busy: false,
  matched_team_name: null,
  last_summary: '未开启',
  last_error: '',
  turn: 0,
})
let autoTrackTimer = null

// 本地队伍库与血脉纠偏记忆
const userTeams = ref([])
const bloodlineOverrides = ref({})
const selectedUserTeamId = ref('')
const teamCodeInput = ref('')
const teamNameInput = ref('')
const rememberBloodline = ref(false)
const bloodlineBusyIdx = ref(-1)

const baseUrl = computed(() => props.apiBase.replace(/\/+$/, ''))

const filteredPresets = computed(() => {
  const q = presetQuery.value.trim().toLowerCase()
  if (!q) return presets.value.map((p, i) => ({ ...p, _idx: i }))
  return presets.value
    .map((p, i) => ({ ...p, _idx: i }))
    .filter(
      (p) =>
        p.name.toLowerCase().includes(q) ||
        p.team.some((s) => s.name.toLowerCase().includes(q)),
    )
})

const currentPreset = computed(() => presets.value[selectedPresetIdx.value] ?? null)

watch(filteredPresets, (list) => {
  if (list.length > 0 && !list.some((p) => p._idx === selectedPresetIdx.value)) {
    selectedPresetIdx.value = list[0]._idx
  }
})

watch(currentPreset, (preset) => {
  if (preset) {
    createForm.leadIndex = preset.lead_index ?? 0
  }
})

// 当后端快照更新时，同步刷新滑条/能量默认值
watch(
  () => props.sessionState,
  (st) => {
    if (!st) return
    const ownIdx = Number.isInteger(st.own_active_index) ? st.own_active_index : 0
    syncForm.ownActiveIndex = ownIdx
    const ownActive = (st.own_team || []).find((s) => s.index === ownIdx)
    if (ownActive) {
      syncForm.ownHpPct = Math.round(Number(ownActive.hp_pct ?? 100))
      syncForm.ownEnergy = Number(ownActive.energy ?? 0)
    }
    const oppActive = (st.opp_seen_team || []).find((s) => s.is_active)
    if (oppActive) {
      syncForm.oppActiveName = oppActive.name || ''
      syncForm.oppHpPct = Math.round(Number(oppActive.hp_pct ?? 100))
      syncForm.oppEnergy = Number(oppActive.energy ?? 0)
    }
  },
  { immediate: true },
)

async function loadMetadata() {
  try {
    const [pRes, sRes] = await Promise.all([
      fetch(`${baseUrl.value}/api/advisor/presets`),
      fetch(`${baseUrl.value}/api/sprites`),
    ])
    if (pRes.ok) {
      const data = await pRes.json()
      presets.value = Array.isArray(data.presets) ? data.presets : []
      if (presets.value.length > 0) {
        createForm.leadIndex = presets.value[0].lead_index ?? 0
      }
    }
    if (sRes.ok) {
      const data = await sRes.json()
      const list = Array.isArray(data.sprites) ? data.sprites : []
      spriteNames.value = Array.from(new Set(list.map((x) => x.name).filter(Boolean)))
    }
  } catch {
    // 后端尚未启动时静默等待
  }
}

async function createSession(lockAfter = false) {
  if (!currentPreset.value) {
    localErr.value = '未获取到预设阵容，请确认本地服务已启动'
    return
  }
  busy.value = true
  localErr.value = ''
  localMsg.value = ''
  try {
    const payload = {
      team: currentPreset.value.team,
      lead_index: createForm.leadIndex,
      opp_team_size: Number(createForm.oppTeamSize) || 6,
      opp_lead: createForm.oppLead.trim() || null,
      top_k: 24,
      recommend: true,
    }
    const res = await fetch(`${baseUrl.value}/api/advisor/session`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    })
    const data = await res.json()
    if (!res.ok) {
      throw new Error(data?.detail || `请求失败（${res.status}）`)
    }
    emit('session-updated', data)
    activeTab.value = 'sync'
    localMsg.value = '对局已创建'
    if (lockAfter) emit('lock')
  } catch (err) {
    localErr.value = err?.message || '创建对局失败'
  } finally {
    busy.value = false
  }
}

async function submitSync(lockAfter = false) {
  if (!props.sessionId.trim()) {
    localErr.value = '请先在「手动开局」创建对局，或开启上方自动追踪'
    return
  }
  busy.value = true
  localErr.value = ''
  localMsg.value = ''
  try {
    const oppPayload = {
      hp_pct: Number(syncForm.oppHpPct),
      energy: Number(syncForm.oppEnergy),
    }
    if (syncForm.oppActiveName.trim()) {
      oppPayload.active_name = syncForm.oppActiveName.trim()
    }
    const payload = {
      session_id: props.sessionId.trim(),
      advance_turn: syncForm.advanceTurn,
      own: {
        active_index: Number(syncForm.ownActiveIndex),
        hp_pct: Number(syncForm.ownHpPct),
        energy: Number(syncForm.ownEnergy),
      },
      opp: oppPayload,
      top_k: 24,
      recommend: true,
    }
    const res = await fetch(`${baseUrl.value}/api/advisor/sync`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    })
    const data = await res.json()
    if (!res.ok) {
      throw new Error(data?.detail || `请求失败（${res.status}）`)
    }
    emit('session-updated', data)
    localMsg.value = data?.state?.turn != null ? `已更新至第 ${data.state.turn} 回合` : '状态已更新'
    if (lockAfter) emit('lock')
  } catch (err) {
    localErr.value = err?.message || '刷新推荐失败'
  } finally {
    busy.value = false
  }
}

function clampEnergy(val) {
  return Math.max(0, Math.min(10, Number(val) || 0))
}

function selectOwnSprite(sp) {
  syncForm.ownActiveIndex = sp.index
  syncForm.ownHpPct = Math.round(Number(sp.hp_pct ?? 100))
  syncForm.ownEnergy = clampEnergy(sp.energy ?? 0)
}

async function fetchAutoTrackStatus() {
  try {
    const res = await fetch(`${baseUrl.value}/api/advisor/auto-track/status`)
    if (!res.ok) return
    const data = await res.json()
    const prevRunning = Boolean(autoTrackStatus.value?.running)
    const nextRunning = Boolean(data?.running)
    autoTrackStatus.value = data
    emit('auto-track-status', data)
    if (nextRunning !== prevRunning) {
      emit('auto-track-changed', nextRunning)
    }
  } catch {
    // 后端未启动时静默
  }
}

async function toggleAutoTrack(lockAfter = false) {
  autoTrackBusy.value = true
  localErr.value = ''
  try {
    const running = Boolean(autoTrackStatus.value?.running)
    const url = running
      ? `${baseUrl.value}/api/advisor/auto-track/stop`
      : `${baseUrl.value}/api/advisor/auto-track/start`
    const lockedTeam = userTeams.value.find((t) => t.id === selectedUserTeamId.value) || null
    const payload = running
      ? {}
      : {
          target_title: props.targetTitle.trim() || '洛克王国',
          item: lockedTeam?.item || autoTrackItem.value,
          team: lockedTeam ? lockedTeam.team : null,
          top_k: 24,
        }
    const res = await fetch(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    })
    const data = await res.json()
    if (!res.ok) {
      throw new Error(data?.detail || `请求失败（${res.status}）`)
    }
    autoTrackStatus.value = data
    emit('auto-track-status', data)
    emit('auto-track-changed', Boolean(data?.running))
    if (data?.running) {
      emit('update:sessionId', '')
      localMsg.value = '自动追踪已开启，收起面板后即可正常操作'
      if (lockAfter) emit('lock')
    } else {
      localMsg.value = '已停止自动追踪'
    }
  } catch (err) {
    localErr.value = err?.message || '自动追踪操作失败'
  } finally {
    autoTrackBusy.value = false
  }
}

const autoTrackItem = ref('进化之力')

async function loadUserTeams() {
  try {
    const res = await fetch(`${baseUrl.value}/api/advisor/user-teams`)
    if (!res.ok) return
    const data = await res.json()
    userTeams.value = Array.isArray(data.teams) ? data.teams : []
    bloodlineOverrides.value = data.bloodline_overrides && typeof data.bloodline_overrides === 'object' ? data.bloodline_overrides : {}
  } catch {
    // ignore
  }
}

async function importUserTeam() {
  const code = teamCodeInput.value.trim()
  if (!code) {
    localErr.value = '请先粘贴游戏导出的队伍码'
    return
  }
  busy.value = true
  localErr.value = ''
  localMsg.value = ''
  try {
    const res = await fetch(`${baseUrl.value}/api/advisor/user-teams/import`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        name: teamNameInput.value.trim() || null,
        team_code: code,
      }),
    })
    const data = await res.json()
    if (!res.ok) {
      throw new Error(data?.detail || `导入失败（${res.status}）`)
    }
    userTeams.value = Array.isArray(data.teams) ? data.teams : []
    teamCodeInput.value = ''
    teamNameInput.value = ''
    localMsg.value = `已保存到本地队伍库：${data.team?.name || '自定义队伍'}`
  } catch (err) {
    localErr.value = err?.message || '解析队伍码失败'
  } finally {
    busy.value = false
  }
}

async function deleteUserTeam(teamId) {
  try {
    const res = await fetch(`${baseUrl.value}/api/advisor/user-teams/${encodeURIComponent(teamId)}`, {
      method: 'DELETE',
    })
    if (!res.ok) return
    const data = await res.json()
    userTeams.value = Array.isArray(data.teams) ? data.teams : []
    if (selectedUserTeamId.value === teamId) {
      selectedUserTeamId.value = ''
    }
    localMsg.value = '已删除本地队伍'
  } catch {
    // ignore
  }
}

async function removeBloodlineOverride(spriteName) {
  try {
    const res = await fetch(`${baseUrl.value}/api/advisor/user-bloodlines/${encodeURIComponent(spriteName)}`, {
      method: 'DELETE',
    })
    if (!res.ok) return
    const data = await res.json()
    bloodlineOverrides.value = data.bloodline_overrides || {}
    localMsg.value = `已清除【${spriteName}】的本地血脉记忆`
  } catch {
    // ignore
  }
}

async function toggleSpriteLeader(sp) {
  if (!props.sessionId.trim() || bloodlineBusyIdx.value >= 0) return
  const nextAllow = sp.bloodline !== '首领'
  bloodlineBusyIdx.value = sp.index
  localErr.value = ''
  localMsg.value = ''
  try {
    const res = await fetch(`${baseUrl.value}/api/advisor/bloodline`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        session_id: props.sessionId.trim(),
        sprite_index: sp.index,
        allow_leader: nextAllow,
        remember: rememberBloodline.value,
        top_k: 24,
        recommend: true,
      }),
    })
    const data = await res.json()
    if (!res.ok) {
      throw new Error(data?.detail || `修改失败（${res.status}）`)
    }
    emit('session-updated', data)
    if (rememberBloodline.value) {
      await loadUserTeams()
    }
    localMsg.value = `已标【${sp.name}】为${nextAllow ? '首领血脉' : '非首领'}并重算`
  } catch (err) {
    localErr.value = err?.message || '修改血脉失败'
  } finally {
    bloodlineBusyIdx.value = -1
  }
}

// 控制台可拖拽定位（默认放在右上角，彻底避开左下角聚能按钮与右下角技能区）
const drawerPos = reactive({
  x: typeof window !== 'undefined' ? Math.max(16, window.innerWidth - 368) : 16,
  y: 56,
})
const draggingDrawer = ref(false)
let dragOffsetX = 0
let dragOffsetY = 0

function onDrawerHeaderDown(e) {
  if (e.target.closest('button')) return
  e.preventDefault()
  draggingDrawer.value = true
  dragOffsetX = e.clientX - drawerPos.x
  dragOffsetY = e.clientY - drawerPos.y
  e.currentTarget.setPointerCapture(e.pointerId)
}

function onDrawerHeaderMove(e) {
  if (!draggingDrawer.value) return
  const maxX = Math.max(16, (window.innerWidth || 1280) - 364)
  const maxY = Math.max(16, (window.innerHeight || 720) - 120)
  drawerPos.x = Math.min(maxX, Math.max(12, e.clientX - dragOffsetX))
  drawerPos.y = Math.min(maxY, Math.max(12, e.clientY - dragOffsetY))
}

function onDrawerHeaderUp(e) {
  if (!draggingDrawer.value) return
  draggingDrawer.value = false
  if (e.currentTarget.hasPointerCapture(e.pointerId)) {
    e.currentTarget.releasePointerCapture(e.pointerId)
  }
}

onMounted(() => {
  drawerPos.x = Math.max(16, (window.innerWidth || 1280) - 368)
  loadMetadata()
  loadUserTeams()
  fetchAutoTrackStatus()
  autoTrackTimer = window.setInterval(fetchAutoTrackStatus, 1500)
})

onUnmounted(() => {
  if (autoTrackTimer) clearInterval(autoTrackTimer)
})
</script>

<template>
  <div
    class="ov-glass-drawer ov-animate-enter fixed z-50 w-[356px] rounded-2xl p-3.5 text-xs text-[#f6f1e7] pointer-events-auto"
    :style="{ left: `${drawerPos.x}px`, top: `${drawerPos.y}px` }"
  >
    <!-- 顶栏：可拖拽标题 + 收起面板 -->
    <div
      class="mb-3 flex items-center justify-between gap-2 border-b border-white/10 pb-2.5 select-none cursor-grab active:cursor-grabbing"
      @pointerdown="onDrawerHeaderDown"
      @pointermove="onDrawerHeaderMove"
      @pointerup="onDrawerHeaderUp"
      @pointercancel="onDrawerHeaderUp"
    >
      <div class="flex items-center gap-2">
        <span class="h-2 w-2 rounded-full bg-[#e6be74] shadow-[0_0_8px_#e6be74]" />
        <span class="ov-font-display text-[14px] font-bold tracking-wide text-[#f8dfa3]">星象副驾驶</span>
        <span class="ov-keycap ov-font-mono rounded px-1.5 py-0.5 text-[10px] text-[#d9d3c9]">Alt+Q</span>
      </div>
      <button
        type="button"
        class="rounded-lg bg-gradient-to-r from-[#d4a046] to-[#f0cc84] px-2.5 py-1 text-[11px] font-bold text-[#14111a] shadow-[0_2px_10px_rgba(230,190,116,0.35)] transition hover:brightness-110 active:translate-y-[0.5px] cursor-pointer"
        @click="$emit('lock')"
      >
        收起面板
      </button>
    </div>

    <!-- 全自动对局追踪栏（BattleFlowFSM 后台驱动） -->
    <div
      class="mb-3 rounded-xl border px-3 py-2.5 transition-colors"
      :class="
        autoTrackStatus.running
          ? 'border-[#5ad8a6]/45 bg-[#5ad8a6]/[0.09]'
          : 'border-white/10 bg-white/[0.03]'
      "
    >
      <div class="flex items-center justify-between gap-2">
        <div class="flex items-center gap-2 min-w-0">
          <span
            class="h-2 w-2 shrink-0 rounded-full"
            :class="autoTrackStatus.running ? 'bg-[#5ad8a6] shadow-[0_0_8px_#5ad8a6] animate-pulse' : 'bg-[#6f6880]'"
          />
          <span class="font-semibold text-[#f6f1e7] truncate">
            {{ autoTrackStatus.running ? `追踪中 · 第 ${autoTrackStatus.turn || 0} 回合` : '自动追踪对局' }}
          </span>
          <span
            v-if="autoTrackStatus.running && autoTrackStatus.capture_mode"
            class="shrink-0 rounded-md px-1.5 py-0.5 text-[9.5px] font-medium"
            :class="
              autoTrackStatus.capture_mode === 'wgc' || autoTrackStatus.capture_mode === 'printwindow'
                ? 'bg-[#5ad8a6]/20 text-[#9cf2ce]'
                : 'bg-[#e6be74]/20 text-[#f8dfa3]'
            "
          >
            {{ autoTrackStatus.capture_mode === 'wgc' ? '后台捕获' : autoTrackStatus.capture_mode === 'printwindow' ? '窗口捕获' : '屏幕捕获' }}
          </span>
        </div>
        <div class="flex items-center gap-1.5 shrink-0">
          <select
            v-if="!autoTrackStatus.running"
            v-model="autoTrackItem"
            class="rounded-md border border-white/15 bg-[#12101a] px-1.5 py-1 text-[10px] text-[#e6e0d4] outline-none focus:border-[#e6be74]"
            title="选择本局携带道具"
          >
            <option value="进化之力">进化之力 · 1次</option>
            <option value="愿力">愿力 · 2次</option>
            <option value="无">不带道具</option>
          </select>
          <button
            type="button"
            :disabled="autoTrackBusy"
            class="shrink-0 rounded-lg px-2.5 py-1 text-[11px] font-bold transition disabled:opacity-45 cursor-pointer"
            :class="
              autoTrackStatus.running
                ? 'bg-[#f06d7a]/90 text-white hover:bg-[#f06d7a]'
                : 'bg-[#5ad8a6] text-[#0d1915] hover:brightness-110'
            "
            @click="toggleAutoTrack(!autoTrackStatus.running)"
          >
            {{ autoTrackStatus.running ? '停止追踪' : '开启追踪' }}
          </button>
        </div>
      </div>
      <div v-if="autoTrackStatus.running && autoTrackStatus.activity" class="mt-1.5 flex items-center gap-1.5 text-[10.5px]">
        <span v-if="autoTrackStatus.activity_busy" class="ov-spinner" />
        <span v-else class="ov-live-dot h-1.5 w-1.5 shrink-0 rounded-full bg-[#5ad8a6]" />
        <span :class="autoTrackStatus.activity_busy ? 'text-[#a8e5ff] font-medium' : 'text-[#9cf2ce]'" class="truncate">
          {{ autoTrackStatus.activity }}
        </span>
      </div>
      <div v-if="autoTrackStatus.matched_team_name" class="mt-1 flex items-center gap-1.5 text-[10px] text-[#f8dfa3]">
        <span class="rounded bg-[#e6be74]/18 px-1.5 py-0.5 font-medium">本地队库自动命中：{{ autoTrackStatus.matched_team_name }}</span>
      </div>
      <div
        class="mt-1 truncate text-[10.5px]"
        :class="autoTrackStatus.last_error ? 'text-[#ffb3bb]' : 'text-[#9d97ac]'"
      >
        {{ autoTrackStatus.last_error || autoTrackStatus.last_summary || '开启后自动识别双方阵容，每回合实时刷新推荐' }}
      </div>
    </div>

    <!-- 4 个分段页签 -->
    <div class="mb-3 grid grid-cols-4 gap-1 rounded-xl border border-white/10 bg-[#0d0c13]/90 p-1 text-[11px]">
      <button
        type="button"
        class="rounded-lg py-1.5 font-medium transition cursor-pointer"
        :class="
          activeTab === 'sync'
            ? 'bg-[#e6be74]/20 text-[#f8dfa3] shadow-[inset_0_1px_0_rgba(255,245,220,0.2)]'
            : 'text-[#8f899f] hover:text-[#e6e0d4]'
        "
        @click="activeTab = 'sync'"
      >
        回合同步
      </button>
      <button
        type="button"
        class="rounded-lg py-1.5 font-medium transition cursor-pointer"
        :class="
          activeTab === 'teams'
            ? 'bg-[#e6be74]/20 text-[#f8dfa3] shadow-[inset_0_1px_0_rgba(255,245,220,0.2)]'
            : 'text-[#8f899f] hover:text-[#e6e0d4]'
        "
        @click="activeTab = 'teams'"
      >
        队伍库
      </button>
      <button
        type="button"
        class="rounded-lg py-1.5 font-medium transition cursor-pointer"
        :class="
          activeTab === 'create'
            ? 'bg-[#e6be74]/20 text-[#f8dfa3] shadow-[inset_0_1px_0_rgba(255,245,220,0.2)]'
            : 'text-[#8f899f] hover:text-[#e6e0d4]'
        "
        @click="activeTab = 'create'"
      >
        手动开局
      </button>
      <button
        type="button"
        class="rounded-lg py-1.5 font-medium transition cursor-pointer"
        :class="
          activeTab === 'calibrate'
            ? 'bg-[#e6be74]/20 text-[#f8dfa3] shadow-[inset_0_1px_0_rgba(255,245,220,0.2)]'
            : 'text-[#8f899f] hover:text-[#e6e0d4]'
        "
        @click="activeTab = 'calibrate'"
      >
        校准设置
      </button>
    </div>

    <datalist id="overlay-sprite-names">
      <option v-for="name in spriteNames" :key="name" :value="name" />
    </datalist>

    <!-- Tab 1: 回合同步 -->
    <div v-if="activeTab === 'sync'" class="space-y-2.5">
      <div
        v-if="!sessionId"
        class="rounded-xl border border-[#e6be74]/35 bg-[#e6be74]/10 px-3 py-2 text-[11px] text-[#f8dfa3]"
      >
        尚未连接对局，可开启上方自动追踪，或切到「手动开局」创建。
      </div>

      <!-- 我方状态 -->
      <div class="rounded-xl border border-white/10 bg-white/[0.03] p-2.5 space-y-2">
        <div class="flex items-center justify-between">
          <span class="font-semibold text-[#5ad8a6]">我方出战</span>
          <span v-if="sessionState?.turn != null" class="ov-font-mono text-[10.5px] text-[#9d97ac]">
            第 {{ sessionState.turn }} 回合
          </span>
        </div>

        <div v-if="sessionState?.own_team?.length" class="space-y-1.5">
          <div class="flex flex-wrap gap-1.5">
            <div
              v-for="sp in sessionState.own_team"
              :key="sp.index"
              class="inline-flex items-center overflow-hidden rounded-lg border text-[11px] transition"
              :class="
                syncForm.ownActiveIndex === sp.index
                  ? 'border-[#5ad8a6]/80 bg-[#5ad8a6]/20 text-[#d9faec] font-semibold'
                  : sp.is_fainted
                    ? 'border-white/5 bg-white/[0.03] text-[#6d677c] line-through'
                    : 'border-white/10 bg-white/[0.04] text-[#cfc9da]'
              "
            >
              <button
                type="button"
                class="px-2 py-0.5 hover:bg-white/10 cursor-pointer"
                @click="selectOwnSprite(sp)"
              >
                {{ sp.name }}
              </button>
              <button
                v-if="sp.has_leader_form"
                type="button"
                :disabled="bloodlineBusyIdx === sp.index"
                class="border-l border-white/12 px-1.5 py-0.5 text-[9.5px] font-medium transition cursor-pointer disabled:opacity-45"
                :class="
                  sp.bloodline === '首领'
                    ? 'bg-[#e6be74]/22 text-[#f8dfa3] hover:bg-[#f06d7a]/25 hover:text-[#ffb3bb]'
                    : 'bg-white/[0.04] text-[#8f899f] hover:bg-[#e6be74]/18 hover:text-[#f8dfa3]'
                "
                :title="sp.bloodline === '首领' ? '点击标为非首领血脉并立即重算（也可用 Alt+E）' : '点击恢复首领血脉并重算'"
                @click.stop="toggleSpriteLeader(sp)"
              >
                {{ sp.bloodline === '首领' ? '首领' : '非首领' }}
              </button>
            </div>
          </div>
          <label
            v-if="sessionState.own_team.some((s) => s.has_leader_form)"
            class="flex items-center gap-1.5 text-[10px] text-[#9d97ac] cursor-pointer"
          >
            <input v-model="rememberBloodline" type="checkbox" class="accent-[#e6be74]" />
            点击「首领/非首领」时同步记入本地（后续对局默认生效）
          </label>
        </div>

        <div class="flex items-center gap-2">
          <span class="w-9 text-[10.5px] text-[#9d97ac]">血量%</span>
          <input
            v-model.number="syncForm.ownHpPct"
            type="range"
            min="0"
            max="100"
            step="1"
            class="ov-range ov-range-jade flex-1"
          />
          <input
            v-model.number="syncForm.ownHpPct"
            type="number"
            min="0"
            max="100"
            class="ov-font-mono w-14 rounded-lg border border-white/15 bg-[#0e0d15] px-1.5 py-0.5 text-right text-xs text-[#f6f1e7]"
          />
        </div>

        <div class="flex items-center justify-between">
          <span class="text-[11px] text-[#9d97ac]">能量</span>
          <div class="flex items-center gap-1.5">
            <button
              type="button"
              class="h-6 w-6 rounded-md border border-white/12 bg-white/[0.07] font-bold text-[#f6f1e7] hover:bg-white/15 cursor-pointer"
              @click="syncForm.ownEnergy = clampEnergy(syncForm.ownEnergy - 1)"
            >
              -
            </button>
            <span class="ov-font-mono w-7 text-center text-[13px] font-bold text-[#f8dfa3]">
              {{ syncForm.ownEnergy }}
            </span>
            <button
              type="button"
              class="h-6 w-6 rounded-md border border-white/12 bg-white/[0.07] font-bold text-[#f6f1e7] hover:bg-white/15 cursor-pointer"
              @click="syncForm.ownEnergy = clampEnergy(syncForm.ownEnergy + 1)"
            >
              +
            </button>
          </div>
        </div>
      </div>

      <!-- 敌方状态 -->
      <div class="rounded-xl border border-white/10 bg-white/[0.03] p-2.5 space-y-2">
        <div class="flex items-center justify-between gap-2">
          <span class="font-semibold text-[#f06d7a]">敌方出战</span>
          <input
            v-model="syncForm.oppActiveName"
            list="overlay-sprite-names"
            type="text"
            placeholder="输入敌方精灵名"
            class="w-44 rounded-lg border border-white/15 bg-[#0e0d15] px-2.5 py-1 text-[11px] text-[#f6f1e7] placeholder-[#6f6880] outline-none focus:border-[#f06d7a]"
          />
        </div>

        <div class="flex items-center gap-2">
          <span class="w-9 text-[10.5px] text-[#9d97ac]">血量%</span>
          <input
            v-model.number="syncForm.oppHpPct"
            type="range"
            min="0"
            max="100"
            step="1"
            class="ov-range ov-range-crimson flex-1"
          />
          <input
            v-model.number="syncForm.oppHpPct"
            type="number"
            min="0"
            max="100"
            class="ov-font-mono w-14 rounded-lg border border-white/15 bg-[#0e0d15] px-1.5 py-0.5 text-right text-xs text-[#f6f1e7]"
          />
        </div>

        <div class="flex items-center justify-between">
          <span class="text-[11px] text-[#9d97ac]">能量</span>
          <div class="flex items-center gap-1.5">
            <button
              type="button"
              class="h-6 w-6 rounded-md border border-white/12 bg-white/[0.07] font-bold text-[#f6f1e7] hover:bg-white/15 cursor-pointer"
              @click="syncForm.oppEnergy = clampEnergy(syncForm.oppEnergy - 1)"
            >
              -
            </button>
            <span class="ov-font-mono w-7 text-center text-[13px] font-bold text-[#f8dfa3]">
              {{ syncForm.oppEnergy }}
            </span>
            <button
              type="button"
              class="h-6 w-6 rounded-md border border-white/12 bg-white/[0.07] font-bold text-[#f6f1e7] hover:bg-white/15 cursor-pointer"
              @click="syncForm.oppEnergy = clampEnergy(syncForm.oppEnergy + 1)"
            >
              +
            </button>
          </div>
        </div>
      </div>

      <label class="flex items-center gap-2 text-[11px] text-[#b4aec0] cursor-pointer">
        <input v-model="syncForm.advanceTurn" type="checkbox" class="accent-[#e6be74]" />
        同步后进入下一回合
      </label>

      <div class="grid grid-cols-2 gap-2">
        <button
          type="button"
          :disabled="busy || !sessionId"
          class="rounded-xl border border-[#e6be74]/45 bg-[#e6be74]/18 py-1.5 font-semibold text-[#f8dfa3] transition hover:bg-[#e6be74]/28 disabled:opacity-40 cursor-pointer"
          @click="submitSync(false)"
        >
          {{ busy ? '计算中...' : '刷新推荐' }}
        </button>
        <button
          type="button"
          :disabled="busy || !sessionId"
          class="rounded-xl bg-[#5ad8a6] py-1.5 font-bold text-[#0c1a15] transition hover:brightness-110 disabled:opacity-40 cursor-pointer"
          @click="submitSync(true)"
        >
          刷新并继续
        </button>
      </div>
    </div>

    <!-- Tab 2: 我的本地队伍库 -->
    <div v-else-if="activeTab === 'teams'" class="space-y-2.5 max-h-[420px] overflow-y-auto pr-0.5">
      <div class="rounded-xl border border-white/10 bg-white/[0.03] p-2.5 space-y-2">
        <div class="flex items-center justify-between">
          <span class="font-semibold text-[#f8dfa3]">粘贴游戏队伍码</span>
          <span class="text-[10px] text-[#9d97ac]">开局自动匹配血脉与技能</span>
        </div>
        <input
          v-model="teamNameInput"
          type="text"
          placeholder="队伍名称（留空则自动读取 ### 标题）"
          class="w-full rounded-lg border border-white/15 bg-[#0e0d15] px-2.5 py-1 text-[11px] text-[#f6f1e7] placeholder-[#6f6880] outline-none focus:border-[#e6be74]"
        />
        <textarea
          v-model="teamCodeInput"
          rows="4"
          placeholder="# 魔法：进化之力&#10;# 火神：首领血脉、{火云车、吹火、防御、暗突袭}&#10;# 春花兔：幽系血脉、{甜心续航、勾魂、抽枝、移花接木}"
          class="w-full rounded-lg border border-white/15 bg-[#0e0d15] p-2 text-[10.5px] leading-relaxed text-[#f6f1e7] placeholder-[#6f6880] outline-none focus:border-[#e6be74]"
        />
        <button
          type="button"
          :disabled="busy || !teamCodeInput.trim()"
          class="w-full rounded-lg bg-[#e6be74] py-1.5 text-[11px] font-bold text-[#14111a] transition hover:brightness-110 disabled:opacity-40 cursor-pointer"
          @click="importUserTeam"
        >
          {{ busy ? '解析中...' : '解析并保存到本地队伍库' }}
        </button>
      </div>

      <div class="space-y-1.5">
        <div class="flex items-center justify-between text-[10.5px] text-[#9d97ac]">
          <span>已保存队伍（{{ userTeams.length }}）</span>
          <button
            v-if="selectedUserTeamId"
            type="button"
            class="text-[#67d4ff] hover:underline cursor-pointer"
            @click="selectedUserTeamId = ''"
          >
            恢复自动匹配
          </button>
        </div>
        <div v-if="!userTeams.length" class="rounded-xl border border-dashed border-white/10 px-3 py-3 text-center text-[10.5px] text-[#7c768c]">
          暂无本地队伍。保存后，开启自动追踪识别到首发名单会自动套用对应血脉与道具。
        </div>
        <div
          v-for="t in userTeams"
          :key="t.id"
          class="rounded-xl border px-2.5 py-2 space-y-1 transition"
          :class="
            selectedUserTeamId === t.id
              ? 'border-[#5ad8a6]/70 bg-[#5ad8a6]/10'
              : 'border-white/10 bg-white/[0.03]'
          "
        >
          <div class="flex items-center justify-between gap-2">
            <div class="min-w-0 flex items-center gap-1.5">
              <span class="font-semibold text-[#f6f1e7] truncate">{{ t.name }}</span>
              <span class="shrink-0 rounded bg-[#e6be74]/18 px-1.5 py-0.5 text-[9.5px] text-[#f8dfa3]">{{ t.item || '进化之力' }}</span>
            </div>
            <div class="flex items-center gap-1 shrink-0">
              <button
                type="button"
                class="rounded-md border px-1.5 py-0.5 text-[10px] transition cursor-pointer"
                :class="
                  selectedUserTeamId === t.id
                    ? 'border-[#5ad8a6]/70 bg-[#5ad8a6]/25 text-[#d9faec]'
                    : 'border-white/15 bg-white/[0.05] text-[#cfc9da] hover:bg-white/12'
                "
                @click="selectedUserTeamId = selectedUserTeamId === t.id ? '' : t.id"
              >
                {{ selectedUserTeamId === t.id ? '已锁定' : '锁定追踪' }}
              </button>
              <button
                type="button"
                class="rounded-md border border-[#f06d7a]/35 bg-[#f06d7a]/10 px-1.5 py-0.5 text-[10px] text-[#ffb3bb] hover:bg-[#f06d7a]/22 cursor-pointer"
                @click="deleteUserTeam(t.id)"
              >
                删
              </button>
            </div>
          </div>
          <div class="flex flex-wrap gap-1">
            <span
              v-for="(sp, idx) in t.team"
              :key="`${t.id}-${idx}`"
              class="rounded px-1.5 py-0.5 text-[9.5px]"
              :class="
                sp.bloodline === '首领'
                  ? 'bg-[#e6be74]/20 text-[#f8dfa3]'
                  : 'bg-white/[0.05] text-[#b4aec0]'
              "
            >
              {{ sp.name }}{{ sp.bloodline ? `·${sp.bloodline}` : '' }}
            </span>
          </div>
        </div>
      </div>

      <div v-if="Object.keys(bloodlineOverrides).length" class="rounded-xl border border-white/10 bg-white/[0.03] p-2.5 space-y-1.5">
        <span class="block text-[10.5px] font-medium text-[#d9d3c9]">单宠血脉本地记忆</span>
        <div class="flex flex-wrap gap-1.5">
          <span
            v-for="(bl, nm) in bloodlineOverrides"
            :key="nm"
            class="inline-flex items-center gap-1 rounded-full border border-white/15 bg-white/[0.06] px-2 py-0.5 text-[10px] text-[#e6e0d4]"
          >
            <span>{{ nm }}: {{ bl === '__NON_LEADER__' ? '非首领' : bl }}</span>
            <button
              type="button"
              class="text-[#f06d7a] hover:text-white cursor-pointer"
              @click="removeBloodlineOverride(nm)"
            >
              ×
            </button>
          </span>
        </div>
      </div>
    </div>

    <!-- Tab 3: 一键开局 -->
    <div v-else-if="activeTab === 'create'" class="space-y-2.5">
      <div class="flex items-center gap-1.5">
        <input
          v-model="presetQuery"
          type="text"
          placeholder="搜索队伍名或精灵名..."
          class="flex-1 rounded-xl border border-white/15 bg-[#0e0d15] px-2.5 py-1.5 text-xs text-[#f6f1e7] placeholder-[#6f6880] outline-none focus:border-[#e6be74]"
        />
        <button
          type="button"
          class="rounded-xl border border-white/15 bg-white/[0.06] px-2.5 py-1.5 text-[11px] text-[#d9d3c9] hover:bg-white/12 cursor-pointer"
          @click="loadMetadata"
        >
          刷新
        </button>
      </div>

      <label class="block">
        <span class="mb-1 block text-[11px] text-[#9d97ac]">
          预设阵容（{{ presets.length }} 支）
        </span>
        <select
          v-model.number="selectedPresetIdx"
          class="w-full rounded-xl border border-white/15 bg-[#0e0d15] px-2.5 py-1.5 text-xs text-[#f6f1e7] outline-none focus:border-[#e6be74]"
        >
          <option v-for="p in filteredPresets" :key="p._idx" :value="p._idx">
            {{ p.name }}（{{ p.team.length }} 宠）
          </option>
        </select>
      </label>

      <div v-if="currentPreset" class="space-y-1.5">
        <span class="block text-[11px] text-[#9d97ac]">选择我方首发</span>
        <div class="flex flex-wrap gap-1.5">
          <button
            v-for="(sp, idx) in currentPreset.team"
            :key="`${sp.name}-${idx}`"
            type="button"
            class="rounded-lg border px-2 py-0.5 text-[11px] transition cursor-pointer"
            :class="
              createForm.leadIndex === idx
                ? 'border-[#e6be74]/85 bg-[#e6be74]/22 text-[#fdf4df] font-semibold'
                : 'border-white/10 bg-white/[0.04] text-[#cfc9da] hover:bg-white/10'
            "
            @click="createForm.leadIndex = idx"
          >
            {{ sp.name }}
          </button>
        </div>
      </div>

      <label class="block">
        <span class="mb-1 block text-[11px] text-[#9d97ac]">敌方首发（选填）</span>
        <input
          v-model="createForm.oppLead"
          list="overlay-sprite-names"
          type="text"
          placeholder="如：喵喵、迪莫，留空可稍后同步"
          class="w-full rounded-xl border border-white/15 bg-[#0e0d15] px-2.5 py-1.5 text-xs text-[#f6f1e7] placeholder-[#6f6880] outline-none focus:border-[#e6be74]"
        />
      </label>

      <div class="grid grid-cols-2 gap-2 pt-0.5">
        <button
          type="button"
          :disabled="busy || !currentPreset"
          class="rounded-xl border border-[#e6be74]/45 bg-[#e6be74]/18 py-1.5 font-semibold text-[#f8dfa3] transition hover:bg-[#e6be74]/28 disabled:opacity-40 cursor-pointer"
          @click="createSession(false)"
        >
          {{ busy ? '创建中...' : '创建对局' }}
        </button>
        <button
          type="button"
          :disabled="busy || !currentPreset"
          class="rounded-xl bg-[#5ad8a6] py-1.5 font-bold text-[#0c1a15] transition hover:brightness-110 disabled:opacity-40 cursor-pointer"
          @click="createSession(true)"
        >
          创建并开始
        </button>
      </div>
    </div>

    <!-- Tab 3: 校准与设置 -->
    <div v-else class="space-y-2.5">
      <label class="block">
        <span class="mb-1 block text-[11px] text-[#9d97ac]">对局编号（手动绑定）</span>
        <input
          :value="sessionId"
          type="text"
          placeholder="粘贴对局 ID 以接管已有会话"
          class="ov-font-mono w-full rounded-xl border border-white/15 bg-[#0e0d15] px-2.5 py-1.5 text-xs text-[#f6f1e7] placeholder-[#6f6880] outline-none focus:border-[#e6be74]"
          @change="$emit('update:sessionId', $event.target.value)"
        />
      </label>

      <div class="flex gap-1.5">
        <label class="flex-1">
          <span class="mb-1 block text-[11px] text-[#9d97ac]">游戏窗口标题关键词</span>
          <input
            :value="targetTitle"
            type="text"
            class="w-full rounded-xl border border-white/15 bg-[#0e0d15] px-2.5 py-1.5 text-xs text-[#f6f1e7] outline-none focus:border-[#e6be74]"
            @input="$emit('update:targetTitle', $event.target.value)"
          />
        </label>
        <button
          type="button"
          class="self-end rounded-xl border border-[#e6be74]/40 bg-[#e6be74]/16 px-3 py-1.5 text-[11px] font-semibold text-[#f8dfa3] hover:bg-[#e6be74]/26 cursor-pointer"
          @click="$emit('apply-title')"
        >
          应用
        </button>
      </div>

      <div class="flex flex-wrap gap-2 pt-1">
        <button
          type="button"
          class="rounded-xl border border-[#67d4ff]/35 bg-[#67d4ff]/15 px-3 py-1.5 text-[11px] font-medium text-[#a8e5ff] hover:bg-[#67d4ff]/25 cursor-pointer"
          @click="$emit('toggle-demo')"
        >
          {{ usingDemo ? '退出预览' : '预览示例' }}
        </button>
        <button
          type="button"
          class="rounded-xl border border-white/12 bg-white/[0.06] px-3 py-1.5 text-[11px] text-[#d9d3c9] hover:bg-white/12 cursor-pointer"
          @click="$emit('reset-positions')"
        >
          重置角标位置
        </button>
      </div>

      <p class="text-[10.5px] leading-relaxed text-[#9d97ac]">
        拖动各角标与顶部胜率条对齐游戏按钮，位置将按当前画面比例自动保存。
      </p>
      <p class="ov-font-mono text-[10px] text-[#7d778c] break-all">
        当前比例：<span class="font-semibold text-[#e6be74]">{{ aspectKey }}</span>
        <span v-if="configPath"> · {{ configPath }}</span>
      </p>
    </div>

    <!-- 底部状态/错误提示 -->
    <p
      v-if="localErr || lastError"
      class="mt-2.5 rounded-lg border border-[#f06d7a]/35 bg-[#f06d7a]/12 px-2.5 py-1.5 text-[11px] text-[#ffb3bb]"
    >
      {{ localErr || lastError }}
    </p>
    <p
      v-else-if="localMsg"
      class="mt-2.5 rounded-lg border border-[#5ad8a6]/30 bg-[#5ad8a6]/10 px-2.5 py-1.5 text-[11px] text-[#9cf2ce]"
    >
      {{ localMsg }}
    </p>
  </div>
</template>
