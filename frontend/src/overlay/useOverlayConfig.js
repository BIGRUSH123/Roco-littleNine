import { computed, onMounted, onUnmounted, reactive, ref, watch } from 'vue'

const STORAGE_KEY = 'roco_overlay_config_v2'

export const DEFAULT_SLOTS = [
  { slot: 0, keyLabel: '1', rx: 63.5, ry: 81.5 },
  { slot: 1, keyLabel: '2', rx: 71.5, ry: 81.5 },
  { slot: 2, keyLabel: '3', rx: 79.5, ry: 81.5 },
  { slot: 3, keyLabel: '4', rx: 87.5, ry: 81.5 },
]

export const DEFAULT_EXTRA_SLOTS = [
  { key: 'gather', label: '聚能', rx: 14.0, ry: 88.0 },
  { key: 'item', label: '道具', rx: 24.0, ry: 88.0 },
  { key: 'switch', label: '换宠', rx: 34.0, ry: 88.0 },
]

export const DEFAULT_HUD_POS = { rx: 50.0, ry: 5.5 }

const KNOWN_ASPECTS = [
  { key: '16:9', ratio: 16 / 9 },
  { key: '16:10', ratio: 16 / 10 },
  { key: '21:9', ratio: 21 / 9 },
  { key: '32:9', ratio: 32 / 9 },
  { key: '4:3', ratio: 4 / 3 },
  { key: '3:2', ratio: 3 / 2 },
]

export function detectAspectKey(width = window.innerWidth, height = window.innerHeight) {
  if (!width || !height) return '16:9'
  const ratio = width / height
  for (const item of KNOWN_ASPECTS) {
    if (Math.abs(ratio - item.ratio) <= 0.06) {
      return item.key
    }
  }
  return `${ratio.toFixed(2)}:1`
}

function makeDefaultLayout() {
  return {
    slots: DEFAULT_SLOTS.map((s) => ({ ...s })),
    extraSlots: DEFAULT_EXTRA_SLOTS.map((s) => ({ ...s })),
    hudPos: { ...DEFAULT_HUD_POS },
  }
}

function normalizeLayout(raw) {
  const slots =
    Array.isArray(raw?.slots) && raw.slots.length === 4
      ? raw.slots.map((item, idx) => ({
          slot: idx,
          keyLabel: String(idx + 1),
          rx: Number(item.rx ?? DEFAULT_SLOTS[idx].rx),
          ry: Number(item.ry ?? DEFAULT_SLOTS[idx].ry),
        }))
      : DEFAULT_SLOTS.map((s) => ({ ...s }))

  const rawExtras = Array.isArray(raw?.extraSlots) ? raw.extraSlots : []
  const extraMap = new Map(rawExtras.map((item) => [item?.key, item]))
  const extraSlots = DEFAULT_EXTRA_SLOTS.map((def) => {
    const saved = extraMap.get(def.key)
    return {
      key: def.key,
      label: def.label,
      rx: Number(saved?.rx ?? def.rx),
      ry: Number(saved?.ry ?? def.ry),
    }
  })

  const hudPos = {
    rx: Number(raw?.hudPos?.rx ?? DEFAULT_HUD_POS.rx),
    ry: Number(raw?.hudPos?.ry ?? DEFAULT_HUD_POS.ry),
  }
  return { slots, extraSlots, hudPos }
}

function isTauriRuntime() {
  return typeof window !== 'undefined' && '__TAURI_INTERNALS__' in window
}

