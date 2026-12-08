<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, reactive, ref, shallowReactive, shallowRef, toRaw, watch } from 'vue'
import { ApiError } from '../api/client'
import { PROVIDER_META } from '../components/chat/providerMeta'
import OpusIcon from '../components/ui/OpusIcon.vue'
import { desktopPlatform } from '../desktop/platform'
import OrchExecutionReceipt from '../components/universe/OrchExecutionReceipt.vue'
import WorkerQuestionForm from '../components/universe/WorkerQuestionForm.vue'
import { cancelRun, decideGate, getRun, listRuns, retryRun, retryTask, type GateDecision, type OrchRun, type OrchRunDetail } from '../services/orch'
import { PROMPT_VISUAL_REPLAY_MS, sessionKey, useFleetStore } from '../stores/fleet'
import type { AdapterProvider, ChatMessage } from '../types/fleet'
import { getDebrisArcPillRect, hitDebrisArc, type ArcGeometry } from '../components/universe/nebulaArc'
import {
  RUN_WINDOW,
  SESSION_WINDOW,
  advanceTracerBullet,
  buildLiveFleetUniverse,
  bulletEase,
  collectCompletedReplySessions,
  collectFocusableBodies,
  createPromptBullet,
  createRelayBullet,
  createReplyBullet,
  createReplyTurnTracker,
  createTracerBullet,
  extractAssistantTurnKey,
  getMoonPosition,
  getPlanetPosition,
  getProviderColor,
  getRunOrbitRadius,
  hasPendingGate,
  hasRetryableTasks,
  isActiveRun,
  isRetryableTask,
  parabolaPoint,
  planRunDetailRefresh,
  projectOrchRun,
  projectRunPlanets,
  resetReplyTurnTracker,
  resolveBulletTarget,
  selectVisibleRuns,
  selectVisibleSessions,
  sessionActivityAt,
  shortestAngleDelta,
  syncEqualSpacing,
  syncOrbitRanks,
  type ClientBeacon,
  type CoreHub,
  type FireBulletOptions,
  type OrchRunProjection,
  type TracerBullet,
  type UniverseBodyTarget,
  type UniversePlanet,
  type UniverseRipple,
  type UniverseSpark,
  type UniverseStar,
} from '../components/universe/universeModel'
import {
  readStudioloPalette,
  renderUniverseFrame,
  stepPlanetTitleVisibility,
  type CameraState,
  type PointerFieldState,
  type RenderSelection,
  type UniversePalette,
} from '../components/universe/universeCanvasRenderer'

const props = defineProps<{
  mobile?: boolean
  reducedMotion?: boolean
}>()

const emit = defineEmits<{
  navigate: [page: string]
  action: [message: string]
}>()

const fleet = useFleetStore()

const motionPaused = ref(Boolean(props.reducedMotion))
const popoverOpen = ref(false)
const historyOpen = ref(false)
const panelOpen = computed(() => popoverOpen.value || historyOpen.value)
const draftMessage = ref('')
const hoveringEntity = ref(false)
const activeCameraId = ref<'overview' | string>('overview')

const viewportEl = ref<HTMLElement | null>(null)
const canvasEl = ref<HTMLCanvasElement | null>(null)
const popoverEl = ref<HTMLElement | null>(null)
const msgInputEl = ref<HTMLInputElement | null>(null)
const sendErrorEl = ref<HTMLElement | null>(null)
const gateHudBtnEl = ref<HTMLButtonElement | null>(null)

let lastFocusTrigger: HTMLElement | null = null
let lastFocusTriggerKind: 'gate-hud' | 'canvas' | 'other' | null = null

const stars = ref<UniverseStar[]>([])
const planets = ref<UniversePlanet[]>([])
const listedRuns = shallowRef<OrchRun[]>([])
const activityClock = ref(0)
let expiryTimer: number | undefined
const runDetails = shallowReactive(new Map<string, OrchRunDetail>())
const runDetailReads = new Map<string, { signal: AbortSignal; promise: Promise<OrchRunDetail> }>()
const loadingRunDetails = new Map<string, AbortController>()
const failedRunDetails = reactive(new Set<string>())
const decidingGates = reactive(new Set<string>())
const submittedGates = reactive(new Set<string>())
type SessionGateFeedback =
  | { status: 'submitting'; decision: 'approve' | 'deny' }
  | { status: 'timeout'; message: string }
  | { status: 'error'; message: string }
const SESSION_GATE_CONFIRM_TIMEOUT_MS = 15_000
const sessionGateStates = reactive(new Map<string, SessionGateFeedback>())
const sessionGateTimers = new Map<string, number>()
type SessionSendFeedback =
  | {
      status: 'pending'
      text: string
      requestId?: string
      baselineMsgIds: Set<string>
      baselineRunningId?: string
    }
  | {
      status: 'failed'
      text: string
      requestId?: string
      message: string
    }
const SESSION_SEND_CONFIRM_TIMEOUT_MS = 20_000
const sessionSendStates = reactive(new Map<string, SessionSendFeedback>())
const sessionSendTimers = new Map<string, number>()
const replyTurnTracker = createReplyTurnTracker()
const lastPromptSentAt = new Map<string, number>()
const planetTitleVisibility = new Map<string, number>()
const highlightedTaskKey = ref('')
let highlightTaskTimer: number | undefined
const confirmingCancelRunId = ref('')
const cancelingRuns = reactive(new Set<string>())
const cancelRunErrors = reactive(new Map<string, string>())
const retryingRuns = reactive(new Set<string>())
const retryingTasks = reactive(new Set<string>())
const retryRunErrors = reactive(new Map<string, string>())
const openingSession = ref(false)
let runPoll: number | undefined
let runRead: AbortController | undefined
let releaseSessionOpen: (() => void) | undefined
let mounted = false

const orchStatusLabels: Record<string, string> = {
  queued: '排队中', running: '运行中', succeeded: '成功', failed: '失败', canceled: '已取消',
  pending: '待处理', ready: '就绪', dispatched: '运行中', skipped: '已跳过',
}
const historyFilters = [
  { id: 'all', label: '全部' },
  { id: 'succeeded', label: '成功' },
  { id: 'failed', label: '失败' },
  { id: 'canceled', label: '取消' },
] as const
const historyFilter = ref<(typeof historyFilters)[number]['id']>('all')
const expandedHistoryRunId = ref('')
let historyAnchor: { x: number; y: number } | null = null
const relativeTime = new Intl.RelativeTimeFormat('zh-CN', { numeric: 'auto' })

const client = ref<ClientBeacon>({
  id: 'client-beacon', name: 'Client', x: -405, y: 140, r: 14.5,
  pulse: 0, recoilX: 0, recoilY: 0, muzzleFlash: 0, hoverScale: 1,
})
const core = ref<CoreHub>({
  id: 'studiolo-core', name: 'Core', x: -308, y: 76, r: 16, online: true,
  pulse: 0, recoilX: 0, recoilY: 0, muzzleFlash: 0, hoverScale: 1,
})
const bullets: TracerBullet[] = []
type PromptTracer = { sessionKey: string; requestId: string; expiresAt: number; returnAfterImpact?: boolean }
const promptTracers = new WeakMap<TracerBullet, PromptTracer>()
const PROMPT_TRACER_HOLD_PROGRESS = 0.72
const ripples: UniverseRipple[] = []
const sparks: UniverseSpark[] = []

// 仅 DEV 构建存在，生产构建里必须被 tree-shake 掉
if (import.meta.env.DEV) {
  ;(window as any).__uniDebug = {
    sends: 0,
    sendEntered: 0,
    sendRejected: [] as string[],
    fireEntered: 0,
    fireSkipped: [] as string[],
    pushes: 0,
    bulletsNow: 0,
    firstAdvance: [] as [number, number][],
  }
}

const selectedType = ref<RenderSelection['type']>('planet')
const selectedId = ref('')
const selectedParentId = ref<string | null>(null)
const uiTick = ref(0)

let hoveredRef: RenderSelection | null = null
const hoveredFailedPlanetId = ref('')
const sendErrorTooltipStyle = ref<{ left: string; top: string; transform: string }>({
  left: '0px',
  top: '0px',
  transform: 'translate(-50%, -100%)',
})
let arcHoverProgress = 0
/** 选中锁焦动效进度（0 -> 1） */
let selectionAnim = 1
/** 浮窗展开瞬间锁定的外展方向，避免慢速公转跨过中轴线时卡片突然左右跳边 */
let popoverPreferLeft = false

const popoverStyle = ref<{ left: string; top: string }>({ left: '0px', top: '0px' })

const cam: CameraState = { x: -42, y: 2, zoom: 1.0 }
const targetCam: CameraState = { x: -42, y: 2, zoom: 1.0 }

let palette: UniversePalette = readStudioloPalette()
const isDarkPalette = ref(Boolean(palette.isDark))
const providerColor = (provider: UniversePlanet['provider']) => getProviderColor(provider, isDarkPalette.value)
let viewW = 900
let viewH = 600
let dpr = 1
let rafId = 0
let lastTs = 0
let clock = 0
let gatePingTimer = 0
let themeObserver: MutationObserver | null = null
let resizeObserver: ResizeObserver | null = null

let dragging = false
let dragMoved = false
let dsX = 0
let dsY = 0
let csX = 0
let csY = 0

/** 多点触控指针表，用于手机端双指捏合缩放 */
const activePointers = new Map<number, { x: number; y: number }>()
let pinching = false
let pinchStartDist = 0
let pinchStartZoom = 1
let pinchWorldAnchor = { x: 0, y: 0 }

const pointerField: PointerFieldState = { x: 0, y: 0, strength: 0 }
let rawPointerX = 0
let rawPointerY = 0
let pointerInside = false

const hasNodes = computed(() => fleet.nodes.length >= 1)
const orchRuns = computed(() => listedRuns.value.map(run => {
  const detail = runDetails.get(run.id)
  if (!detail) return projectOrchRun(run)
  if (Date.parse(detail.run.updatedAt) >= Date.parse(run.updatedAt)) return projectOrchRun(detail.run, detail)
  if (detail.run.status === run.status) return projectOrchRun(run, detail)
  // A list row can observe completion before we receive a terminal detail. Keep the known node.
  return { ...projectOrchRun(run), nodeId: projectOrchRun(detail.run, detail).nodeId }
}))
const sessionEntries = computed(() => Object.entries(fleet.sessionsByKey).map(([key, session]) => ({
  key, session, activityAt: sessionActivityAt(session, fleet.messagesBySession[key]),
})))
const activityTime = computed(() => {
  void activityClock.value
  void sessionEntries.value
  void orchRuns.value
  return Date.now()
})
const sessionTiers = computed(() => {
  const nodeIds = new Set(fleet.nodes.map(node => node.id))
  const eligible = sessionEntries.value.filter(({ session }) => nodeIds.has(session.nodeId))
  const tiers = selectVisibleSessions(eligible, activityTime.value)
  return { ...tiers, archivedCount: tiers.archivedCount + sessionEntries.value.length - eligible.length }
})
const visibleRuns = computed(() => selectVisibleRuns(orchRuns.value, activityTime.value))

function scheduleActivityExpiry() {
  window.clearTimeout(expiryTimer)
  const now = activityTime.value
  let next = Math.min(...visibleRuns.value
    .filter(run => !isActiveRun(run) && !hasPendingGate(run))
    .map(run => run.activityAt + RUN_WINDOW))
  // Sessions within 24h can expire into archived once the 24h window passes.
  for (const { activityAt } of sessionEntries.value) {
    if (activityAt > now) next = Math.min(next, activityAt)
    else if (activityAt > now - SESSION_WINDOW) next = Math.min(next, activityAt + SESSION_WINDOW)
  }
  // A clock ahead of this client can make a completion temporarily ineligible.
  for (const run of orchRuns.value) {
    if (!isActiveRun(run) && !hasPendingGate(run) && run.activityAt > now) next = Math.min(next, run.activityAt)
  }
  if (Number.isFinite(next)) {
    const delay = Math.max(0, Math.min(next - Date.now(), 2_147_483_647))
    expiryTimer = window.setTimeout(() => { activityClock.value++ }, delay)
  }
}

const debrisArc = computed<ArcGeometry>(() => {
  const count = sessionTiers.value.archivedCount
    + orchRuns.value.length - (hasNodes.value ? visibleRuns.value.length : 0)
  let outerReach = 0
  for (const star of stars.value) {
    const outerOrbit = planets.value.some(p => p.starId === star.id && p.kind === 'run')
      ? getRunOrbitRadius(star)
      : Math.max(0, ...star.agentOrbits.map(orbit => orbit.targetR))
    const reach = stars.value.length === 1 ? outerOrbit : Math.hypot(star.x, star.y) + outerOrbit * 0.65
    outerReach = Math.max(outerReach, reach)
  }
  const radius = Math.max(outerReach + 96, 340)
  const arcLength = count < 50 ? 390 : count < 200 ? 520 : 660
  const width = count < 50 ? 108 : count < 200 ? 124 : 138
  const span = Math.min(arcLength / radius, Math.PI * 0.92)
  const startAngle = -span / 2
  return { cx: 0, cy: 0, radius, width, startAngle, endAngle: span / 2, count, hover: 0 }
})

function bumpUi() {
  uiTick.value++
}

function computeOverviewCamera(): CameraState {
  const padX = props.mobile ? 36 : 92
  const padY = props.mobile ? 180 : 96
  const fitX = (viewW - padX) / 800
  const fitY = (viewH - padY) / 435
  const minZ = props.mobile ? 0.42 : 0.58
  const zoom = Math.max(minZ, Math.min(1.32, Math.min(fitX, fitY)))
  if (stars.value.length === 1) {
    return { x: stars.value[0].x, y: stars.value[0].y, zoom }
  }
  // 手机端底部有悬浮 TabBar，略微下移世界中心让星系落在上方可视区正中
  return { x: -42, y: props.mobile ? 32 : 2, zoom }
}

function syncCameraIfPaused() {
  if (!motionPaused.value) return
  cam.x = targetCam.x
  cam.y = targetCam.y
  cam.zoom = targetCam.zoom
}

function adjustCameraZoom(factor: number) {
  const minZ = props.mobile ? 0.4 : 0.52
  targetCam.zoom = Math.max(minZ, Math.min(3.5, targetCam.zoom * factor))
  syncCameraIfPaused()
}

function focusCamera(mode: 'overview' | string, immediate = false) {
  activeCameraId.value = mode
  if (mode === 'overview') {
    const ov = computeOverviewCamera()
    targetCam.x = ov.x
    targetCam.y = ov.y
    targetCam.zoom = ov.zoom
  } else {
    const s = stars.value.find(item => item.id === mode)
    if (s) {
      targetCam.x = s.x
      targetCam.y = s.y
      targetCam.zoom = 1.68
    }
  }
  if (immediate || motionPaused.value) {
    cam.x = targetCam.x
    cam.y = targetCam.y
    cam.zoom = targetCam.zoom
  }
}

function loadUniverseData(resetCamera = false, immediateCam = false) {
  const { full, anchor } = sessionTiers.value
  const sessions = Object.fromEntries(full.map(({ key, session }) => [key, session]))
  const anchorSessions = Object.fromEntries(anchor.map(({ key, session }) => [key, session]))
  const data = buildLiveFleetUniverse(
    fleet.nodes, sessions, fleet.messagesBySession,
    fleet.runningBySession, fleet.pendingApprovalsList, visibleRuns.value, anchorSessions,
  )
  const keepSelection = !resetCamera || data.stars.length === stars.value.length
  const selectedPlanetId = selectedType.value === 'moon' ? selectedParentId.value : selectedId.value
  const selectionExists = selectedType.value === 'planet' || selectedType.value === 'moon'
    ? data.planets.some(planet => planet.id === selectedPlanetId
      && (selectedType.value !== 'moon' || planet.moons.some(moon => moon.id === selectedId.value)))
    : selectedType.value !== 'star' || data.stars.some(star => star.id === selectedId.value)
  const keepPopover = keepSelection && selectionExists && popoverOpen.value
  stars.value = data.stars
  planets.value = data.planets
  if (resetCamera) {
    client.value = data.client
    core.value = data.core
    bullets.length = 0
    ripples.length = 0
    sparks.length = 0
  } else {
    const planetIds = new Set(data.planets.map(planet => planet.id))
    for (let i = bullets.length - 1; i >= 0; i--) {
      const targetId = bullets[i].toPlanetId ?? bullets[i].relay?.toPlanetId
      if (targetId && !planetIds.has(targetId)) bullets.splice(i, 1)
    }
  }
  if (!keepPopover) {
    const focusInsidePopover = Boolean(popoverEl.value && document.activeElement && popoverEl.value.contains(document.activeElement))
    selectedType.value = data.planets.length ? 'planet' : 'star'
    selectedId.value = data.planets[0]?.id ?? data.stars[0]?.id ?? ''
    selectedParentId.value = null
    closePopover(focusInsidePopover)
    if (resetCamera && !historyOpen.value) focusCamera('overview', immediateCam)
  }
  bumpUi()
}

function updateRunPlanets() {
  const previous = new Map(planets.value.filter(planet => planet.kind === 'run').map(planet => [planet.id, planet]))
  const newPlanets: UniversePlanet[] = []
  const newMoons: UniversePlanet['moons'] = []
  const nextRuns = projectRunPlanets(stars.value, visibleRuns.value).map(next => {
    const current = previous.get(next.id)
    if (!current || current.starId !== next.starId || current.provider !== next.provider) {
      newPlanets.push(next)
      newMoons.push(...next.moons)
      return next
    }

    const moons = new Map(current.moons.map(moon => [moon.id, moon]))
    current.moons = next.moons.map(moon => {
      const existing = moons.get(moon.id)
      if (existing) return Object.assign(existing, { role: moon.role, status: moon.status, targetR: moon.targetR })
      newMoons.push(moon)
      return moon
    })
    return Object.assign(current, { name: next.name, title: next.title, status: next.status, gate: next.gate, gates: next.gates })
  })
  planets.value = planets.value.filter(planet => planet.kind !== 'run').concat(nextRuns)
  const runId = selectedType.value === 'moon' ? selectedParentId.value : selectedId.value
  if (runId && previous.has(runId)) {
    const run = nextRuns.find(planet => planet.id === runId)
    if (!run) {
      closePopover()
      selectedType.value = 'star'
      selectedId.value = previous.get(runId)?.starId ?? ''
      selectedParentId.value = null
    } else if (selectedType.value === 'moon' && !run.moons.some(moon => moon.id === selectedId.value)) {
      selectedType.value = 'planet'
      selectedId.value = run.id
      selectedParentId.value = null
    }
  }
  syncEqualSpacing(stars.value, planets.value)
  for (const planet of newPlanets) planet.angle = planet.targetAngle
  for (const moon of newMoons) moon.angle = moon.targetAngle
  bumpUi()
}

function applyRunSnapshots(runs: OrchRun[]) {
  listedRuns.value = runs
  const listedIds = new Set(runs.map(run => run.id))
  for (const id of runDetails.keys()) if (!listedIds.has(id)) runDetails.delete(id)
  for (const id of failedRunDetails) if (!listedIds.has(id)) failedRunDetails.delete(id)
}

function saveRunDetail(detail: OrchRunDetail) {
  const { id, updatedAt } = detail.run
  if (!listedRuns.value.some(run => run.id === id)) return
  const previous = runDetails.get(id)
  if (previous && Date.parse(previous.run.updatedAt) > Date.parse(updatedAt)) return
  runDetails.set(id, detail)
  failedRunDetails.delete(id)
}

function readRunDetail(id: string, signal: AbortSignal) {
  const existing = runDetailReads.get(id)
  if (existing && !existing.signal.aborted) return existing
  const read = { signal, promise: getRun(id, signal) }
  runDetailReads.set(id, read)
  return read
}

async function loadRunDetail(run: OrchRunProjection) {
  const { id } = run
  const route = fleet.coreWorkspaceRoute
  if (!route || runHasDetails(run) || loadingRunDetails.has(id)) return

  const request = new AbortController()
  loadingRunDetails.set(id, request)
  failedRunDetails.delete(id)
  const read = readRunDetail(id, request.signal)
  const isCurrent = () => !request.signal.aborted && fleet.coreWorkspaceRoute === route
  try {
    const detail = await read.promise
    if (isCurrent()) saveRunDetail(detail)
  } catch {
    if (isCurrent()) failedRunDetails.add(id)
  } finally {
    if (loadingRunDetails.get(id) === request) loadingRunDetails.delete(id)
    if (read.signal === request.signal && runDetailReads.get(id) === read) runDetailReads.delete(id)
  }
}

function stopLoadingRunDetails() {
  for (const request of loadingRunDetails.values()) request.abort()
  loadingRunDetails.clear()
  failedRunDetails.clear()
}

const RUN_DETAIL_SCAN_CONCURRENCY = 4

async function fetchRunDetailsBatch(
  runIds: string[],
  signal: AbortSignal,
  isCurrent: () => boolean,
  concurrency = runIds.length,
) {
  if (!runIds.length) return
  let cursor = 0
  const workers = Array.from({ length: Math.min(concurrency, runIds.length) }, async () => {
    while (cursor < runIds.length && isCurrent()) {
      const id = runIds[cursor++]
      const read = readRunDetail(id, signal)
      try {
        const detail = await read.promise
        if (isCurrent()) saveRunDetail(detail)
      } catch {
        // Retain the last server snapshot; the next poll retries transient failures.
      } finally {
        if (read.signal === signal && runDetailReads.get(id) === read) runDetailReads.delete(id)
      }
    }
  })
  await Promise.all(workers)
}

async function refreshRuns(priorityId?: string) {
  const route = fleet.coreWorkspaceRoute
  if (!route || document.hidden || runPoll === undefined) return
  if (runRead) {
    if (priorityId === undefined) return
    runRead.abort()
  }

  const request = new AbortController()
  runRead = request
  const isCurrent = () => !request.signal.aborted && fleet.coreWorkspaceRoute === route
  try {
    const runs = await listRuns(50, request.signal)
    if (!isCurrent()) return

    applyRunSnapshots(runs)
    const { immediate, background } = planRunDetailRefresh(
      runs,
      orchRuns.value,
      visibleRuns.value,
      runDetails,
      { priorityId, selectedId: expandedHistoryRun.value?.id ?? popoverRun.value?.id },
    )
    await fetchRunDetailsBatch(immediate, request.signal, isCurrent)
    if (!isCurrent()) return
    await fetchRunDetailsBatch(background, request.signal, isCurrent, RUN_DETAIL_SCAN_CONCURRENCY)
  } catch {
    // Retain the last server snapshot while Core is unavailable. The next poll retries.
  } finally {
    for (const [id, read] of runDetailReads) {
      if (read.signal === request.signal) runDetailReads.delete(id)
    }
    if (runRead === request) runRead = undefined
  }
}

function stopRunPolling() {
  window.clearInterval(runPoll)
  runPoll = undefined
  runRead?.abort()
  runRead = undefined
}

function syncRunPolling() {
  stopRunPolling()
  if (document.hidden || !fleet.coreWorkspaceRoute) return
  runPoll = window.setInterval(() => { void refreshRuns() }, 5000)
  void refreshRuns()
}

watch(() => props.reducedMotion, value => {
  motionPaused.value = Boolean(value)
})

watch(() => fleet.nodes.slice(), (nodes, previous) => {
  if (nodes.length !== previous.length || nodes.some((node, i) =>
    node.id !== previous[i].id || node.platform !== previous[i].platform
    || node.adapters.length !== previous[i].adapters.length
    || node.adapters.some((adapter, idx) =>
      adapter.provider !== previous[i].adapters[idx]?.provider
      || adapter.status !== previous[i].adapters[idx]?.status),
  )) {
    loadUniverseData(true)
    return
  }
  for (const [i, star] of stars.value.entries()) {
    star.online = nodes[i].status === 'online'
    star.name = star.fullName = nodes[i].name
  }
})
watch(() => fleet.pendingApprovalsList.slice(), approvals => {
  const activeIds = new Set(approvals.map(item => item.callId))
  for (const callId of [...sessionGateStates.keys()]) {
    if (!activeIds.has(callId)) clearSessionGateState(callId)
  }
  loadUniverseData()
})
watch(sessionTiers, (tiers, previous) => {
  const changed = (['full', 'anchor'] as const).some(tier => {
    const keys = new Set(previous[tier].map(entry => entry.key))
    return tiers[tier].length !== keys.size || tiers[tier].some(entry => !keys.has(entry.key))
  })
  if (changed) {
    loadUniverseData()
    return
  }
  for (const planet of planets.value) {
    if (!planet.realSessionKey) continue
    const session = fleet.sessionsByKey[planet.realSessionKey]
    if (session) planet.title = session.title?.trim() || session.sessionId
  }
})

function seedReplyTurnTracker() {
  collectCompletedReplySessions(replyTurnTracker, fleet.runningBySession, fleet.messagesBySession, { seedOnly: true })
}

seedReplyTurnTracker()

watch(
  () => {
    const keys = new Set([
      ...Object.keys(fleet.runningBySession),
      ...Object.keys(fleet.messagesBySession),
    ])
    const snapshot: Array<readonly [string, string | undefined, string | undefined, boolean, boolean, boolean, number | undefined]> = []
    for (const key of keys) {
      const msgs = fleet.messagesBySession[key]
      let lastAssistant: ChatMessage | undefined
      if (msgs) {
        for (let i = msgs.length - 1; i >= 0; i--) {
          if (msgs[i].role === 'assistant') {
            lastAssistant = msgs[i]
            break
          }
        }
      }
      snapshot.push([
        key,
        fleet.runningBySession[key],
        lastAssistant?.runId ?? lastAssistant?.requestId,
        Boolean(lastAssistant?.streaming),
        Boolean(lastAssistant?.error),
        Boolean(lastAssistant?.interrupted),
        lastAssistant?.createdAt,
      ])
    }
    return snapshot
  },
  () => {
    if (!mounted || fleet.wsState !== 'online') {
      seedReplyTurnTracker()
      return
    }
    const now = Date.now()
    const completedTurns = collectCompletedReplySessions(
      replyTurnTracker,
      fleet.runningBySession,
      fleet.messagesBySession,
      { now, lastPromptSentAt },
    )
    if (!completedTurns.length || motionPaused.value || document.hidden) return
    for (const { sessionKey: sKey, turnKey } of completedTurns) {
      if (!fleet.sessionsByKey[sKey]) continue
      const planet = planets.value.find(p => p.kind !== 'run' && p.realSessionKey === sKey)
      if (!planet) continue
      const nodeOnline = fleet.nodes.find(n => n.id === planet.starId)?.status === 'online'
      if (!nodeOnline) continue
      const requestId = [...(fleet.messagesBySession[sKey] ?? [])].reverse().find(m => m.role === 'assistant'
        && (extractAssistantTurnKey(m) === turnKey
          || (m.requestId && `run:${m.requestId}` === turnKey)))?.requestId
      if (fleet.promptVisualEvents.some(e => e.sessionKey === sKey && e.completion?.turnKey === turnKey)) continue
      fireOrScheduleReply(planet, requestId)
    }
  },
)
watch(visibleRuns, updateRunPlanets)
watch([sessionTiers, visibleRuns], scheduleActivityExpiry)
watch(orchRuns, runs => {
  const pendingIds = new Set(runs.flatMap(run => run.pendingGates?.map(gate => gate.id) ?? []))
  for (const id of submittedGates) if (!pendingIds.has(id)) submittedGates.delete(id)
  const activeRunIds = new Set(runs.filter(isActiveRun).map(run => run.id))
  if (confirmingCancelRunId.value && !activeRunIds.has(confirmingCancelRunId.value)) {
    confirmingCancelRunId.value = ''
  }
  for (const id of [...cancelRunErrors.keys()]) {
    if (!activeRunIds.has(id)) cancelRunErrors.delete(id)
  }
  const runIds = new Set(runs.map(run => run.id))
  for (const id of [...retryRunErrors.keys()]) {
    if (!runIds.has(id)) retryRunErrors.delete(id)
  }
})

watch(() => ({ ...fleet.runningBySession }), (running, previous) => {
  for (const planet of planets.value) {
    if (planet.kind === 'run' || !planet.realSessionKey) continue
    const key = planet.realSessionKey
    if (planet.gate?.state === 'open' || Boolean(running[key]) === Boolean(previous[key])) continue
    planet.status = running[key] ? 'running' : 'idle'
  }
})

const activePlanet = computed<UniversePlanet | undefined>(() => {
  void uiTick.value
  if (selectedType.value === 'planet') return planets.value.find(p => p.id === selectedId.value)
  if (selectedType.value === 'moon') return planets.value.find(p => p.id === selectedParentId.value)
  return planets.value.find(p => p.starId === selectedId.value) ?? planets.value[0]
})

const activeRun = computed(() => {
  if (activePlanet.value?.kind !== 'run') return undefined
  return orchRuns.value.find(run => `run:${run.id}` === activePlanet.value?.id)
})

const popoverRun = computed(() => popoverOpen.value && (selectedType.value === 'planet' || selectedType.value === 'moon')
  ? activeRun.value : undefined)
const expandedHistoryRun = computed(() => historyOpen.value
  ? orchRuns.value.find(run => run.id === expandedHistoryRunId.value) : undefined)

function runHasDetails(run: OrchRunProjection): boolean {
  return runDetails.get(run.id)?.run.status === run.status
}

const activeRunHasDetails = computed(() => Boolean(activeRun.value && runHasDetails(activeRun.value)))

watch([
  () => popoverRun.value?.id, () => popoverRun.value?.status,
  () => expandedHistoryRun.value?.id, () => expandedHistoryRun.value?.status,
], () => {
  const run = expandedHistoryRun.value ?? popoverRun.value
  if (run) void loadRunDetail(run)
})

const historyEntries = computed(() => {
  const runs = orchRuns.value.map(run => ({
    key: `run:${run.id}`, run, title: `Run · ${run.title}`, activityAt: run.activityAt,
  }))
  const sessions = sessionEntries.value.map(({ key, session, activityAt }) => ({
    key, run: undefined, title: `会话 · ${session.title || session.sessionId}`, activityAt,
  }))
  return [...runs, ...sessions].sort((a, b) => b.activityAt - a.activityAt)
})
const filteredHistory = computed(() => historyFilter.value === 'all' ? historyEntries.value
  : historyEntries.value.filter(entry => entry.run?.status === historyFilter.value))

function gateStatusLabel(run: OrchRunProjection) {
  const pending = run.pendingGates ?? []
  if (pending.some(gate => gate.workerQuestion !== undefined))
    return pending.every(gate => gate.workerQuestion !== undefined) ? '等待答复' : '等待处理'
  return '等待审批'
}

function formatHistoryTime(time: number) {
  if (!time) return '—'
  const age = Math.max(0, Date.now() - time)
  const minute = 60_000
  const hour = minute * 60
  const day = hour * 24
  if (age >= day) return relativeTime.format(-Math.floor(age / day), 'day')
  if (age >= hour) return relativeTime.format(-Math.floor(age / hour), 'hour')
  return age < minute ? '刚刚' : relativeTime.format(-Math.floor(age / minute), 'minute')
}

function toggleHistoryRun(run: OrchRunProjection) {
  expandedHistoryRunId.value = expandedHistoryRunId.value === run.id ? '' : run.id
}

const activeRunAttempts = computed(() => activeRun.value?.tasks.reduce((sum, task) => sum + task.attempts, 0) ?? 0)
function buildRunRows(run: OrchRunProjection | undefined, useTaskTitle = false) {
  if (!run) return []
  const gates = new Map(run.pendingGates?.map(gate => [gate.id, gate]))
  const tasks = run.tasks.map(task => {
    const gate = task.gateId ? gates.get(task.gateId) : undefined
    if (gate) gates.delete(gate.id)
    return {
      key: `task:${task.key}`,
      title: useTaskTitle ? (task.title || task.key) : task.key,
      tooltip: useTaskTitle ? task.key : task.title,
      task,
      gate,
    }
  })
  return [
    ...tasks,
    ...Array.from(gates.values(), gate => ({
      key: `gate:${gate.id}`,
      title: gate.summary,
      tooltip: gate.summary,
      task: undefined,
      gate,
    })),
  ]
}
const activeRunRows = computed(() => buildRunRows(activeRun.value, false))
const expandedHistoryRunRows = computed(() => buildRunRows(expandedHistoryRun.value, true))

const activeSendState = computed(() => {
  const key = activePlanet.value?.realSessionKey
  return key ? sessionSendStates.get(key) : undefined
})

const hoveredSendError = computed(() => {
  const planetId = hoveredFailedPlanetId.value
  if (!planetId) return null
  if (popoverOpen.value && selectedType.value === 'planet' && selectedId.value === planetId) return null
  const planet = planets.value.find(p => p.id === planetId)
  if (!planet?.realSessionKey) return null
  const state = sessionSendStates.get(planet.realSessionKey)
  if (state?.status !== 'failed') return null
  return { planetId, message: state.message }
})

watch(activeRunRows, rows => {
  if (!popoverOpen.value || selectedType.value !== 'moon' || !activeMoon.value) return
  if (rows.some(row => row.task?.key === activeMoon.value?.name) && highlightedTaskKey.value !== activeMoon.value.name) {
    focusRunTaskRow(activeMoon.value.name)
  }
})

const activeStar = computed<UniverseStar | undefined>(() => {
  void uiTick.value
  if (selectedType.value === 'star') return stars.value.find(s => s.id === selectedId.value)
  if (activePlanet.value) return stars.value.find(s => s.id === activePlanet.value!.starId)
  return stars.value[0]
})

const activeOrbit = computed(() => {
  void uiTick.value
  if (!activeStar.value || !activePlanet.value) return undefined
  return activeStar.value.agentOrbits.find(o => o.provider === activePlanet.value!.provider)
})

const activeMoon = computed(() => {
  void uiTick.value
  if (selectedType.value !== 'moon' || !activePlanet.value) return undefined
  return activePlanet.value.moons.find(m => m.id === selectedId.value)
})

const sortedActiveOrbits = computed(() => {
  void uiTick.value
  if (!activeStar.value) return []
  return [...activeStar.value.agentOrbits].sort((a, b) => b.requests - a.requests)
})

const openGates = computed(() => {
  void uiTick.value
  return planets.value.filter(p => p.status === 'gate' && p.gate?.state === 'open')
})

const latestMessages = computed(() => {
  void uiTick.value
  const list = activePlanet.value?.messages ?? []
  return list.slice(-2)
})

function worldToScreen(wx: number, wy: number) {
  return { x: (wx - cam.x) * cam.zoom + viewW / 2, y: (wy - cam.y) * cam.zoom + viewH / 2 }
}