export function useOverlayConfig() {
  const isTauri = isTauriRuntime()
  const aspectKey = ref(detectAspectKey())
  const configPath = ref('')
  const hydrated = ref(false)
  let resolveReady = null
  const ready = new Promise((resolve) => {
    resolveReady = resolve
  })

  const state = reactive({
    apiBase: isTauri ? 'http://127.0.0.1:8000' : '',
    sessionId: '',
    targetTitle: '洛克王国',
    pollMs: 350,
    layouts: {
      [aspectKey.value]: makeDefaultLayout(),
    },
  })

  function ensureLayout(key) {
    if (!state.layouts[key]) {
      const seed = state.layouts['16:9']
        ? normalizeLayout(state.layouts['16:9'])
        : makeDefaultLayout()
      state.layouts[key] = seed
    }
    return state.layouts[key]
  }

  const activeLayout = computed(() => ensureLayout(aspectKey.value))

  const config = reactive({
    get apiBase() {
      return state.apiBase
    },
    set apiBase(v) {
      state.apiBase = v
    },
    get sessionId() {
      return state.sessionId
    },
    set sessionId(v) {
      state.sessionId = v
    },
    get targetTitle() {
      return state.targetTitle
    },
    set targetTitle(v) {
      state.targetTitle = v
    },
    get pollMs() {
      return state.pollMs
    },
    set pollMs(v) {
      state.pollMs = v
    },
    get slots() {
      return activeLayout.value.slots
    },
    get extraSlots() {
      return activeLayout.value.extraSlots
    },
    get hudPos() {
      return activeLayout.value.hudPos
    },
  })

  function serializeState() {
    const layouts = {}
    for (const [k, v] of Object.entries(state.layouts)) {
      layouts[k] = normalizeLayout(v)
    }
    return {
      apiBase: state.apiBase,
      sessionId: state.sessionId,
      targetTitle: state.targetTitle,
      pollMs: Number(state.pollMs) || 800,
      layouts,
    }
  }

  let saveTimer = null
  function schedulePersist() {
    if (!hydrated.value) return
    if (saveTimer) clearTimeout(saveTimer)
    saveTimer = window.setTimeout(async () => {
      const payload = serializeState()
      if (isTauri) {
        try {
          const { invoke } = await import('@tauri-apps/api/core')
          await invoke('save_overlay_config', { config: payload })
        } catch {
          // ignore write error
        }
      } else {
        try {
          localStorage.setItem(STORAGE_KEY, JSON.stringify(payload))
        } catch {
          // ignore quota error
        }
      }
    }, 250)
  }

  watch(state, schedulePersist, { deep: true })

  function applyLoadedData(data) {
    if (!data || typeof data !== 'object') return
    if (typeof data.apiBase === 'string') state.apiBase = data.apiBase
    if (typeof data.sessionId === 'string') state.sessionId = data.sessionId
    if (typeof data.targetTitle === 'string' && data.targetTitle.trim()) {
      state.targetTitle = data.targetTitle
    }
    if (Number.isFinite(Number(data.pollMs))) state.pollMs = Number(data.pollMs)
    if (data.layouts && typeof data.layouts === 'object') {
      const nextLayouts = {}
      for (const [k, v] of Object.entries(data.layouts)) {
        nextLayouts[k] = normalizeLayout(v)
      }
      state.layouts = nextLayouts
    }
    ensureLayout(aspectKey.value)
  }

  function onResize() {
    const nextKey = detectAspectKey()
    if (nextKey !== aspectKey.value) {
      aspectKey.value = nextKey
      ensureLayout(nextKey)
    }
  }

  onMounted(async () => {
    window.addEventListener('resize', onResize)
    if (isTauri) {
      try {
        const { invoke } = await import('@tauri-apps/api/core')
        const [loaded, path] = await Promise.all([
          invoke('load_overlay_config'),
          invoke('get_overlay_config_path'),
        ])
        applyLoadedData(loaded)
        configPath.value = path || ''
      } catch {
        ensureLayout(aspectKey.value)
      }
    } else {
      try {
        const raw = localStorage.getItem(STORAGE_KEY)
        if (raw) applyLoadedData(JSON.parse(raw))
      } catch {
        ensureLayout(aspectKey.value)
      }
    }
    hydrated.value = true
    resolveReady?.()
  })

  onUnmounted(() => {
    window.removeEventListener('resize', onResize)
    if (saveTimer) clearTimeout(saveTimer)
  })

  function updateSlotPosition(slotIndex, rx, ry) {
    const target = activeLayout.value.slots[slotIndex]
    if (!target) return
    target.rx = Math.min(98, Math.max(2, Number(rx.toFixed(2))))
    target.ry = Math.min(98, Math.max(2, Number(ry.toFixed(2))))
  }

  function updateExtraSlotPosition(actionKey, rx, ry) {
    const target = activeLayout.value.extraSlots.find((item) => item.key === actionKey)
    if (!target) return
    target.rx = Math.min(98, Math.max(2, Number(rx.toFixed(2))))
    target.ry = Math.min(98, Math.max(2, Number(ry.toFixed(2))))
  }

  function updateHudPosition(rx, ry) {
    activeLayout.value.hudPos.rx = Math.min(95, Math.max(5, Number(rx.toFixed(2))))
    activeLayout.value.hudPos.ry = Math.min(95, Math.max(5, Number(ry.toFixed(2))))
  }

  function resetPositions() {
    state.layouts[aspectKey.value] = makeDefaultLayout()
  }

  return {
    config,
    aspectKey,
    configPath,
    isTauri,
    hydrated,
    ready,
    updateSlotPosition,
    updateExtraSlotPosition,
    updateHudPosition,
    resetPositions,
  }
}