function screenToWorld(sx: number, sy: number) {
  return { x: (sx - viewW / 2) / cam.zoom + cam.x, y: (sy - viewH / 2) / cam.zoom + cam.y }
}

function getSelectedWorldAnchor(): { x: number; y: number } | null {
  if (selectedType.value === 'planet' && activePlanet.value) {
    return getPlanetPosition(stars.value, activePlanet.value)
  }
  if (selectedType.value === 'moon' && activePlanet.value && activeMoon.value) {
    return getMoonPosition(stars.value, activePlanet.value, activeMoon.value)
  }
  if (selectedType.value === 'star' && activeStar.value) {
    return { x: activeStar.value.x, y: activeStar.value.y }
  }
  if (selectedType.value === 'core') {
    return { x: core.value.x, y: core.value.y }
  }
  if (selectedType.value === 'client') {
    return { x: client.value.x, y: client.value.y }
  }
  return null
}

/** 始终沿「恒星 → 行星」径向外侧方向展开轻卡片，并锁定外展方向防止慢速公转时左右跳边 */
function updatePopoverPosition(recomputeSide = false) {
  if (!panelOpen.value || props.mobile) return
  const anchor = historyOpen.value ? historyAnchor : getSelectedWorldAnchor()
  if (!anchor) return
  const sc = worldToScreen(anchor.x, anchor.y)
  const cardW = popoverEl.value?.offsetWidth || 268
  const cardH = popoverEl.value?.offsetHeight || 180
  const pad = 14
  const gap = 18

  if (recomputeSide) {
    popoverPreferLeft = false
    if (popoverOpen.value && (selectedType.value === 'planet' || selectedType.value === 'moon') && activeStar.value) {
      popoverPreferLeft = anchor.x < activeStar.value.x - 6
    }
  }

  let left = popoverPreferLeft ? sc.x - cardW - gap : sc.x + gap
  if (left + cardW + pad > viewW) left = sc.x - cardW - gap
  if (left < pad) left = sc.x + gap
  left = Math.max(pad, Math.min(viewW - cardW - pad, left))

  let top = sc.y - cardH * 0.42
  if (popoverOpen.value && (selectedType.value === 'planet' || selectedType.value === 'moon') && activeStar.value) {
    const dy = anchor.y - activeStar.value.y
    if (Math.abs(dy) > 20) top += dy > 0 ? 12 : -12
  }
  top = Math.max(pad, Math.min(viewH - cardH - pad, top))

  popoverStyle.value = { left: `${left.toFixed(1)}px`, top: `${top.toFixed(1)}px` }
}

function updateSendErrorTooltipPosition() {
  const err = hoveredSendError.value
  if (!err) return
  const planet = planets.value.find(p => p.id === err.planetId)
  if (!planet) return
  const pp = getPlanetPosition(stars.value, planet)
  const sc = worldToScreen(pp.x, pp.y)
  const pad = 12
  const maxHalfW = Math.min(130, Math.max(0, viewW / 2 - pad))
  const left = Math.max(pad + maxHalfW, Math.min(viewW - pad - maxHalfW, sc.x))
  const placeBelow = sc.y < 54
  const top = placeBelow
    ? Math.min(viewH - pad, sc.y + Math.max(18, planet.radius * cam.zoom + 12))
    : Math.max(pad, sc.y - Math.max(16, planet.radius * cam.zoom + 10))
  sendErrorTooltipStyle.value = {
    left: `${left.toFixed(1)}px`,
    top: `${top.toFixed(1)}px`,
    transform: placeBelow ? 'translate(-50%, 0)' : 'translate(-50%, -100%)',
  }
}

function captureFocusTrigger(explicit?: HTMLElement | null, kind?: 'gate-hud' | 'canvas' | 'other') {
  if (explicit) {
    if (popoverEl.value?.contains(explicit)) return
    lastFocusTrigger = explicit
    lastFocusTriggerKind = kind ?? (explicit === canvasEl.value ? 'canvas' : explicit === gateHudBtnEl.value ? 'gate-hud' : 'other')
    return
  }
  if (panelOpen.value) return
  const active = document.activeElement instanceof HTMLElement ? document.activeElement : null
  if (active && active !== document.body && !popoverEl.value?.contains(active)) {
    lastFocusTrigger = active
    lastFocusTriggerKind = active === canvasEl.value ? 'canvas' : active === gateHudBtnEl.value ? 'gate-hud' : 'other'
  } else {
    lastFocusTrigger = canvasEl.value
    lastFocusTriggerKind = 'canvas'
  }
}

function restoreFocusAfterClose() {
  const target = lastFocusTrigger
  const kind = lastFocusTriggerKind
  lastFocusTrigger = null
  lastFocusTriggerKind = null
  void nextTick(() => {
    if (!mounted || panelOpen.value) return
    if (kind === 'gate-hud' && gateHudBtnEl.value?.isConnected) {
      gateHudBtnEl.value.focus({ preventScroll: true })
      return
    }
    if (target && target.isConnected && target !== document.body) {
      target.focus({ preventScroll: true })
      return
    }
    if (canvasEl.value?.isConnected && canvasEl.value.tabIndex >= 0) {
      canvasEl.value.focus({ preventScroll: true })
    }
  })
}

function clearHighlightedTask() {
  if (highlightTaskTimer !== undefined) {
    window.clearTimeout(highlightTaskTimer)
    highlightTaskTimer = undefined
  }
  highlightedTaskKey.value = ''
}

function focusRunTaskRow(taskKey: string) {
  if (!taskKey) return
  clearHighlightedTask()
  void nextTick(() => {
    if (!mounted || !popoverOpen.value) return
    highlightedTaskKey.value = taskKey
    const rows = popoverEl.value?.querySelectorAll<HTMLElement>('[data-task-key]')
    if (rows) {
      for (const row of rows) {
        if (row.dataset.taskKey === taskKey) {
          if (typeof row.scrollIntoView === 'function') {
            row.scrollIntoView({ block: 'nearest', behavior: motionPaused.value || props.reducedMotion ? 'auto' : 'smooth' })
          }
          break
        }
      }
    }
    highlightTaskTimer = window.setTimeout(() => {
      highlightedTaskKey.value = ''
      highlightTaskTimer = undefined
    }, 1200)
  })
}

function closePopoverForSessionSend(sKey: string) {
  if (!popoverOpen.value || selectedType.value !== 'planet' || activePlanet.value?.realSessionKey !== sKey) return
  const active = document.activeElement
  const shouldRestoreFocus = !active || active === document.body || Boolean(popoverEl.value?.contains(active))
  closePopover(shouldRestoreFocus)
}

function reopenPlanetOnSendError(sKey: string) {
  if (!mounted) return
  const planet = planets.value.find(p => p.realSessionKey === sKey)
  if (!planet) return
  const alreadyOpenOnPlanet = popoverOpen.value && selectedType.value === 'planet' && selectedId.value === planet.id
  if (!alreadyOpenOnPlanet) {
    if (!panelOpen.value) captureFocusTrigger(canvasEl.value, 'canvas')
    closeHistory(false)
    clearHighlightedTask()
    selectedType.value = 'planet'
    selectedId.value = planet.id
    selectedParentId.value = null
    selectionAnim = motionPaused.value ? 1 : 0
    popoverOpen.value = true
    bumpUi()
  }
  void nextTick(() => {
    if (!mounted || !popoverOpen.value) return
    if (selectedType.value !== 'planet' || activePlanet.value?.realSessionKey !== sKey) return
    updatePopoverPosition(true)
    sendErrorEl.value?.focus({ preventScroll: true })
  })
}

function closePopover(restoreFocus = true) {
  const wasOpen = popoverOpen.value
  popoverOpen.value = false
  draftMessage.value = ''
  confirmingCancelRunId.value = ''
  clearHighlightedTask()
  if (wasOpen && restoreFocus) restoreFocusAfterClose()
}

function closeHistory(restoreFocus = true) {
  const wasOpen = historyOpen.value
  historyOpen.value = false
  expandedHistoryRunId.value = ''
  confirmingCancelRunId.value = ''
  historyAnchor = null
  if (wasOpen && restoreFocus) restoreFocusAfterClose()
}

function openHistory(anchor: { x: number; y: number }, trigger?: HTMLElement | null) {
  captureFocusTrigger(trigger ?? canvasEl.value, 'canvas')
  closePopover(false)
  historyAnchor = anchor
  historyFilter.value = 'all'
  historyOpen.value = true
  void nextTick(() => {
    updatePopoverPosition(true)
    popoverEl.value?.querySelector('button')?.focus({ preventScroll: true })
  })
}

function setHistoryFilter(filter: typeof historyFilter.value) {
  historyFilter.value = filter
  expandedHistoryRunId.value = ''
  confirmingCancelRunId.value = ''
}

function openHistoryFromKeyboard() {
  if (debrisArc.value.count > 0) openHistory({ x: cam.x, y: cam.y }, canvasEl.value)
}

function onCanvasActivateKey() {
  if (popoverOpen.value) {
    const focusTarget = msgInputEl.value
      ?? popoverEl.value?.querySelector<HTMLElement>('button, input, [tabindex]')
    focusTarget?.focus({ preventScroll: true })
    return
  }
  openHistoryFromKeyboard()
}

function spawnRipple(x: number, y: number, color: string, maxR = 20) {
  if (motionPaused.value) return
  ripples.push({ x, y, r: 2.5, maxR, alpha: 0.9, color })
}

function emitImpactSparks(x: number, y: number, dirX: number, dirY: number, color: string, count = 5) {
  if (motionPaused.value) return
  const baseAngle = Math.atan2(dirY, dirX)
  for (let i = 0; i < count; i++) {
    const spread = (Math.random() - 0.5) * 1.45
    const spd = 28 + Math.random() * 44
    sparks.push({
      kind: 'scatter',
      x,
      y,
      vx: Math.cos(baseAngle + spread) * spd,
      vy: Math.sin(baseAngle + spread) * spd,
      life: 0.28 + Math.random() * 0.14,
      maxLife: 0.42,
      size: 1.15 + Math.random() * 0.65,
      color,
    })
  }
}

function applyMuzzleRecoil(source: 'client' | 'core' | UniversePlanet, toPt: { x: number; y: number }, color: string) {
  if (motionPaused.value) return
  const fromPt = source === 'client'
    ? client.value
    : source === 'core'
      ? core.value
      : getPlanetPosition(stars.value, source)
  const dx = toPt.x - fromPt.x
  const dy = toPt.y - fromPt.y
  const len = Math.max(1, Math.hypot(dx, dy))
  const nx = dx / len
  const ny = dy / len

  if (source === 'client') {
    client.value.recoilX = -nx * 1.8
    client.value.recoilY = -ny * 1.8
    client.value.muzzleFlash = 1
  } else if (source === 'core') {
    core.value.recoilX = -nx * 1.5
    core.value.recoilY = -ny * 1.5
    core.value.muzzleFlash = 1
  } else {
    source.recoilX = -nx * 1.5
    source.recoilY = -ny * 1.5
  }

  for (let i = 0; i < 2; i++) {
    const spread = (i === 0 ? -0.35 : 0.35)
    const a = Math.atan2(ny, nx) + spread
    sparks.push({
      kind: 'muzzle',
      x: fromPt.x + nx * 10,
      y: fromPt.y + ny * 10,
      vx: Math.cos(a) * 32,
      vy: Math.sin(a) * 32,
      life: 0.16,
      maxLife: 0.16,
      size: 1.3,
      color,
    })
  }
}

function fireBullet(opts: FireBulletOptions) {
  bullets.push(createTracerBullet(opts))
}

function clearSessionSendState(sKey: string) {
  const timer = sessionSendTimers.get(sKey)
  if (timer !== undefined) {
    window.clearTimeout(timer)
    sessionSendTimers.delete(sKey)
  }
  sessionSendStates.delete(sKey)
}

function clearAllSessionSendStates() {
  for (const timer of sessionSendTimers.values()) window.clearTimeout(timer)
  sessionSendTimers.clear()
  sessionSendStates.clear()
}

function setSessionSendFailed(sKey: string, text: string, message: string, requestId?: string) {
  const timer = sessionSendTimers.get(sKey)
  if (timer !== undefined) {
    window.clearTimeout(timer)
    sessionSendTimers.delete(sKey)
  }
  sessionSendStates.set(sKey, { status: 'failed', text, requestId, message })
  reopenPlanetOnSendError(sKey)
}

function timeoutMessageForSession(sKey: string): string {
  const waitReason = fleet.outboxWaitReason[sKey]
  if (waitReason === 'offline') return '连接已断开，等待节点确认超时'
  if (waitReason === 'node-offline') return '节点离线，等待节点确认超时'
  if (waitReason === 'no-route') return 'Core 连接未就绪，等待节点确认超时'
  return '等待节点确认超时（20 秒未收到确认）'
}

function startSessionSendPending(
  sKey: string,
  text: string,
  baselineMsgIds: Set<string>,
  baselineRunningId: string | undefined,
  requestId?: string,
) {
  clearSessionSendState(sKey)
  sessionSendStates.set(sKey, {
    status: 'pending',
    text,
    requestId,
    baselineMsgIds,
    baselineRunningId,
  })
  const timer = window.setTimeout(() => {
    sessionSendTimers.delete(sKey)
    if (!mounted) return
    const current = sessionSendStates.get(sKey)
    if (current?.status === 'pending') {
      const message = timeoutMessageForSession(sKey)
      setSessionSendFailed(sKey, current.text, message, current.requestId)
      emit('action', message)
    }
  }, SESSION_SEND_CONFIRM_TIMEOUT_MS)
  sessionSendTimers.set(sKey, timer)
}

function syncPromptVisuals() {
  if (!mounted) return
  const now = Date.now()
  const suppress = motionPaused.value || document.hidden
  for (const event of fleet.promptVisualEvents) {
    if (now - event.startedAt > PROMPT_VISUAL_REPLAY_MS
      && (!event.completion || now - event.completion.at > PROMPT_VISUAL_REPLAY_MS)) continue
    const sKey = event.sessionKey
    const planet = planets.value.find(p => p.kind !== 'run' && p.realSessionKey === sKey)
    const star = stars.value.find(s => s.id === planet?.starId)
    if (!suppress && (!planet || !star)) continue
    if (fleet.claimPromptVisual(event.sequence, 'outgoing', now)) {
      lastPromptSentAt.set(sKey, event.startedAt)
      const receipt = fleet.getPromptDeliveryReceipt(sKey, event.requestId)
      if (!suppress && planet && star && receipt !== 'failed' && receipt !== 'unknown') {
        firePromptVisuals(planet, star, event.requestId, event.startedAt)
      }
    }
    if (fleet.claimPromptVisual(event.sequence, 'reply', now) && !suppress && planet) {
      fireOrScheduleReply(planet, event.requestId)
    }
  }
}

watch([() => fleet.promptVisualEvents, planets, motionPaused], syncPromptVisuals, { flush: 'post' })

function fireOrScheduleReply(planet: UniversePlanet, requestId?: string) {
  const sKey = planet.realSessionKey
  const outgoing = requestId && bullets.find(b => {
    const trace = promptTracers.get(b)
    return trace?.sessionKey === sKey && trace?.requestId === requestId
  })
  const trace = outgoing ? promptTracers.get(outgoing) : undefined
  if (trace) trace.returnAfterImpact = true
  else fireReplyVisuals(planet)
}

function firePromptVisuals(planet: UniversePlanet, star: UniverseStar, requestId: string, startedAt: number) {
  if (import.meta.env.DEV) {
    ;(window as any).__uniDebug.fireEntered++
  }
  if (motionPaused.value) {
    if (import.meta.env.DEV) {
      ;(window as any).__uniDebug.fireSkipped.push('motionPaused')
    }
    return
  }
  if (!planet.realSessionKey) return
  for (let i = bullets.length - 1; i >= 0; i--) {
    const trace = promptTracers.get(bullets[i])
    if (trace?.sessionKey === planet.realSessionKey && trace.requestId === requestId) bullets.splice(i, 1)
  }
  const bColor = star.online ? providerColor(planet.provider) : palette.warn
  client.value.pulse = 1
  applyMuzzleRecoil('client', core.value, bColor)
  const bullet = createPromptBullet(client.value, planet.id, bColor, '', star.online)
  promptTracers.set(bullet, {
    sessionKey: planet.realSessionKey,
    requestId,
    expiresAt: startedAt + SESSION_SEND_CONFIRM_TIMEOUT_MS,
  })
  bullets.push(bullet)
  if (import.meta.env.DEV) {
    ;(window as any).__uniDebug.pushes++
  }
}

function fireReplyVisuals(planet: UniversePlanet) {
  if (motionPaused.value || document.hidden) return
  const fromPt = getPlanetPosition(stars.value, planet)
  const bColor = providerColor(planet.provider)
  const star = stars.value.find(s => s.id === planet.starId)
  if (!star?.online) return
  planet.hitPop = 1
  applyMuzzleRecoil(planet, core.value, bColor)
  spawnRipple(fromPt.x, fromPt.y, bColor, 18)
  bullets.push(createReplyBullet(fromPt, bColor))
}

function reconcileSessionSendState(sKey: string) {
  const state = sessionSendStates.get(sKey)
  if (!state || state.status !== 'pending') return

  const msgs = fleet.messagesBySession[sKey] ?? []
  const trackedMsg = state.requestId ? msgs.find(m => m.requestId === state.requestId) : undefined
  const outboxItem = state.requestId ? fleet.outbox.find(item => item.id === state.requestId) : undefined
  const newAssistantMsgs = msgs.filter(m => m.role === 'assistant' && !state.baselineMsgIds.has(m.id))
  const failedAssistant = newAssistantMsgs.find(m => Boolean(m.error))
    ?? (state.requestId ? msgs.find(m => m.role === 'assistant' && m.requestId === state.requestId && Boolean(m.error)) : undefined)

  if (trackedMsg?.delivery === 'failed' || trackedMsg?.delivery === 'unknown') {
    const message = fleet.lastError || (trackedMsg.delivery === 'unknown' ? '发送未确认，连接可能已断开' : '发送指令失败')
    setSessionSendFailed(sKey, state.text, message, state.requestId)
    emit('action', message)
    return
  }
  if (outboxItem?.unconfirmed) {
    const message = fleet.lastError || (outboxItem.unconfirmed.code === 'timeout' ? '发送未确认：连接可能已断开' : '发送指令失败')
    setSessionSendFailed(sKey, state.text, message, state.requestId)
    emit('action', message)
    return
  }
  if (failedAssistant?.error) {
    const message = failedAssistant.error || fleet.lastError || '指令执行失败'
    setSessionSendFailed(sKey, state.text, message, state.requestId)
    emit('action', message)
    return
  }

  const acked = trackedMsg?.delivery === 'sent'
    || newAssistantMsgs.some(m => !m.error)
    || (Boolean(fleet.runningBySession[sKey]) && fleet.runningBySession[sKey] !== state.baselineRunningId)
  if (!acked) return

  clearSessionSendState(sKey)
  const planet = planets.value.find(p => p.realSessionKey === sKey)
  if (planet) {
    const last = planet.messages[planet.messages.length - 1]
    if (!last || last.role !== 'user' || last.text !== state.text) {
      planet.messages.push({ role: 'user', text: state.text })
    }
    const star = stars.value.find(s => s.id === planet.starId)
    const orb = star?.agentOrbits.find(o => o.provider === planet.provider)
    if (star && orb) {
      orb.requests += 6
      syncOrbitRanks(star)
    }
  }
  bumpUi()
}

watch(
  () => [...sessionSendStates.keys()].map(key => {
    const state = sessionSendStates.get(key)
    const msgs = fleet.messagesBySession[key] ?? []
    const trackedMsg = state?.requestId ? msgs.find(m => m.requestId === state.requestId) : undefined
    const lastMsg = msgs[msgs.length - 1]
    const outboxItem = state?.requestId ? fleet.outbox.find(item => item.id === state.requestId) : undefined
    return [
      key,
      msgs.length,
      trackedMsg?.delivery,
      lastMsg?.id,
      lastMsg?.role,
      lastMsg?.error,
      fleet.runningBySession[key],
      outboxItem?.unconfirmed?.code,
      fleet.lastError,
    ]
  }),
  () => {
    for (const key of [...sessionSendStates.keys()]) {
      reconcileSessionSendState(key)
    }
  },
)

async function sendMessageToPlanet(planet: UniversePlanet, text: string) {
  if (import.meta.env.DEV) {
    ;(window as any).__uniDebug.sendEntered++
  }
  const star = stars.value.find(s => s.id === planet.starId)
  if (!star || !planet.realSessionKey) {
    if (import.meta.env.DEV) {
      ;(window as any).__uniDebug.sendRejected.push(!star ? 'no-star' : 'no-session-key')
    }
    return
  }
  const sKey = planet.realSessionKey
  const baselineMsgIds = new Set((fleet.messagesBySession[sKey] ?? []).map(m => m.id))
  const baselineRunningId = fleet.runningBySession[sKey]
  startSessionSendPending(sKey, text, baselineMsgIds, baselineRunningId)
  const route = fleet.coreWorkspaceRoute
  let requestId: string | undefined

  try {
    requestId = await fleet.sendPromptToSpecificSession(sKey, text)
  } catch (error) {
    if (!mounted) {
      if (import.meta.env.DEV) {
        const msg = error instanceof Error && error.message ? error.message : String(error)
        ;(window as any).__uniDebug.sendRejected.push(`send-threw-unmounted:${msg}`)
      }
      return
    }
    const message = error instanceof Error && error.message ? error.message : '发送指令失败'
    setSessionSendFailed(sKey, text, message)
    emit('action', message)
    if (import.meta.env.DEV) {
      ;(window as any).__uniDebug.sendRejected.push(`send-threw:${message}`)
    }
    return
  }
  if (!mounted || fleet.coreWorkspaceRoute !== route || !requestId) return

  const current = sessionSendStates.get(sKey)
  if (current?.status === 'pending' && toRaw(current.baselineMsgIds) === baselineMsgIds) {
    current.requestId = requestId
  }

  bumpUi()
  reconcileSessionSendState(sKey)
  if (sessionSendStates.get(sKey)?.status !== 'failed') {
    closePopoverForSessionSend(sKey)
  }
}

function retrySessionSend(planet: UniversePlanet) {
  const sKey = planet.realSessionKey
  if (!sKey) return
  const state = sessionSendStates.get(sKey)
  if (!state || state.status !== 'failed') return
  const star = stars.value.find(s => s.id === planet.starId)
  if (!star) return

  if (state.requestId && fleet.outbox.some(item => item.id === state.requestId)) {
    const baselineMsgIds = new Set((fleet.messagesBySession[sKey] ?? []).map(m => m.id))
    const baselineRunningId = fleet.runningBySession[sKey]
    startSessionSendPending(sKey, state.text, baselineMsgIds, baselineRunningId, state.requestId)
    fleet.retryOutboxPrompt(state.requestId)
    bumpUi()
    reconcileSessionSendState(sKey)
    if (sessionSendStates.get(sKey)?.status !== 'failed') {
      closePopoverForSessionSend(sKey)
    }
    return
  }

  if (state.requestId) {
    fleet.discardFailedPrompt(state.requestId, sKey)
  }
  void sendMessageToPlanet(planet, state.text)
}

function restoreSessionSendDraft(sKey: string) {
  const state = sessionSendStates.get(sKey)
  if (!state) return
  const text = state.text
  if (state.requestId) {
    fleet.discardFailedPrompt(state.requestId, sKey)
  }
  clearSessionSendState(sKey)
  draftMessage.value = draftMessage.value.trim() ? `${text}\n${draftMessage.value}` : text
  void nextTick(() => msgInputEl.value?.focus())
}

function handleSubmitMessage() {
  if (import.meta.env.DEV) {
    ;(window as any).__uniDebug.sends++
  }
  const txt = draftMessage.value.trim()
  if (!txt || !activePlanet.value || !activePlanet.value.realSessionKey) return
  if (activeSendState.value?.status === 'pending') return
  draftMessage.value = ''
  void sendMessageToPlanet(activePlanet.value, txt)
}

function onBulletHit(b: TracerBullet) {
  const tail = b.trail.length >= 2 ? b.trail[b.trail.length - 2] : b.fromPt

  if (b.toCore) {
    core.value.pulse = 1
    core.value.muzzleFlash = 0.85
    spawnRipple(core.value.x, core.value.y, b.color, 20)
    if (b.relay) {
      let nextTo: { x: number; y: number } = client.value
      if (b.relay.toPlanetId) {
        const tp = planets.value.find(x => x.id === b.relay!.toPlanetId)
        if (tp) nextTo = getPlanetPosition(stars.value, tp)
      }
      applyMuzzleRecoil('core', nextTo, b.relay.color)
      const relay = createRelayBullet(core.value, b.relay)
      const trace = promptTracers.get(b)
      if (trace) promptTracers.set(relay, trace)
      bullets.push(relay)
    }
    return
  }

  if (b.toClient) {
    client.value.pulse = 0.7
    spawnRipple(client.value.x, client.value.y, b.color, 22)
    emitImpactSparks(client.value.x, client.value.y, client.value.x - tail.x, client.value.y - tail.y, b.color, 4)
    return
  }
  const p = planets.value.find(x => x.id === b.toPlanetId)
  if (!p) return
  const pp = getPlanetPosition(stars.value, p)
  p.hitPop = 1
  spawnRipple(pp.x, pp.y, b.color, 20)
  emitImpactSparks(pp.x, pp.y, pp.x - tail.x, pp.y - tail.y, b.color, 5)
  if (promptTracers.get(b)?.returnAfterImpact) fireReplyVisuals(p)
}

function recallMoon(planet: UniversePlanet, moonId: string) {
  const moon = planet.moons.find(m => m.id === moonId)
  if (!moon || moon.returning) return
  moon.returning = true
  moon.retT = 0
  moon.retStartAngle = moon.angle
  if (selectedType.value === 'moon' && selectedId.value === moonId) {
    closePopover()
  }
  syncEqualSpacing(stars.value, planets.value)
  bumpUi()
  emit('action', `已召回子代理 ${moon.name}`)
}

function clearSessionGateState(callId: string) {
  const timer = sessionGateTimers.get(callId)
  if (timer !== undefined) {
    window.clearTimeout(timer)
    sessionGateTimers.delete(callId)
  }
  sessionGateStates.delete(callId)
}

function clearAllSessionGateStates() {
  for (const timer of sessionGateTimers.values()) window.clearTimeout(timer)
  sessionGateTimers.clear()
  sessionGateStates.clear()
}

function isSessionGateSubmitting(callId: string): boolean {
  return sessionGateStates.get(callId)?.status === 'submitting'
}

function sessionGateStatusText(callId: string): string {
  const state = sessionGateStates.get(callId)
  if (!state) return ''
  return state.status === 'submitting' ? '已提交，等待节点确认' : state.message
}

function resolveGate(callId: string, approve: boolean) {
  if (isSessionGateSubmitting(callId)) return
  clearSessionGateState(callId)
  if (fleet.wsState !== 'online') {
    const message = '节点连接不可用，无法提交审批'
    sessionGateStates.set(callId, { status: 'error', message })
    emit('action', message)
    return
  }
  try {
    fleet.respondPermission(callId, approve ? 'allow_once' : 'deny')
  } catch (error) {
    const message = error instanceof Error && error.message ? error.message : '提交审批失败，请重试'
    sessionGateStates.set(callId, { status: 'error', message })
    emit('action', message)
    return
  }
  if (!fleet.pendingApprovalsList.some(item => item.callId === callId)) return
  sessionGateStates.set(callId, { status: 'submitting', decision: approve ? 'approve' : 'deny' })
  const timer = window.setTimeout(() => {
    sessionGateTimers.delete(callId)
    if (!mounted) return
    if (sessionGateStates.get(callId)?.status === 'submitting') {
      sessionGateStates.set(callId, { status: 'timeout', message: '未收到确认' })
    }
  }, SESSION_GATE_CONFIRM_TIMEOUT_MS)
  sessionGateTimers.set(callId, timer)
}

function startCancelRun(runId: string) {
  if (cancelingRuns.has(runId)) return
  cancelRunErrors.delete(runId)
  confirmingCancelRunId.value = runId
}

function cancelCancelConfirm() {
  confirmingCancelRunId.value = ''
}

async function submitCancelRun(runId: string) {
  const route = fleet.coreWorkspaceRoute
  if (!route || cancelingRuns.has(runId)) return
  cancelingRuns.add(runId)
  confirmingCancelRunId.value = ''
  cancelRunErrors.delete(runId)
  try {
    await cancelRun(runId)
    if (!mounted || fleet.coreWorkspaceRoute !== route) return
    emit('action', '已取消 Run')
    await refreshRuns(runId)
  } catch (error) {
    if (!mounted || fleet.coreWorkspaceRoute !== route) return
    const message = error instanceof Error && error.message ? error.message : '取消 Run 失败'
    cancelRunErrors.set(runId, message)
    emit('action', message)
    if (error instanceof ApiError && error.status === 409) void refreshRuns(runId)
  } finally {
    if (mounted && fleet.coreWorkspaceRoute === route) cancelingRuns.delete(runId)
  }
}

async function submitRetryRun(runId: string) {
  const route = fleet.coreWorkspaceRoute
  if (!route || retryingRuns.has(runId)) return
  retryingRuns.add(runId)
  retryRunErrors.delete(runId)
  try {
    await retryRun(runId)
    if (!mounted || fleet.coreWorkspaceRoute !== route) return
    emit('action', '已提交重跑失败任务')
    await refreshRuns(runId)
  } catch (error) {
    if (!mounted || fleet.coreWorkspaceRoute !== route) return
    const message = error instanceof Error && error.message ? error.message : '重跑失败任务失败'
    retryRunErrors.set(runId, message)
    emit('action', message)
    if (error instanceof ApiError && error.status === 409) void refreshRuns(runId)
  } finally {
    if (mounted && fleet.coreWorkspaceRoute === route) retryingRuns.delete(runId)
  }
}

async function submitRetryTask(runId: string, taskId: string) {
  const route = fleet.coreWorkspaceRoute
  if (!route || !taskId || retryingTasks.has(taskId) || retryingRuns.has(runId)) return
  retryingTasks.add(taskId)
  retryRunErrors.delete(runId)
  try {
    await retryTask(taskId)
    if (!mounted || fleet.coreWorkspaceRoute !== route) return
    emit('action', '已提交重跑任务')
    await refreshRuns(runId)
  } catch (error) {
    if (!mounted || fleet.coreWorkspaceRoute !== route) return
    const message = error instanceof Error && error.message ? error.message : '重跑任务失败'
    retryRunErrors.set(runId, message)
    emit('action', message)
    if (error instanceof ApiError && error.status === 409) void refreshRuns(runId)
  } finally {
    if (mounted && fleet.coreWorkspaceRoute === route) retryingTasks.delete(taskId)
  }
}

async function resolveRunGate(runId: string, gateId: string, decision: GateDecision) {
  const route = fleet.coreWorkspaceRoute
  if (!route || decidingGates.has(gateId) || submittedGates.has(gateId)) return
  decidingGates.add(gateId)
  try {
    await decideGate(gateId, decision)
    if (!mounted || fleet.coreWorkspaceRoute !== route) return
    submittedGates.add(gateId)
    emit('action', decision === 'approve' ? '已批准' : '已拒绝')
    void refreshRuns(runId)
  } catch (error) {
    if (!mounted || fleet.coreWorkspaceRoute !== route) return
    emit('action', error instanceof Error ? error.message : '无法提交审批')
    if (error instanceof ApiError && error.status === 409) void refreshRuns(runId)
  } finally {
    if (mounted && fleet.coreWorkspaceRoute === route) decidingGates.delete(gateId)
  }
}

function openRunSession(task: OrchRunProjection['tasks'][number]) {
  const { nodeId, sessionId } = task
  const provider = task.provider as AdapterProvider | undefined
  if (!sessionId || openingSession.value) return
  if (!nodeId || !provider || !Object.hasOwn(PROVIDER_META, provider)) {
    emit('action', '缺少派发节点或会话工具，无法打开会话')
    return
  }

  const key = sessionKey(nodeId, provider, sessionId)
  if (fleet.sessionsByKey[key]) {
    fleet.openNotifiedSession(key)
    return
  }

  openingSession.value = true
  let stopWatching: (() => void) | undefined
  const release = () => {
    stopWatching?.()
    window.clearTimeout(timer)
    releaseSessionOpen = undefined
    openingSession.value = false
  }
  const fail = (message: string) => {
    release()
    emit('action', message)
  }
  const sendOpen = () => {
    stopWatching?.()
    try {
      fleet.openSession({ nodeId, provider, sessionId, onOpened: openedKey => {
        if (releaseSessionOpen !== release) return
        release()
        fleet.openNotifiedSession(openedKey)
      } })
    } catch (error) {
      fail(error instanceof Error ? error.message : '无法打开会话')
    }
  }
  const timer = window.setTimeout(() => fail('打开会话超时，请确认节点在线'), 15_000)
  releaseSessionOpen = release
  if (fleet.wsState === 'online') {
    sendOpen()
  } else {
    stopWatching = watch(() => fleet.wsState, state => { if (state === 'online') sendOpen() })
    fleet.connectSocket()
  }
}

function focusPlanetWithPopover(
  planet: UniversePlanet,
  trigger?: HTMLElement | null,
  triggerKind?: 'gate-hud' | 'canvas' | 'other',
) {
  captureFocusTrigger(trigger, triggerKind)
  closeHistory(false)
  const pp = getPlanetPosition(stars.value, planet)
  targetCam.x = pp.x
  targetCam.y = pp.y
  targetCam.zoom = Math.max(1.55, targetCam.zoom)
  syncCameraIfPaused()
  activeCameraId.value = planet.starId
  selectedType.value = 'planet'
  selectedId.value = planet.id
  selectedParentId.value = null
  selectionAnim = motionPaused.value ? 1 : 0
  popoverOpen.value = true
  if (planet.kind === 'run' || activeStar.value?.online) {
    spawnRipple(pp.x, pp.y, providerColor(planet.provider), 18)
  }
  bumpUi()
  void nextTick(() => updatePopoverPosition(true))
}

function focusOrbitPlanet(starId: string, provider: UniversePlanet['provider']) {
  const p = planets.value.find(x => x.kind !== 'run' && x.starId === starId && x.provider === provider)
  if (p) focusPlanetWithPopover(p)
}

function focusNextGate(trigger?: HTMLElement | null, triggerKind?: 'gate-hud' | 'canvas' | 'other') {
  const next = openGates.value[0]
  if (!next) return
  focusPlanetWithPopover(next, trigger, triggerKind)
}

function openInRealChat() {
  const p = activePlanet.value
  if (p?.realSessionKey) {
    fleet.openNotifiedSession(p.realSessionKey)
    return
  }
  emit('navigate', 'Chat')
}

function countPeersOnOrbit(starId: string, provider: UniversePlanet['provider']) {
  return planets.value.filter(x => x.kind !== 'run' && Boolean(x.realSessionKey) && x.starId === starId && x.provider === provider).length
}

function resizeCanvas() {
  if (!viewportEl.value || !canvasEl.value) return
  const rect = viewportEl.value.getBoundingClientRect()
  viewW = Math.max(280, rect.width)
  viewH = Math.max(260, rect.height)
  dpr = Math.min(window.devicePixelRatio || 1, 2)
  canvasEl.value.width = Math.round(viewW * dpr)
  canvasEl.value.height = Math.round(viewH * dpr)
  updatePopoverPosition()
}

function hitTest(sx: number, sy: number): { type: RenderSelection['type']; id: string; parentId?: string; x: number; y: number } | null {
  const w = screenToWorld(sx, sy)
  for (const p of planets.value) {
    if (p.kind !== 'run') continue
    for (const m of p.moons) {
      const mp = getMoonPosition(stars.value, p, m)
      if (Math.hypot(w.x - mp.x, w.y - mp.y) <= 7.5 / Math.max(0.8, cam.zoom)) {
        return { type: 'moon', id: m.id, parentId: p.id, x: mp.x, y: mp.y }
      }
    }
  }
  let planetHit: ReturnType<typeof hitTest> = null
  let planetDistance = Infinity
  for (const p of planets.value) {
    const pp = getPlanetPosition(stars.value, p)
    const distance = Math.hypot(w.x - pp.x, w.y - pp.y)
    if (distance <= p.radius + 6 && distance < planetDistance) {
      planetHit = { type: 'planet', id: p.id, x: pp.x, y: pp.y }
      planetDistance = distance
    }
  }
  if (planetHit) return planetHit
  if (Math.hypot(w.x - core.value.x, w.y - core.value.y) <= core.value.r + 6) {
    return { type: 'core', id: core.value.id, x: core.value.x, y: core.value.y }
  }
  if (Math.hypot(w.x - client.value.x, w.y - client.value.y) <= client.value.r + 5) {
    return { type: 'client', id: client.value.id, x: client.value.x, y: client.value.y }
  }
  for (const s of stars.value) {
    if (Math.hypot(w.x - s.x, w.y - s.y) <= s.coreR + 5) {
      return { type: 'star', id: s.id, x: s.x, y: s.y }
    }
  }
  return null
}

function isPointOnDebrisArc(wx: number, wy: number): boolean {
  const ctx = canvasEl.value?.getContext('2d')
  const pill = ctx ? getDebrisArcPillRect(ctx) : null
  return hitDebrisArc(wx, wy, debrisArc.value, pill)
}

function selectCanvasBody(
  target: UniverseBodyTarget,
  options: { focusInput?: boolean; trigger?: HTMLElement | null; hitPos?: { x: number; y: number } } = {},
) {
  captureFocusTrigger(options.trigger ?? canvasEl.value, 'canvas')
  closeHistory(false)
  clearHighlightedTask()
  selectedType.value = target.type
  selectedId.value = target.id
  selectedParentId.value = target.parentId ?? null
  selectionAnim = motionPaused.value ? 1 : 0
  popoverOpen.value = true

  let selColor: string | undefined = palette.accent
  let anchor = options.hitPos ?? null
  let focusTaskKey: string | undefined
  if (target.type === 'planet') {
    const p = planets.value.find(item => item.id === target.id)
    if (p) {
      anchor ??= getPlanetPosition(stars.value, p)
      const online = stars.value.find(star => star.id === p.starId)?.online
      selColor = p.kind === 'run' || online
        ? p.status === 'gate' ? palette.warn : providerColor(p.provider)
        : undefined
    }
  } else if (target.type === 'moon') {
    const parent = planets.value.find(item => item.id === target.parentId)
    const m = parent?.moons.find(item => item.id === target.id)
    if (parent && m) {
      anchor ??= getMoonPosition(stars.value, parent, m)
      if (parent.kind === 'run') focusTaskKey = m.name
    }
    selColor = m ? providerColor(m.provider) : palette.moonBlue
  } else if (target.type === 'star') {
    const st = stars.value.find(item => item.id === target.id)
    if (st) anchor ??= { x: st.x, y: st.y }
    selColor = st?.online ? palette.text : undefined
  } else if (target.type === 'core') {
    anchor ??= { x: core.value.x, y: core.value.y }
    selColor = core.value.online ? palette.text : palette.danger
  } else if (target.type === 'client') {
    anchor ??= { x: client.value.x, y: client.value.y }
  }
  if (selColor && anchor) {
    spawnRipple(anchor.x, anchor.y, selColor, target.type === 'star' || target.type === 'core' ? 28 : target.type === 'moon' ? 12 : 18)
  }

  bumpUi()
  void nextTick(() => {
    updatePopoverPosition(true)
    if (focusTaskKey) {
      focusRunTaskRow(focusTaskKey)
    } else if (options.focusInput && target.type === 'planet' && !props.mobile) {
      msgInputEl.value?.focus()
    }
  })
}

function onCanvasTab(e: KeyboardEvent) {
  const bodies = collectFocusableBodies(stars.value, planets.value, core.value, client.value)
  if (!bodies.length) return
  e.preventDefault()
  const currentIdx = popoverOpen.value
    ? bodies.findIndex(body =>
        body.type === selectedType.value
        && body.id === selectedId.value
        && (body.parentId ?? null) === selectedParentId.value,
      )
    : -1
  const nextIdx = currentIdx < 0
    ? (e.shiftKey ? bodies.length - 1 : 0)
    : (currentIdx + (e.shiftKey ? -1 : 1) + bodies.length) % bodies.length
  selectCanvasBody(bodies[nextIdx], { focusInput: false, trigger: canvasEl.value })
}

function onPointerDown(e: PointerEvent) {
  if (e.button !== 0) return
  const canvas = canvasEl.value
  if (!canvas) return
  hoveringEntity.value = false
  hoveredRef = null
  hoveredFailedPlanetId.value = ''
  canvas.setPointerCapture(e.pointerId)
  activePointers.set(e.pointerId, { x: e.clientX, y: e.clientY })

  if (activePointers.size === 2) {
    const pts = [...activePointers.values()]
    pinching = true
    dragging = false
    dragMoved = true
    pinchStartDist = Math.max(10, Math.hypot(pts[1].x - pts[0].x, pts[1].y - pts[0].y))
    pinchStartZoom = targetCam.zoom
    const rect = canvas.getBoundingClientRect()
    const midX = (pts[0].x + pts[1].x) / 2 - rect.left
    const midY = (pts[0].y + pts[1].y) / 2 - rect.top
    pinchWorldAnchor = screenToWorld(midX, midY)
    return
  }

  if (activePointers.size === 1) {
    pinching = false
    dragging = true
    dragMoved = false
    dsX = e.clientX
    dsY = e.clientY
    csX = targetCam.x
    csY = targetCam.y
  }
}

function onPointerMove(e: PointerEvent) {
  if (activePointers.has(e.pointerId)) {
    activePointers.set(e.pointerId, { x: e.clientX, y: e.clientY })
  }

  if (pinching && activePointers.size >= 2 && canvasEl.value) {
    const pts = [...activePointers.values()]
    const dist = Math.max(10, Math.hypot(pts[1].x - pts[0].x, pts[1].y - pts[0].y))
    const rect = canvasEl.value.getBoundingClientRect()
    const midX = (pts[0].x + pts[1].x) / 2 - rect.left
    const midY = (pts[0].y + pts[1].y) / 2 - rect.top
    const minZ = props.mobile ? 0.4 : 0.52
    const nextZ = Math.max(minZ, Math.min(3.5, pinchStartZoom * (dist / pinchStartDist)))
    targetCam.zoom = nextZ
    targetCam.x = pinchWorldAnchor.x - (midX - viewW / 2) / nextZ
    targetCam.y = pinchWorldAnchor.y - (midY - viewH / 2) / nextZ
    syncCameraIfPaused()
    return
  }

  if (canvasEl.value) {
    const rect = canvasEl.value.getBoundingClientRect()
    rawPointerX = e.clientX - rect.left
    rawPointerY = e.clientY - rect.top
    if (!pointerInside && e.pointerType === 'mouse') {
      pointerField.x = rawPointerX
      pointerField.y = rawPointerY
      pointerInside = true
    }
    if (!dragging && e.pointerType === 'mouse') {
      const hit = hitTest(rawPointerX, rawPointerY)
      hoveredRef = hit ? { type: hit.type, id: hit.id } : null
      hoveredFailedPlanetId.value = hit?.type === 'planet' ? hit.id : ''
      if (hoveredSendError.value) updateSendErrorTooltipPosition()
    }
  }
  if (!dragging) return
  const dx = e.clientX - dsX
  const dy = e.clientY - dsY
  if (Math.hypot(dx, dy) > 4) dragMoved = true
  if (!dragMoved) return
  targetCam.x = csX - dx / cam.zoom
  targetCam.y = csY - dy / cam.zoom
  syncCameraIfPaused()
}

function onPointerLeave() {
  pointerInside = false
  hoveredRef = null
  hoveredFailedPlanetId.value = ''
  hoveringEntity.value = false
}

function onPointerCancel(e: PointerEvent) {
  activePointers.delete(e.pointerId)
  if (activePointers.size < 2) pinching = false
  if (activePointers.size === 0) dragging = false
}

function onPointerUp(e: PointerEvent) {
  const tracked = activePointers.delete(e.pointerId)
  if (e.button !== 0 || !tracked) return
  if (pinching) {
    if (activePointers.size === 1) {
      const [rem] = activePointers.values()
      pinching = false
      dragging = true
      dsX = rem.x
      dsY = rem.y
      csX = targetCam.x
      csY = targetCam.y
    } else if (activePointers.size === 0) {
      pinching = false
      dragging = false
    }
    return
  }

  dragging = false
  if (dragMoved || !canvasEl.value) return
  const rect = canvasEl.value.getBoundingClientRect()
  const sx = e.clientX - rect.left
  const sy = e.clientY - rect.top
  const hit = hitTest(sx, sy)
  if (!hit) {
    const point = screenToWorld(sx, sy)
    if (isPointOnDebrisArc(point.x, point.y)) {
      openHistory(point, canvasEl.value)
      return
    }
    if (popoverOpen.value) closePopover()
    if (historyOpen.value) closeHistory()
    return
  }
  selectCanvasBody(
    { type: hit.type, id: hit.id, parentId: hit.parentId },
    { focusInput: true, trigger: canvasEl.value, hitPos: { x: hit.x, y: hit.y } },
  )
}

function onDoubleClick(e: MouseEvent) {
  if (e.button !== 0 || !canvasEl.value) return
  const rect = canvasEl.value.getBoundingClientRect()
  const hit = hitTest(e.clientX - rect.left, e.clientY - rect.top)
  if (!hit) {
    const point = screenToWorld(e.clientX - rect.left, e.clientY - rect.top)
    if (isPointOnDebrisArc(point.x, point.y)) return
    focusCamera('overview')
    return
  }
  targetCam.x = hit.x
  targetCam.y = hit.y
  targetCam.zoom = hit.type === 'star' ? 1.68 : 2.15
  if (hit.type === 'star') activeCameraId.value = hit.id
  syncCameraIfPaused()
}

function onWheel(e: WheelEvent) {
  if (!canvasEl.value) return
  const rect = canvasEl.value.getBoundingClientRect()
  const sx = e.clientX - rect.left
  const sy = e.clientY - rect.top
  const before = screenToWorld(sx, sy)
  const nextZ = Math.max(0.52, Math.min(3.5, targetCam.zoom * (e.deltaY < 0 ? 1.12 : 0.89)))
  targetCam.zoom = nextZ
  targetCam.x = before.x - (sx - viewW / 2) / nextZ
  targetCam.y = before.y - (sy - viewH / 2) / nextZ
  syncCameraIfPaused()
}

function onKeyDown(e: KeyboardEvent) {
  if (e.key === 'Escape') handleMobileBack()
}

function tick(now: number) {
  const frameMs = now - lastTs
  const dt = Math.min(0.05, frameMs / 1000)
  lastTs = now
  const anim = !motionPaused.value
  const arc = debrisArc.value

  if (anim) {
    clock += dt
    gatePingTimer += dt

    cam.x += (targetCam.x - cam.x) * Math.min(1, dt * 8.5)
    cam.y += (targetCam.y - cam.y) * Math.min(1, dt * 8.5)
    cam.zoom += (targetCam.zoom - cam.zoom) * Math.min(1, dt * 8.5)

    const lockedPlanet = popoverOpen.value && (selectedType.value === 'planet' || selectedType.value === 'moon')
      ? activePlanet.value
      : undefined

    // 1. 恒星冷启动波、悬停缩放、以及 Agent 轨道弹簧换轨与极慢速选中公转
    for (const s of stars.value) {
      if (s.online && s.bootWave > 0) {
        s.bootWave += dt * 1.45
        if (s.bootWave >= 1) s.bootWave = 0
      }
      if (s.online) {
        const sHoverTarget = hoveredRef?.type === 'star' && hoveredRef.id === s.id ? 1.1 : 1
        s.hoverScale += (sHoverTarget - s.hoverScale) * Math.min(1, dt * 12)
        const lockedRun = lockedPlanet?.kind === 'run' && lockedPlanet.starId === s.id
        s.runPhase += 0.15 * (lockedRun ? 0.08 : 1) * dt
      }

      for (const orb of s.agentOrbits) {
        if (!s.online) continue
        const acc = (orb.targetR - orb.r) * 78 - orb.rVel * 12.5
        orb.rVel += acc * dt
        orb.r += orb.rVel * dt
        if (Math.abs(orb.targetR - orb.r) < 0.05 && Math.abs(orb.rVel) < 0.05) {
          orb.r = orb.targetR
          orb.rVel = 0
        }

        if (orb.sweep > 0) {
          orb.sweep += dt * 1.35
          if (orb.sweep >= 1) orb.sweep = 0
        }

        const isLockedOrbit = lockedPlanet?.kind !== 'run'
          && lockedPlanet?.starId === s.id && lockedPlanet.provider === orb.provider
        const speedMul = isLockedOrbit ? 0.08 : 1
        orb.phase += orb.speed * speedMul * dt
      }
    }

    // 2. 同轨星体弹簧平分、命中回弹与卫星运动
    syncEqualSpacing(stars.value, planets.value)
    for (const p of planets.value) {
      const star = stars.value.find(s => s.id === p.starId)
      if (p.kind !== 'run' && !star?.online) continue
      const angDiff = shortestAngleDelta(p.angle, p.targetAngle)
      p.angleVel += (angDiff * 72 - p.angleVel * 13) * dt
      p.angle += p.angleVel * dt

      if (p.birth < 1) p.birth = Math.min(1, p.birth + dt * 3.2)
      if (p.hitPop > 0) p.hitPop = Math.max(0, p.hitPop - dt * 3.2)
      p.recoilX *= Math.pow(0.001, dt)
      p.recoilY *= Math.pow(0.001, dt)

      const pHoverTarget = hoveredRef?.type === 'planet' && hoveredRef.id === p.id ? 1.18 : 1
      p.hoverScale += (pHoverTarget - p.hoverScale) * Math.min(1, dt * 14)

      const isLockedMoonOwner = popoverOpen.value && selectedType.value === 'moon' && selectedParentId.value === p.id
      if (star?.online) {
        const moonRunMul = isLockedMoonOwner ? 0.06 : 1
        const moonIdleMul = isLockedMoonOwner ? 0.1 : 1
        p.moonPhaseRun += 1.45 * moonRunMul * dt
        p.moonPhaseIdle += 0.3 * moonIdleMul * dt
      }

      for (let i = p.moons.length - 1; i >= 0; i--) {
        const m = p.moons[i]
        if (m.birth < 1) m.birth = Math.min(1, m.birth + dt * 2.5)
        if (m.orbitDraw < 1) m.orbitDraw = Math.min(1, m.orbitDraw + dt * 2.2)
        m.r += (m.targetR - m.r) * Math.min(1, dt * 6.5)

        const mDiff = shortestAngleDelta(m.angle, m.targetAngle)
        m.angleVel += (mDiff * 80 - m.angleVel * 14) * dt
        m.angle += m.angleVel * dt

        if (star?.online && m.status === 'running') {
          m.pingPhase += dt * 0.85
        }
        const mHoverTarget = hoveredRef?.type === 'moon' && hoveredRef.id === m.id ? 1.25 : 1
        m.hoverScale += (mHoverTarget - m.hoverScale) * Math.min(1, dt * 14)

        if (m.returning) {
          m.retT += dt * 1.75
          if (m.retT >= 1) {
            const pp = getPlanetPosition(stars.value, p)
            p.hitPop = 0.75
            spawnRipple(pp.x, pp.y, palette.moonBlue, 18)
            emitImpactSparks(pp.x, pp.y, Math.cos(m.retStartAngle), Math.sin(m.retStartAngle), palette.moonBlue, 4)
            p.moons.splice(i, 1)
            syncEqualSpacing(stars.value, planets.value)
            bumpUi()
          }
        }
      }
    }

    // Client & Core 回弹与悬停缩放
    client.value.recoilX *= Math.pow(0.001, dt)
    client.value.recoilY *= Math.pow(0.001, dt)
    if (client.value.pulse > 0) client.value.pulse = Math.max(0, client.value.pulse - dt * 2.5)
    if (client.value.muzzleFlash > 0) client.value.muzzleFlash = Math.max(0, client.value.muzzleFlash - dt * 5.6)
    const cHoverTarget = hoveredRef?.type === 'client' ? 1.12 : 1
    client.value.hoverScale += (cHoverTarget - client.value.hoverScale) * Math.min(1, dt * 14)

    core.value.recoilX *= Math.pow(0.001, dt)
    core.value.recoilY *= Math.pow(0.001, dt)
    if (core.value.pulse > 0) core.value.pulse = Math.max(0, core.value.pulse - dt * 2.4)
    if (core.value.muzzleFlash > 0) core.value.muzzleFlash = Math.max(0, core.value.muzzleFlash - dt * 5.4)
    const kHoverTarget = hoveredRef?.type === 'core' ? 1.12 : 1
    core.value.hoverScale += (kHoverTarget - core.value.hoverScale) * Math.min(1, dt * 14)

    // 待批 Gate 定时脉冲弹（经 Core 中继至 Client）
    if (gatePingTimer >= 3.4) {
      gatePingTimer = 0
      openGates.value.forEach((gp, idx) => {
        window.setTimeout(() => {
          if (mounted && !motionPaused.value && gp.status === 'gate' && gp.gate?.state === 'open') {
            fireBullet({
              kind: 'gatePing',
              fromPt: getPlanetPosition(stars.value, gp),
              toCore: true,
              color: palette.warn,
              bend: 0.22,
              speed: 1.5,
              relay: { kind: 'gatePing', toClient: true, color: palette.warn, bend: 0.16 },
            })
          }
        }, idx * 450)
      })
    }

    // 3. 抛物线变速子弹推进
    for (let i = bullets.length - 1; i >= 0; i--) {
      const b = bullets[i]
      const toPt = resolveBulletTarget(b, stars.value, planets.value, core.value, client.value)
      if (!toPt) {
        bullets.splice(i, 1)
        continue
      }

      const trace = promptTracers.get(b)
      if (trace) {
        const receipt = fleet.getPromptDeliveryReceipt(trace.sessionKey, trace.requestId)
        const pending = receipt !== 'sent'
        if (receipt === 'failed' || receipt === 'unknown' || (pending && (
          Date.now() >= trace.expiresAt
          || (!fleet.outbox.some(item => item.id === trace.requestId && item.sessionKey === trace.sessionKey)
            && !(fleet.messagesBySession[trace.sessionKey] ?? []).some(m => m.role === 'user' && m.requestId === trace.requestId))
        ))) {
          bullets.splice(i, 1)
          continue
        }

        if (!b.toCore && pending && b.u + b.speed * dt >= PROMPT_TRACER_HOLD_PROGRESS) {
          b.u = PROMPT_TRACER_HOLD_PROGRESS
          b.stalled = true
          const point = parabolaPoint(b.fromPt, toPt, b.bend, bulletEase(b.u))
          const drift = Math.sin(clock * 3.2) * 1.6
          b.trail = [{ x: point.x + drift, y: point.y + drift * 0.5 }]
          continue
        }
        if (b.stalled) {
          b.stalled = false
          b.reigniteT = 0.12
          b.speed = 2.05
        }
      }

      if (b.reigniteT > 0) {
        b.reigniteT = Math.max(0, b.reigniteT - dt)
        continue
      }

      const { hit } = advanceTracerBullet(b, toPt, dt)
      if (import.meta.env.DEV) {
        const dbg = (window as any).__uniDebug
        if (dbg.firstAdvance.length < 5) {
          dbg.firstAdvance.push([b.u, b.trail.length])
        }
      }
      if (hit) {
        onBulletHit(b)
        bullets.splice(i, 1)
      }
    }
    if (import.meta.env.DEV) {
      ;(window as any).__uniDebug.bulletsNow = bullets.length
    }

    // 4. 更新微粒与冲击环
    for (let i = sparks.length - 1; i >= 0; i--) {
      const sp = sparks[i]
      sp.life -= dt
      if (sp.life <= 0) {
        sparks.splice(i, 1)
        continue
      }
      if (sp.kind === 'accrete' && sp.targetX !== undefined && sp.targetY !== undefined) {
        sp.x += (sp.targetX - sp.x) * Math.min(1, dt * 10)
        sp.y += (sp.targetY - sp.y) * Math.min(1, dt * 10)
      } else {
        sp.x += sp.vx * dt
        sp.y += sp.vy * dt
        sp.vx *= Math.pow(0.06, dt)
        sp.vy *= Math.pow(0.06, dt)
      }
    }

    for (let i = ripples.length - 1; i >= 0; i--) {
      const rp = ripples[i]
      rp.r += (rp.maxR - rp.r) * Math.min(1, dt * 6.5)
      rp.alpha -= dt * 1.7
      if (rp.alpha <= 0) ripples.splice(i, 1)
    }

    // 5. 鼠标点阵扭曲场 & 选中锁焦推进
    if (selectionAnim < 1) {
      selectionAnim = Math.min(1, selectionAnim + dt * 4.2)
    }
    const targetStrength = pointerInside ? 1 : 0
    pointerField.strength += (targetStrength - pointerField.strength) * Math.min(1, dt * 6.5)
    pointerField.x += (rawPointerX - pointerField.x) * Math.min(1, dt * 11)
    pointerField.y += (rawPointerY - pointerField.y) * Math.min(1, dt * 11)
  }

  let hoveringArc = false
  if (pointerInside && !dragging && !pinching && !hoveredRef) {
    const point = screenToWorld(rawPointerX, rawPointerY)
    hoveringArc = isPointOnDebrisArc(point.x, point.y)
  }
  hoveringEntity.value = Boolean(hoveredRef) || hoveringArc
  if (anim) {
    const hoverStep = frameMs / 200
    arcHoverProgress = Math.max(0, Math.min(1, arcHoverProgress + (hoveringArc ? hoverStep : -hoverStep)))
  }
  const hover = arcHoverProgress * arcHoverProgress * (3 - 2 * arcHoverProgress)
  const activeSelection: RenderSelection = popoverOpen.value
    ? { type: selectedType.value, id: selectedId.value }
    : { type: 'client', id: '' }
  stepPlanetTitleVisibility(
    planetTitleVisibility,
    stars.value,
    planets.value,
    cam.zoom,
    activeSelection,
    hoveredRef,
    Math.max(0, Math.min(50, frameMs)),
    !anim,
  )
  const ctx = hasNodes.value || arc.count > 0 ? canvasEl.value?.getContext('2d') : null
  if (ctx) {
    renderUniverseFrame(
      ctx,
      viewW,
      viewH,
      dpr,
      cam,
      clock,
      palette,
      stars.value,
      planets.value,
      client.value,
      core.value,
      bullets,
      ripples,
      sparks,
      activeSelection,
      hoveredRef,
      pointerField,
      selectionAnim,
      arc.count > 0 ? { ...arc, hover } : undefined,
      sessionSendStates,
      planetTitleVisibility,
    )
  }

  if (panelOpen.value) {
    updatePopoverPosition()
  }
  if (hoveredSendError.value) {
    updateSendErrorTooltipPosition()
  }

  rafId = requestAnimationFrame(tick)
}

onMounted(() => {
  mounted = true
  palette = readStudioloPalette()
  isDarkPalette.value = Boolean(palette.isDark)
  resizeCanvas()
  loadUniverseData(true, true)
  seedReplyTurnTracker()
  syncPromptVisuals()
  scheduleActivityExpiry()
  document.addEventListener('visibilitychange', syncRunPolling)
  syncRunPolling()
  if (desktopPlatform() === 'web') {
    if (!hasNodes.value && !fleet.nodesLoading) void fleet.loadNodes()
    fleet.connectSocket()
  }

  if (viewportEl.value) {
    resizeObserver = new ResizeObserver(resizeCanvas)
    resizeObserver.observe(viewportEl.value)
  }
  themeObserver = new MutationObserver(() => {
    palette = readStudioloPalette()
    isDarkPalette.value = Boolean(palette.isDark)
  })
  themeObserver.observe(document.documentElement, {
    attributes: true,
    attributeFilter: ['data-theme', 'data-mode', 'class', 'style'],
  })
  window.addEventListener('keydown', onKeyDown)

  lastTs = performance.now()
  rafId = requestAnimationFrame(tick)
})

watch(() => fleet.coreWorkspaceRoute, () => {
  stopLoadingRunDetails()
  runDetails.clear()
  listedRuns.value = []
  closeHistory(false)
  decidingGates.clear()
  submittedGates.clear()
  clearAllSessionGateStates()
  clearAllSessionSendStates()
  bullets.length = 0
  resetReplyTurnTracker(replyTurnTracker)
  lastPromptSentAt.clear()
  seedReplyTurnTracker()
  planetTitleVisibility.clear()
  clearHighlightedTask()
  confirmingCancelRunId.value = ''
  cancelingRuns.clear()
  cancelRunErrors.clear()
  retryingRuns.clear()
  retryingTasks.clear()
  retryRunErrors.clear()
  releaseSessionOpen?.()
  if (mounted) {
    syncRunPolling()
  }
})

function handleMobileBack(): boolean {
  if (!panelOpen.value) return false
  if (popoverOpen.value) closePopover()
  if (historyOpen.value) closeHistory()
  return true
}

defineExpose({ handleMobileBack })

onUnmounted(() => {
  mounted = false
  document.removeEventListener('visibilitychange', syncRunPolling)
  stopRunPolling()
  stopLoadingRunDetails()
  window.clearTimeout(expiryTimer)
  clearAllSessionGateStates()
  clearAllSessionSendStates()
  resetReplyTurnTracker(replyTurnTracker)
  lastPromptSentAt.clear()
  planetTitleVisibility.clear()
  clearHighlightedTask()
  releaseSessionOpen?.()
  cancelAnimationFrame(rafId)
  resizeObserver?.disconnect()
  themeObserver?.disconnect()
  window.removeEventListener('keydown', onKeyDown)
})
</script>

<template>
  <div ref="viewportEl" class="universe-stage" :class="{ 'is-mobile': mobile }">
    <canvas
      v-show="hasNodes || debrisArc.count > 0"
      ref="canvasEl"
      class="universe-canvas"
      :class="{ 'is-pointer': hoveringEntity }"
      :tabindex="hasNodes || debrisArc.count > 0 ? 0 : undefined"
      :aria-label="debrisArc.count > 0 ? `空间视图，按 Tab 选择星体，回车打开历史 · ${debrisArc.count}` : '空间视图，按 Tab 选择星体'"
      @pointerdown="onPointerDown"
      @pointermove="onPointerMove"
      @pointerup="onPointerUp"
      @pointercancel="onPointerCancel"
      @pointerleave="onPointerLeave"
      @dblclick="onDoubleClick"
      @contextmenu.prevent
      @wheel.prevent="onWheel"
      @keydown.tab="onCanvasTab"
      @keydown.enter.prevent="onCanvasActivateKey"
      @keydown.space.prevent="onCanvasActivateKey"
    />
    <div v-if="!hasNodes" class="universe-empty">
      <p v-if="fleet.nodesLoading" role="status">正在加载节点…</p>
      <template v-else-if="fleet.nodesLoadFailed">
        <p role="status">节点列表加载失败</p>
        <button type="button" class="sp-btn sp-btn--primary" @click="fleet.loadNodes()">重试加载节点</button>
      </template>
      <template v-else>
        <p>{{ fleet.coreWorkspaceRoute ? '还没有接入任何节点' : '节点连接尚未就绪' }}</p>
        <button type="button" class="sp-btn sp-btn--primary" @click="emit('navigate', 'Devices')">前往设备页接入节点</button>
      </template>
    </div>

    <!-- 左上角极简视角浮片 -->
    <div v-if="stars.length" class="hud-tl">
      <div class="hud-pill hud-pill--cams" role="group" aria-label="视角聚焦">
        <button type="button" :class="{ active: activeCameraId === 'overview' }" @click="focusCamera('overview')">全景</button>
        <button
          v-for="s in stars"
          :key="s.id"
          type="button"
          :class="{ active: activeCameraId === s.id, 'is-offline': !s.online }"
          @click="focusCamera(s.id)"
        >
          {{ s.name }}
        </button>
      </div>
    </div>

    <!-- 左下角极简缩放与动效开关（手机端打开底卡时避让） -->
    <div v-if="hasNodes && !(mobile && panelOpen)" class="hud-bl">
      <div class="hud-pill">
        <button type="button" aria-label="缩小" @click="adjustCameraZoom(0.82)">−</button>
        <button type="button" aria-label="全景居中" @click="focusCamera('overview')">◎</button>
        <button type="button" aria-label="放大" @click="adjustCameraZoom(1.22)">+</button>
        <span class="hud-pill__sep" aria-hidden="true" />
        <button
          type="button"
          class="hud-pill__motion"
          :aria-pressed="motionPaused"
          @click="motionPaused = !motionPaused"
        >
          {{ motionPaused ? '恢复动效' : '暂停动效' }}
        </button>
      </div>
    </div>

    <!-- 右下角待批 Gate 定位点（仅存在待批项且未遮挡手机底卡时出现） -->
    <button
      v-if="openGates.length > 0 && !(mobile && panelOpen)"
      ref="gateHudBtnEl"
      type="button"
      class="hud-br-gate is-warn"
      :title="`定位待批 Gate (${openGates.length})`"
      :aria-label="`定位待批 Gate (${openGates.length})`"
      @click="focusNextGate(gateHudBtnEl, 'gate-hud')"
    >
      <span class="hud-br-gate__dot" />
    </button>

    <div
      v-if="hoveredSendError"
      class="planet-send-tooltip"
      role="tooltip"
      :style="sendErrorTooltipStyle"
    >
      {{ hoveredSendError.message }}
    </div>

    <!-- 点选星体就地轻卡片（桌面端沿径向外侧弹性浮现；手机端贴底部 TabBar 上方滑出） -->
    <Transition :name="mobile ? 'sp-sheet' : 'sp-pop'">
      <section
        v-if="panelOpen"
        ref="popoverEl"
        class="star-popover"
        :class="{ 'is-mobile': mobile, 'star-popover--history': historyOpen }"
        :style="mobile ? undefined : popoverStyle"
        role="dialog"
        :aria-label="historyOpen ? '历史' : '星体详情'"
        @pointerdown.stop
      >
        <template v-if="historyOpen">
          <header class="sp-head">
            <div class="sp-head__copy sp-title">历史 · {{ historyEntries.length }}</div>
            <button type="button" class="sp-icon-btn" aria-label="关闭历史" @click="closeHistory()"><OpusIcon name="x" /></button>
          </header>
          <div class="sp-history-filters" role="group" aria-label="历史筛选">
            <button
              v-for="filter in historyFilters" :key="filter.id"
              type="button" class="sp-btn"
              :class="{ 'sp-btn--primary': historyFilter === filter.id }"
              :aria-pressed="historyFilter === filter.id"
              @click="setHistoryFilter(filter.id)"
            >{{ filter.label }}</button>
          </div>
          <ul v-if="filteredHistory.length" class="sp-history-list">
            <li v-for="entry in filteredHistory.slice(0, 100)" :key="entry.key">
              <div class="sp-history-head" :class="{ 'is-expanded': entry.run && expandedHistoryRunId === entry.run.id }">
                <button
                  type="button" class="sp-history-row"
                  :aria-expanded="entry.run ? expandedHistoryRunId === entry.run.id : undefined"
                  @click="entry.run ? toggleHistoryRun(entry.run) : fleet.openNotifiedSession(entry.key)"
                >
                  <span class="sp-history-title">
                    <span
                      v-if="entry.run && hasPendingGate(entry.run)"
                      class="sp-dot sp-history-gate-dot"
                      :title="`${gateStatusLabel(entry.run)} (${entry.run.pendingGates?.length || 1})`"
                      :aria-label="gateStatusLabel(entry.run)"
                    />
                    <span class="sp-title" :title="entry.title">{{ entry.title }}</span>
                  </span>
                  <span
                    class="sp-run-status"
                    :class="{
                      'is-warn': entry.run && hasPendingGate(entry.run),
                      'is-ok': entry.run?.status === 'succeeded' && !hasPendingGate(entry.run),
                      'is-failed': entry.run?.status === 'failed' && !hasPendingGate(entry.run),
                    }"
                  >
                    {{ entry.run ? (hasPendingGate(entry.run) ? gateStatusLabel(entry.run) : orchStatusLabels[entry.run.status]) : '—' }}
                  </span>
                  <span class="sp-history-time">{{ formatHistoryTime(entry.activityAt) }}</span>
                </button>
                <div
                  v-if="entry.run && (isActiveRun(entry.run) || cancelingRuns.has(entry.run.id))"
                  class="sp-history-cancel"
                >
                  <button
                    v-if="cancelingRuns.has(entry.run.id)"
                    type="button"
                    class="sp-btn sp-btn--danger sp-btn--xs"
                    disabled
                  >取消中…</button>
                  <button
                    v-else-if="confirmingCancelRunId !== entry.run.id"
                    type="button"
                    class="sp-btn sp-btn--danger sp-btn--xs"
                    @click="startCancelRun(entry.run.id)"
                  >取消</button>
                </div>
              </div>
              <div
                v-if="entry.run && confirmingCancelRunId === entry.run.id && isActiveRun(entry.run)"
                class="sp-history-confirm"
              >
                <span class="sp-cancel-confirm__label">确认取消该 Run？</span>
                <div class="sp-gate__btns">
                  <button type="button" class="sp-btn sp-btn--danger sp-btn--xs" @click="submitCancelRun(entry.run.id)">确认取消</button>
                  <button type="button" class="sp-btn sp-btn--xs" @click="cancelCancelConfirm">返回</button>
                </div>
              </div>
              <div v-if="entry.run && cancelRunErrors.get(entry.run.id)" class="sp-inline-error sp-history-error" role="alert">
                {{ cancelRunErrors.get(entry.run.id) }}
              </div>
              <div v-if="entry.run && expandedHistoryRunId === entry.run.id" class="sp-history-details">
                <div v-if="!runHasDetails(entry.run)" class="sp-sub" aria-live="polite">
                  <template v-if="failedRunDetails.has(entry.run.id)">
                    加载任务失败 <button type="button" class="sp-btn" @click="loadRunDetail(entry.run)">重试</button>
                  </template>
                  <template v-else>加载任务…</template>
                </div>
                <ul v-else-if="expandedHistoryRunRows.length" class="sp-run-tasks sp-history-tasks">
                  <li v-for="row in expandedHistoryRunRows" :key="row.key" class="sp-run-task__row">
                    <span class="sp-run-task__key" :title="row.tooltip">{{ row.title }}</span>
                    <span v-if="row.gate" class="sp-run-status is-warn" :title="row.gate.summary">{{ row.gate.workerQuestion !== undefined ? '等待答复' : '等待审批' }}</span>
                    <span v-else-if="row.task" class="sp-run-status" :class="{ 'is-ok': row.task.status === 'succeeded', 'is-failed': row.task.status === 'failed' }">
                      {{ orchStatusLabels[row.task.status] ?? row.task.status }}
                    </span>
                    <button v-if="row.task" type="button" class="sp-btn" :disabled="openingSession || !row.task.sessionId" @click="openRunSession(row.task)">打开会话</button>
                    <button
                      v-if="row.task && isRetryableTask(row.task)"
                      type="button"
                      class="sp-btn sp-btn--xs"
                      :disabled="retryingTasks.has(row.task.id!) || retryingRuns.has(entry.run.id)"
                      @click="submitRetryTask(entry.run.id, row.task.id!)"
                    >{{ retryingTasks.has(row.task.id!) ? '重跑中…' : '重跑' }}</button>
                    <OrchExecutionReceipt v-if="row.task?.execution" :receipt="row.task.execution" />
                    <WorkerQuestionForm v-if="row.gate && row.gate.workerQuestion !== undefined"
                      :key="row.gate.id" :id="row.gate.id" :summary="row.gate.summary" :question="row.gate.workerQuestion"
                      @refresh="refreshRuns(entry.run.id)" />
                    <div v-else-if="row.gate" class="sp-gate__btns">
                      <button
                        type="button"
                        class="sp-btn sp-btn--primary"
                        :disabled="decidingGates.has(row.gate.id) || submittedGates.has(row.gate.id)"
                        @click="resolveRunGate(entry.run.id, row.gate.id, 'approve')"
                      >批准</button>
                      <button
                        type="button"
                        class="sp-btn"
                        :disabled="decidingGates.has(row.gate.id) || submittedGates.has(row.gate.id)"
                        @click="resolveRunGate(entry.run.id, row.gate.id, 'deny')"
                      >拒绝</button>
                    </div>
                  </li>
                </ul>
                <div v-else class="sp-sub">暂无任务详情</div>
                <div
                  v-if="runHasDetails(entry.run) && (hasRetryableTasks(entry.run) || retryingRuns.has(entry.run.id))"
                  class="sp-run-actions"
                >
                  <button
                    type="button"
                    class="sp-btn sp-btn--primary sp-btn--xs"
                    :disabled="retryingRuns.has(entry.run.id) || cancelingRuns.has(entry.run.id)"
                    @click="submitRetryRun(entry.run.id)"
                  >{{ retryingRuns.has(entry.run.id) ? '重跑中…' : '重跑失败任务' }}</button>
                </div>
                <div v-if="retryRunErrors.get(entry.run.id)" class="sp-inline-error" role="alert">
                  {{ retryRunErrors.get(entry.run.id) }}
                </div>
              </div>
            </li>
          </ul>
          <div v-else class="sp-sub">没有符合筛选条件的记录</div>
          <div v-if="filteredHistory.length > 100" class="sp-sub">仅显示最近 100 条</div>
        </template>

        <template v-else-if="activeRun && activePlanet && (selectedType === 'planet' || selectedType === 'moon')">
          <header class="sp-head">
            <span class="sp-run-glyph"><OpusIcon name="branch" /></span>
            <div class="sp-head__copy">
              <div class="sp-title" :title="`Run · ${activeRun.title}`">{{ activePlanet.title }}</div>
            </div>
            <span class="sp-run-status" :class="{ 'is-warn': activePlanet.status === 'gate' }">
              {{ activePlanet.status === 'gate' ? gateStatusLabel(activeRun) : orchStatusLabels[activeRun.status] }}
            </span>
            <button type="button" class="sp-icon-btn" aria-label="关闭" @click="closePopover()"><OpusIcon name="x" /></button>
          </header>

          <div v-if="!activeRunHasDetails" class="sp-sub" aria-live="polite">
            <template v-if="failedRunDetails.has(activeRun.id)">
              加载任务失败 <button type="button" class="sp-btn" @click="loadRunDetail(activeRun)">重试</button>
            </template>
            <template v-else>加载任务…</template>
          </div>
          <div v-else-if="activeRun.tasks.length" class="sp-sub">任务 {{ activeRun.tasks.length }} 个 · 尝试 {{ activeRunAttempts }} 次</div>
          <div v-else class="sp-sub">暂无任务详情</div>
          <ul v-if="activeRunRows.length" class="sp-run-tasks">
            <li
              v-for="row in activeRunRows"
              :key="row.key"
              class="sp-run-task__row"
              :class="{ 'is-highlighted': Boolean(row.task && highlightedTaskKey === row.task.key) }"
              :data-task-key="row.task?.key"
            >
              <span class="sp-run-task__key" :title="row.task?.title">{{ row.title }}</span>
              <span v-if="row.gate" class="sp-run-status is-warn" :title="row.gate.summary">{{ row.gate.workerQuestion !== undefined ? '等待答复' : '等待审批' }}</span>
              <span v-else-if="row.task" class="sp-run-status" :class="{ 'is-ok': row.task.status === 'succeeded', 'is-failed': row.task.status === 'failed' }">
                {{ orchStatusLabels[row.task.status] ?? row.task.status }}
              </span>
              <button v-if="row.task?.sessionId" type="button" class="sp-btn" :disabled="openingSession" @click="openRunSession(row.task)">打开会话</button>
              <button
                v-if="row.task && isRetryableTask(row.task)"
                type="button"
                class="sp-btn sp-btn--xs"
                :disabled="retryingTasks.has(row.task.id!) || retryingRuns.has(activeRun.id)"
                @click="submitRetryTask(activeRun.id, row.task.id!)"
              >{{ retryingTasks.has(row.task.id!) ? '重跑中…' : '重跑' }}</button>
              <OrchExecutionReceipt v-if="row.task?.execution" :receipt="row.task.execution" />
              <WorkerQuestionForm v-if="row.gate && row.gate.workerQuestion !== undefined"
                :key="row.gate.id" :id="row.gate.id" :summary="row.gate.summary" :question="row.gate.workerQuestion"
                @refresh="refreshRuns(activeRun.id)" />
              <div v-else-if="row.gate" class="sp-gate__btns">
                <button type="button" class="sp-btn sp-btn--primary" :disabled="decidingGates.has(row.gate.id) || submittedGates.has(row.gate.id)" @click="resolveRunGate(activeRun.id, row.gate.id, 'approve')">批准</button>
                <button type="button" class="sp-btn" :disabled="decidingGates.has(row.gate.id) || submittedGates.has(row.gate.id)" @click="resolveRunGate(activeRun.id, row.gate.id, 'deny')">拒绝</button>
              </div>
            </li>
          </ul>
          <div
            v-if="isActiveRun(activeRun) || cancelingRuns.has(activeRun.id) || hasRetryableTasks(activeRun) || retryingRuns.has(activeRun.id)"
            class="sp-run-actions"
          >
            <button
              v-if="hasRetryableTasks(activeRun) || retryingRuns.has(activeRun.id)"
              type="button"
              class="sp-btn sp-btn--primary"
              :disabled="retryingRuns.has(activeRun.id) || cancelingRuns.has(activeRun.id)"
              @click="submitRetryRun(activeRun.id)"
            >{{ retryingRuns.has(activeRun.id) ? '重跑中…' : '重跑失败任务' }}</button>
            <template v-if="isActiveRun(activeRun) || cancelingRuns.has(activeRun.id)">
              <template v-if="confirmingCancelRunId === activeRun.id && !cancelingRuns.has(activeRun.id)">
                <span class="sp-cancel-confirm__label">确认取消该 Run？</span>
                <div class="sp-gate__btns">
                  <button type="button" class="sp-btn sp-btn--danger" @click="submitCancelRun(activeRun.id)">确认取消</button>
                  <button type="button" class="sp-btn" @click="cancelCancelConfirm">返回</button>
                </div>
              </template>
              <button
                v-else
                type="button"
                class="sp-btn sp-btn--danger"
                :disabled="cancelingRuns.has(activeRun.id)"
                @click="startCancelRun(activeRun.id)"
              >{{ cancelingRuns.has(activeRun.id) ? '取消中…' : '取消' }}</button>
            </template>
          </div>
          <div v-if="retryRunErrors.get(activeRun.id)" class="sp-inline-error" role="alert">
            {{ retryRunErrors.get(activeRun.id) }}
          </div>
          <div v-if="cancelRunErrors.get(activeRun.id)" class="sp-inline-error" role="alert">
            {{ cancelRunErrors.get(activeRun.id) }}
          </div>
        </template>

        <template v-else-if="selectedType === 'planet' && activePlanet && activeStar">
          <header class="sp-head">
            <span class="sp-dot" :style="{ background: providerColor(activePlanet.provider) }" />
            <div class="sp-head__copy">
              <div class="sp-title" :title="activePlanet.title || activePlanet.name">{{ activePlanet.title || activePlanet.name }}</div>
              <div class="sp-sub">{{ activePlanet.name }}<template v-if="activePlanet.status === 'running'"> · 运行中</template> · {{ activeStar.name }} · {{ activeOrbit?.requests ?? 0 }} req</div>
            </div>
            <button v-if="activePlanet.realSessionKey" type="button" class="sp-icon-btn" title="进入 Agent 对话页" aria-label="进入 Agent 对话页" @click="openInRealChat">
              <OpusIcon name="external" />
            </button>
            <button type="button" class="sp-icon-btn" title="关闭" aria-label="关闭" @click="closePopover()">
              <OpusIcon name="x" />
            </button>
          </header>

          <div v-if="activePlanet.status === 'gate' && activePlanet.gate?.state === 'open'" class="sp-gates">
            <div v-for="gate in activePlanet.gates" :key="gate.id" class="sp-gate">
              <div class="sp-gate__title">⚠ {{ gate.label }}</div>
              <div class="sp-gate__cmd">{{ gate.command }}</div>
              <template v-if="gate.id === activePlanet.gate.id">
                <div
                  v-if="sessionGateStates.has(gate.id)"
                  class="sp-gate__status"
                  :class="{ 'is-pending': isSessionGateSubmitting(gate.id), 'is-error': !isSessionGateSubmitting(gate.id) }"
                  aria-live="polite"
                >
                  <span v-if="isSessionGateSubmitting(gate.id)" class="sp-spinner" aria-hidden="true" />
                  <span>{{ sessionGateStatusText(gate.id) }}</span>
                </div>
                <div class="sp-gate__btns">
                  <button
                    type="button"
                    class="sp-btn sp-btn--primary"
                    :disabled="isSessionGateSubmitting(gate.id)"
                    @click="resolveGate(gate.id, true)"
                  >批准放行</button>
                  <button
                    type="button"
                    class="sp-btn"
                    :disabled="isSessionGateSubmitting(gate.id)"
                    @click="resolveGate(gate.id, false)"
                  >拒绝</button>
                </div>
              </template>
            </div>
          </div>

          <div v-else class="sp-summary">
            <span v-if="!latestMessages.length" class="sp-summary__text">{{ activePlanet.realSessionKey ? '暂无消息历史' : '该 Agent 暂无会话' }}</span>
            <div v-for="(msg, i) in latestMessages" :key="i" class="sp-summary__line">
              <span class="sp-summary__role">{{ msg.role === 'user' ? '你' : (msg.tool || 'Agent') }}</span>
              <span class="sp-summary__text">{{ msg.text }}</span>
            </div>
          </div>

          <div
            v-if="activePlanet.realSessionKey && activeSendState?.status === 'pending'"
            class="sp-send-status is-pending"
            aria-live="polite"
          >
            <span class="sp-spinner" aria-hidden="true" />
            <span>已发送，等待节点确认</span>
          </div>
          <div
            v-else-if="activePlanet.realSessionKey && activeSendState?.status === 'failed'"
            ref="sendErrorEl"
            tabindex="-1"
            class="sp-send-status is-error"
            role="alert"
          >
            <div class="sp-send-status__msg">{{ activeSendState.message }}</div>
            <div class="sp-gate__btns">
              <button type="button" class="sp-btn sp-btn--primary sp-btn--xs" @click="retrySessionSend(activePlanet)">重发</button>
              <button type="button" class="sp-btn sp-btn--xs" @click="restoreSessionSendDraft(activePlanet.realSessionKey)">恢复草稿</button>
            </div>
          </div>

          <form v-if="activePlanet.realSessionKey" class="sp-composer" @submit.prevent="handleSubmitMessage">
            <input
              ref="msgInputEl"
              v-model="draftMessage"
              type="text"
              placeholder="发送指令…"
              :disabled="activeSendState?.status === 'pending'"
            />
            <button
              type="submit"
              class="sp-btn sp-btn--primary"
              aria-label="发送"
              :disabled="activeSendState?.status === 'pending' || !draftMessage.trim()"
            >↑</button>
          </form>
        </template>

        <template v-else-if="selectedType === 'moon' && activePlanet && activeMoon">
          <header class="sp-head">
            <span class="sp-dot" :style="{ background: providerColor(activeMoon.provider) }" />
            <div class="sp-head__copy">
              <div class="sp-title">{{ activeMoon.name }} · {{ activeMoon.role }}</div>
              <div class="sp-sub">隶属 {{ activePlanet.name }} · {{ activeMoon.status === 'running' ? '运行中' : '待命' }}</div>
            </div>
            <button type="button" class="sp-icon-btn" aria-label="关闭" @click="closePopover()"><OpusIcon name="x" /></button>
          </header>
          <div class="sp-row-btns">
            <button type="button" class="sp-btn sp-btn--primary" @click="recallMoon(activePlanet, activeMoon.id)">召回子代理</button>
          </div>
        </template>

        <template v-else-if="selectedType === 'star' && activeStar">
          <header class="sp-head">
            <span class="sp-dot" :style="{ background: activeStar.online ? 'var(--ok, #16803c)' : 'var(--danger, #dc2626)' }" />
            <div class="sp-head__copy">
              <div class="sp-title">{{ activeStar.fullName }}</div>
              <div class="sp-sub">{{ activeStar.online ? '节点在线' : '节点离线' }}</div>
            </div>
            <button type="button" class="sp-icon-btn" aria-label="关闭" @click="closePopover()"><OpusIcon name="x" /></button>
          </header>
          <div v-if="sortedActiveOrbits.length" class="sp-orbits">
            <button
              v-for="(orb, idx) in sortedActiveOrbits"
              :key="orb.provider"
              type="button"
              class="sp-orbit-row sp-orbit-row--btn"
              @click="focusOrbitPlanet(activeStar.id, orb.provider)"
            >
              <span class="sp-dot" :style="{ background: providerColor(orb.provider) }" />
              <span class="sp-orbit-name">{{ idx + 1 }}. {{ orb.label }}</span>
              <span class="sp-orbit-stat">{{ orb.requests }} req · {{ countPeersOnOrbit(activeStar.id, orb.provider) }} 会话</span>
            </button>
          </div>
          <footer class="sp-foot">
            <button type="button" class="sp-link" @click="focusCamera(activeStar.id)">聚焦星系</button>
            <button type="button" class="sp-link" @click="focusCamera('overview'); closePopover()">返回全景</button>
          </footer>
        </template>

        <template v-else-if="selectedType === 'core'">
          <header class="sp-head">
            <span class="sp-dot" :style="{ background: core.online ? 'var(--ok, #16803c)' : 'var(--danger, #dc2626)' }" />
            <div class="sp-head__copy">
              <div class="sp-title">Studiolo Core</div>
              <div class="sp-sub">在线 {{ stars.filter(s => s.online).length }}/{{ stars.length }} 节点{{ openGates.length ? ` · ${openGates.length} 待批` : '' }}</div>
            </div>
            <button type="button" class="sp-icon-btn" aria-label="关闭" @click="closePopover()"><OpusIcon name="x" /></button>
          </header>
          <div class="sp-orbits">
            <button
              v-for="s in stars"
              :key="s.id"
              type="button"
              class="sp-orbit-row sp-orbit-row--btn"
              @click="focusCamera(s.id); closePopover()"
            >
              <span class="sp-dot" :style="{ background: s.online ? 'var(--ok, #16803c)' : 'var(--danger, #dc2626)' }" />
              <span class="sp-orbit-name">{{ s.fullName }}</span>
              <span class="sp-orbit-stat">{{ s.online ? '在线' : '离线' }}</span>
            </button>
          </div>
          <footer v-if="openGates.length" class="sp-foot">
            <button type="button" class="sp-link" @click="focusNextGate()">处理待批 ({{ openGates.length }})</button>
          </footer>
        </template>

        <template v-else>
          <header class="sp-head">
            <span class="sp-dot" style="background:var(--accent)" />
            <div class="sp-head__copy">
              <div class="sp-title">Client</div>
              <div class="sp-sub">已连 {{ stars.filter(s => s.online).length }}/{{ stars.length }} 节点</div>
            </div>
            <button type="button" class="sp-icon-btn" aria-label="关闭" @click="closePopover()"><OpusIcon name="x" /></button>
          </header>
          <div class="sp-row-btns">
            <button type="button" class="sp-btn" @click="focusCamera('overview'); closePopover()">全景视野</button>
            <button v-if="openGates.length" type="button" class="sp-btn sp-btn--primary" @click="focusNextGate()">处理待批 ({{ openGates.length }})</button>
          </div>
        </template>
      </section>
    </Transition>
  </div>
</template>

<style scoped>
.universe-stage {
  position: relative;
  width: 100%;
  height: 100%;
  min-height: 0;
  overflow: hidden;
  background: var(--bg);
  color: var(--text);
}

.universe-canvas {
  display: block;
  width: 100%;
  height: 100%;
  touch-action: none;
  cursor: grab;
}

.universe-canvas.is-pointer {
  cursor: pointer;
}

.universe-canvas:active {
  cursor: grabbing;
}

.universe-empty {
  position: absolute;
  inset: 0;
  display: grid;
  place-content: center;
  justify-items: center;
  gap: 12px;
  text-align: center;
  pointer-events: none;
}

.universe-empty button { pointer-events: auto; }

.universe-empty p {
  margin: 0;
}

.hud-tl {
  position: absolute;
  top: 14px;
  left: 14px;
  display: flex;
  align-items: center;
  z-index: 10;
}

.hud-bl {
  position: absolute;
  left: 14px;
  bottom: 14px;
  display: flex;
  align-items: center;
  z-index: 10;
}

.hud-pill {
  display: inline-flex;
  align-items: center;
  padding: 2px;
  gap: 2px;
  border-radius: var(--r-md, 10px);
  border: 1px solid var(--line-strong);
  background: color-mix(in srgb, var(--surface) 88%, transparent);
  backdrop-filter: blur(10px);
  box-shadow: 0 2px 10px rgba(0, 0, 0, 0.05);
}

.hud-pill button {
  border: 0;
  background: transparent;
  color: var(--text-2);
  font-size: calc(12px * var(--fs, 1));
  min-width: 28px;
  height: 26px;
  padding: 0 8px;
  border-radius: 7px;
  cursor: pointer;
  transition: background 0.14s ease, color 0.14s ease;
}

.hud-pill button:hover {
  background: var(--surface-2);
  color: var(--text);
}

.hud-pill button.active {
  background: var(--surface-3);
  color: var(--text);
  font-weight: 600;
}

.hud-pill--cams button.is-offline {
  filter: grayscale(1);
  opacity: 0.6;
}

.hud-pill__sep {
  width: 1px;
  height: 14px;
  background: var(--line-strong);
  margin: 0 2px;
}

.hud-pill__motion {
  font-size: calc(11.5px * var(--fs, 1));
  padding: 0 9px;
}

.hud-br-gate {
  position: absolute;
  right: 14px;
  bottom: 14px;
  width: 32px;
  height: 32px;
  border-radius: 999px;
  border: 1px solid var(--warn, #d97706);
  background: var(--warn-soft, rgba(217, 119, 6, 0.12));
  backdrop-filter: blur(8px);
  display: grid;
  place-items: center;
  cursor: pointer;
  z-index: 10;
  box-shadow: 0 2px 10px rgba(0, 0, 0, 0.06);
}

.hud-br-gate__dot {
  width: 9px;
  height: 9px;
  border-radius: 999px;
  background: var(--warn, #d97706);
}

/* 轻卡片弹性浮现过渡（遵循 compositor-only opacity + transform） */
.sp-pop-enter-active,
.sp-pop-leave-active {
  transition: opacity 0.18s ease, transform 0.22s cubic-bezier(0.22, 1, 0.36, 1);
}

.sp-pop-enter-from,
.sp-pop-leave-to {
  opacity: 0;
  transform: scale(0.94);
}

/* 手机端底部轻弹卡过渡（仅合成层 opacity + transform） */
.sp-sheet-enter-active,
.sp-sheet-leave-active {
  transition: opacity 0.18s ease, transform 0.24s cubic-bezier(0.22, 1, 0.36, 1);
}

.sp-sheet-enter-from,
.sp-sheet-leave-to {
  opacity: 0;
  transform: translateY(18px);
}

@media (prefers-reduced-motion: reduce) {
  .sp-pop-enter-active,
  .sp-pop-leave-active,
  .sp-sheet-enter-active,
  .sp-sheet-leave-active {
    transition: opacity 0.12s ease;
  }
  .sp-pop-enter-from,
  .sp-pop-leave-to,
  .sp-sheet-enter-from,
  .sp-sheet-leave-to {
    transform: none;
  }
}

.universe-stage.is-mobile .hud-tl {
  top: 12px;
  left: 12px;
  max-width: calc(100% - 24px);
}

.universe-stage.is-mobile .hud-pill--cams {
  max-width: 100%;
  overflow-x: auto;
  scrollbar-width: none;
}

.universe-stage.is-mobile .hud-pill--cams::-webkit-scrollbar {
  display: none;
}

.universe-stage.is-mobile .hud-pill--cams button {
  white-space: nowrap;
  flex-shrink: 0;
}

.universe-stage.is-mobile .hud-bl {
  left: 12px;
  bottom: calc(88px + env(safe-area-inset-bottom));
}

.universe-stage.is-mobile .hud-br-gate {
  right: 12px;
  bottom: calc(88px + env(safe-area-inset-bottom));
}

.planet-send-tooltip {
  position: absolute;
  z-index: 24;
  max-width: min(260px, calc(100vw - 24px));
  padding: 5px 9px;
  border-radius: 8px;
  border: 1px solid color-mix(in srgb, var(--danger, #dc2626) 45%, var(--line-strong));
  background: color-mix(in srgb, var(--surface) 95%, transparent);
  color: var(--danger, #dc2626);
  backdrop-filter: blur(12px);
  box-shadow: 0 6px 20px rgba(0, 0, 0, 0.12);
  font-size: calc(11px * var(--fs, 1));
  line-height: 1.35;
  pointer-events: none;
  overflow-wrap: anywhere;
}

.star-popover {
  position: absolute;
  z-index: 25;
  width: 268px;
  max-width: calc(100vw - 28px);
  padding: 11px 12px;
  border-radius: var(--r-lg, 14px);
  border: 1px solid var(--line-strong);
  background: color-mix(in srgb, var(--surface) 94%, transparent);
  backdrop-filter: blur(16px);
  box-shadow: 0 12px 34px rgba(0, 0, 0, 0.12);
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 9px;
  font-size: calc(12px * var(--fs, 1));
}

.sp-head {
  display: flex;
  align-items: center;
  gap: 7px;
}

.sp-dot {
  width: 8px;
  height: 8px;
  border-radius: 999px;
  flex-shrink: 0;
}

.sp-head__copy {
  flex: 1;
  min-width: 0;
}

.sp-run-glyph {
  display: grid;
  place-items: center;
  flex-shrink: 0;
  color: var(--accent);
}

.sp-run-status {
  flex-shrink: 0;
  color: var(--text-2);
  white-space: nowrap;
}

.sp-run-status.is-warn { color: var(--warn); }
.sp-run-status.is-ok { color: var(--ok); }
.sp-run-status.is-failed { color: var(--danger); }

.star-popover--history {
  width: min(360px, calc(100% - 28px));
  box-sizing: border-box;
}

.sp-history-filters {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.sp-history-filters .sp-btn { border-radius: 999px; }

.sp-history-list {
  list-style: none;
  margin: 0;
  padding: 0;
  max-height: min(44vh, 340px);
  overflow-y: auto;
  border-top: 1px solid var(--line);
}

.sp-history-list > li { border-bottom: 1px solid var(--line); }

.sp-history-head {
  display: flex;
  align-items: center;
  gap: 6px;
}

.sp-history-head:hover,
.sp-history-head.is-expanded { background: var(--surface-3); }

.sp-history-row {
  flex: 1;
  min-width: 0;
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto auto;
  align-items: center;
  gap: 8px;
  padding: 8px 4px;
  border: 0;
  background: transparent;
  color: inherit;
  font: inherit;
  text-align: start;
  cursor: pointer;
}

.sp-history-title {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
}

.sp-history-gate-dot {
  background: var(--warn, #d97706);
  box-shadow: 0 0 0 2px var(--warn-soft, rgba(217, 119, 6, 0.22));
}

.sp-history-cancel {
  flex-shrink: 0;
  padding-right: 4px;
}

.sp-history-confirm {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 4px 8px 6px 12px;
}

.sp-history-error {
  padding: 0 8px 6px 12px;
}

.sp-history-time {
  min-width: 5.6em;
  text-align: end;
  white-space: nowrap;
  color: var(--text-3);
}

.sp-history-details {
  padding: 0 8px 6px 12px;
}

.sp-history-tasks {
  max-height: none;
  overflow: visible;
}

.sp-run-tasks {
  list-style: none;
  margin: 0;
  padding: 0;
  max-height: min(42vh, 240px);
  overflow-y: auto;
  border-top: 1px solid var(--line);
}

.sp-run-task__row {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  padding: 6px 0;
  border-bottom: 1px solid var(--line);
}

.sp-run-task__row.is-highlighted {
  border-radius: 6px;
  padding-inline: 6px;
  margin-inline: -6px;
  animation: sp-task-highlight 1.2s ease-out forwards;
}

@keyframes sp-task-highlight {
  0% { background: color-mix(in srgb, var(--accent) 24%, transparent); }
  25% { background: color-mix(in srgb, var(--accent) 20%, transparent); }
  100% { background: transparent; }
}

.sp-run-task__key {
  flex: 1;
  min-width: 0;
  overflow-wrap: anywhere;
}

.sp-run-task__row .sp-btn {
  flex-shrink: 0;
}

.sp-run-task__row .sp-btn:disabled {
  opacity: 0.5;
  cursor: default;
}

.sp-title {
  font-weight: 600;
  color: var(--text);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.sp-sub {
  font-size: calc(11px * var(--fs, 1));
  color: var(--text-3);
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.sp-icon-btn {
  width: 24px;
  height: 24px;
  border: 0;
  border-radius: 6px;
  background: transparent;
  color: var(--text-3);
  display: grid;
  place-items: center;
  cursor: pointer;
  flex-shrink: 0;
}

.sp-icon-btn:hover {
  background: var(--surface-2);
  color: var(--text);
}

.sp-summary {
  display: grid;
  gap: 5px;
  padding: 7px 9px;
  border-radius: 9px;
  background: var(--surface-2);
  max-height: 92px;
  overflow-y: auto;
}

.sp-summary__line {
  display: grid;
  gap: 2px;
  line-height: 1.4;
}

.sp-summary__role {
  font-size: calc(10.5px * var(--fs, 1));
  color: var(--text-3);
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
}

.sp-summary__text {
  color: var(--text-2);
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow-wrap: anywhere;
  overflow: hidden;
}

.sp-gates {
  display: grid;
  gap: 6px;
  max-height: min(40vh, 240px);
  overflow-y: auto;
}

.sp-gate {
  padding: 8px 10px;
  border-radius: 9px;
  border: 1px solid var(--warn, #d97706);
  background: var(--warn-soft, rgba(217, 119, 6, 0.08));
  display: grid;
  gap: 6px;
}

.sp-gate__title {
  font-weight: 600;
  color: var(--warn, #b45309);
}

.sp-gate__cmd {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: calc(11px * var(--fs, 1));
  word-break: break-all;
  color: var(--text);
}

.sp-gate__status {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: calc(11px * var(--fs, 1));
  line-height: 1.35;
}

.sp-gate__status.is-pending {
  color: var(--text-2);
}

.sp-gate__status.is-error {
  color: var(--danger, #dc2626);
}

.sp-spinner {
  width: 11px;
  height: 11px;
  border-radius: 999px;
  border: 1.5px solid color-mix(in srgb, var(--warn, #d97706) 28%, transparent);
  border-top-color: var(--warn, #d97706);
  animation: sp-spin 0.8s linear infinite;
  flex-shrink: 0;
}

@keyframes sp-spin {
  to { transform: rotate(360deg); }
}

@media (prefers-reduced-motion: reduce) {
  .sp-spinner { animation: none; }
  .sp-run-task__row.is-highlighted {
    animation: none;
    background: color-mix(in srgb, var(--accent) 16%, transparent);
  }
}

.sp-send-status {
  display: grid;
  gap: 6px;
  padding: 7px 9px;
  border-radius: 9px;
  font-size: calc(11px * var(--fs, 1));
  line-height: 1.35;
}

.sp-send-status.is-pending {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  background: var(--surface-2);
  color: var(--text-2);
}

.sp-send-status.is-error {
  border: 1px solid color-mix(in srgb, var(--danger, #dc2626) 40%, var(--line-strong));
  background: color-mix(in srgb, var(--danger, #dc2626) 8%, var(--surface));
  color: var(--danger, #dc2626);
}

.sp-send-status.is-error:focus {
  outline: 2px solid color-mix(in srgb, var(--danger, #dc2626) 55%, transparent);
  outline-offset: 1px;
}

.sp-send-status__msg {
  overflow-wrap: anywhere;
}

.sp-run-actions {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 6px;
  padding-top: 6px;
  border-top: 1px solid var(--line);
}

.sp-cancel-confirm__label {
  font-size: calc(11px * var(--fs, 1));
  color: var(--text-2);
}

.sp-inline-error {
  font-size: calc(11px * var(--fs, 1));
  color: var(--danger, #dc2626);
  line-height: 1.35;
}

.sp-gate__btns,
.sp-row-btns {
  display: flex;
  gap: 6px;
}

.sp-composer {
  display: flex;
  gap: 6px;
}

.sp-composer input {
  flex: 1;
  min-width: 0;
  border: 1px solid var(--line-strong);
  border-radius: 8px;
  background: var(--bg);
  color: var(--text);
  padding: 5px 8px;
  font-size: calc(12px * var(--fs, 1));
  outline: none;
}

.sp-composer input:focus {
  border-color: var(--text);
}

.sp-btn {
  border: 1px solid var(--line-strong);
  background: var(--surface);
  color: var(--text);
  padding: 4px 10px;
  border-radius: 8px;
  font-size: calc(11.5px * var(--fs, 1));
  cursor: pointer;
  white-space: nowrap;
}

.sp-btn:hover:not(:disabled) {
  background: var(--surface-2);
}

.sp-btn:disabled {
  opacity: 0.5;
  cursor: default;
}

.sp-btn--xs {
  padding: 2px 7px;
  font-size: calc(11px * var(--fs, 1));
}

.sp-btn--danger {
  color: var(--danger, #dc2626);
  border-color: color-mix(in srgb, var(--danger, #dc2626) 40%, var(--line-strong));
}

.sp-btn--danger:hover:not(:disabled) {
  background: color-mix(in srgb, var(--danger, #dc2626) 10%, var(--surface));
}

.sp-btn--primary {
  background: var(--accent);
  color: var(--accent-ink);
  border-color: var(--accent);
  font-weight: 500;
}

.sp-btn--primary:hover:not(:disabled) {
  opacity: 0.9;
  background: var(--accent);
}

.sp-foot {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
  padding-top: 4px;
  border-top: 1px solid var(--line);
}

.sp-link {
  border: 0;
  background: transparent;
  color: var(--text-3);
  font-size: calc(11px * var(--fs, 1));
  padding: 2px 4px;
  border-radius: 5px;
  cursor: pointer;
}

.sp-link:hover {
  background: var(--surface-2);
  color: var(--text);
}

.sp-orbits {
  display: grid;
  gap: 5px;
}

.sp-orbit-row {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 6px 8px;
  border-radius: 8px;
  background: var(--surface-2);
}

.sp-orbit-row--btn {
  width: 100%;
  border: 0;
  text-align: left;
  cursor: pointer;
  transition: background 0.14s ease;
}

.sp-orbit-row--btn:hover {
  background: var(--surface-3);
}

.sp-orbit-name {
  font-weight: 500;
  color: var(--text);
}

.sp-orbit-stat {
  margin-left: auto;
  font-size: calc(11px * var(--fs, 1));
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  color: var(--text-3);
}

.star-popover.is-mobile {
  left: 12px;
  right: 12px;
  bottom: calc(84px + env(safe-area-inset-bottom));
  top: auto;
  width: auto;
  max-width: none;
}
</style>
