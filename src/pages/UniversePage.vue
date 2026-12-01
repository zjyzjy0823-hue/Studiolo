<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, reactive, ref, shallowRef, watch } from 'vue'
import { ApiError } from '../api/client'
import { PROVIDER_META } from '../components/chat/providerMeta'
import OpusIcon from '../components/ui/OpusIcon.vue'
import { desktopPlatform } from '../desktop/platform'
import { decideGate, getRun, listRuns, type GateDecision, type OrchRun, type OrchRunDetail } from '../services/orch'
import { sessionKey, useFleetStore } from '../stores/fleet'
import type { AdapterProvider } from '../types/fleet'
import {
  PROVIDER_COLORS,
  buildLiveFleetUniverse,
  bulletEase,
  getMoonPosition,
  getPlanetPosition,
  parabolaPoint,
  projectOrchRun,
  projectRunPlanets,
  shortestAngleDelta,
  syncEqualSpacing,
  syncOrbitRanks,
  type ClientBeacon,
  type CoreHub,
  type OrchRunProjection,
  type TracerBullet,
  type TracerBulletRelay,
  type UniversePlanet,
  type UniverseRipple,
  type UniverseSpark,
  type UniverseStar,
} from '../components/universe/universeModel'
import {
  readStudioloPalette,
  renderUniverseFrame,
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
const draftMessage = ref('')
const hoveringEntity = ref(false)
const activeCameraId = ref<'overview' | string>('overview')

const viewportEl = ref<HTMLElement | null>(null)
const canvasEl = ref<HTMLCanvasElement | null>(null)
const popoverEl = ref<HTMLElement | null>(null)
const msgInputEl = ref<HTMLInputElement | null>(null)

const stars = ref<UniverseStar[]>([])
const planets = ref<UniversePlanet[]>([])
const orchRuns = shallowRef<OrchRunProjection[]>([])
const runDetails = new Map<string, OrchRunDetail>()
const runDetailReads = new Map<string, { signal: AbortSignal; promise: Promise<OrchRunDetail> }>()
const loadingRunDetails = new Map<string, AbortController>()
const failedRunDetails = reactive(new Set<string>())
const decidingGates = reactive(new Set<string>())
const submittedGates = reactive(new Set<string>())
const openingSession = ref(false)
const runIcons = new Map<string, HTMLElement>()
let runPoll: number | undefined
let runRead: AbortController | undefined
let releaseSessionOpen: (() => void) | undefined
let mounted = false

const orchStatusLabels: Record<string, string> = {
  queued: '排队中', running: '运行中', succeeded: '成功', failed: '失败', canceled: '已取消',
  pending: '待处理', ready: '就绪', dispatched: '运行中', skipped: '已跳过',
}

const client = ref<ClientBeacon>({
  id: 'client-beacon', name: 'Client', x: -405, y: 140, r: 14.5,
  pulse: 0, recoilX: 0, recoilY: 0, muzzleFlash: 0, hoverScale: 1,
})
const core = ref<CoreHub>({
  id: 'studiolo-core', name: 'Core', x: -308, y: 76, r: 16, online: true,
  pulse: 0, recoilX: 0, recoilY: 0, muzzleFlash: 0, hoverScale: 1,
})
const bullets: TracerBullet[] = []
const ripples: UniverseRipple[] = []
const sparks: UniverseSpark[] = []

const selectedType = ref<RenderSelection['type']>('planet')
const selectedId = ref('')
const selectedParentId = ref<string | null>(null)
const uiTick = ref(0)

let hoveredRef: RenderSelection | null = null
/** 选中锁焦动效进度（0 -> 1） */
let selectionAnim = 1
/** 浮窗展开瞬间锁定的外展方向，避免慢速公转跨过中轴线时卡片突然左右跳边 */
let popoverPreferLeft = false

const popoverStyle = ref<{ left: string; top: string }>({ left: '0px', top: '0px' })

const cam: CameraState = { x: -42, y: 2, zoom: 1.0 }
const targetCam: CameraState = { x: -42, y: 2, zoom: 1.0 }

let palette: UniversePalette = readStudioloPalette()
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
  if (immediate) {
    cam.x = targetCam.x
    cam.y = targetCam.y
    cam.zoom = targetCam.zoom
  }
}

function buildUniverseData() {
  return buildLiveFleetUniverse(
    fleet.nodes,
    fleet.sessionsByKey,
    fleet.messagesBySession,
    fleet.runningBySession,
    fleet.pendingApprovalsList,
    orchRuns.value,
  )
}

function loadUniverseData(immediateCam = false) {
  const data = buildUniverseData()
  const keepPlanetOpen = popoverOpen.value && selectedType.value === 'planet'
    && data.stars.length === stars.value.length
    && data.planets.some(planet => planet.id === selectedId.value)
  stars.value = data.stars
  planets.value = data.planets
  client.value = data.client
  core.value = data.core
  bullets.length = 0
  ripples.length = 0
  sparks.length = 0
  if (!keepPlanetOpen) {
    selectedType.value = data.planets.length ? 'planet' : 'star'
    selectedId.value = data.planets[0]?.id ?? data.stars[0]?.id ?? ''
    selectedParentId.value = null
    closePopover()
    focusCamera('overview', immediateCam)
  }
  bumpUi()
}

function updateRunPlanets() {
  const previous = new Map(planets.value.filter(planet => planet.kind === 'run').map(planet => [planet.id, planet]))
  const newPlanets: UniversePlanet[] = []
  const newMoons: UniversePlanet['moons'] = []
  const nextRuns = projectRunPlanets(stars.value, orchRuns.value).map(next => {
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

function applyRunSnapshots(runs: OrchRun[], fresh: Map<string, OrchRunDetail>) {
  orchRuns.value = runs.map(run => {
    const detail = fresh.get(run.id) ?? runDetails.get(run.id)
    if (!detail) return projectOrchRun(run)
    runDetails.set(run.id, detail)
    const projection = projectOrchRun(detail.run, detail)
    if (fresh.has(run.id) || detail.run.status === run.status
      || Date.parse(detail.run.updatedAt) > Date.parse(run.updatedAt)) return projection
    // A list row can observe completion before we receive a terminal detail. Keep the known node.
    return { ...projectOrchRun(run), nodeId: projection.nodeId }
  })
  const listedIds = new Set(runs.map(run => run.id))
  for (const id of runDetails.keys()) if (!listedIds.has(id)) runDetails.delete(id)
  const pendingIds = new Set(orchRuns.value.flatMap(run => run.pendingGates?.map(gate => gate.id) ?? []))
  for (const id of submittedGates) if (!pendingIds.has(id)) submittedGates.delete(id)
  updateRunPlanets()
}

function readRunDetail(id: string, signal: AbortSignal) {
  const existing = runDetailReads.get(id)
  if (existing && !existing.signal.aborted) return existing
  const read = { signal, promise: getRun(id, signal) }
  runDetailReads.set(id, read)
  return read
}

async function loadRunDetail(run: OrchRunProjection) {
  const { id, status } = run
  const route = fleet.coreWorkspaceRoute
  if (!route || runDetails.get(id)?.run.status === status || loadingRunDetails.has(id)) return

  const request = new AbortController()
  loadingRunDetails.set(id, request)
  failedRunDetails.delete(id)
  const read = readRunDetail(id, request.signal)
  const isCurrent = () => !request.signal.aborted && fleet.coreWorkspaceRoute === route
  try {
    const detail = await read.promise
    if (!isCurrent() || !orchRuns.value.some(item => item.id === id)) return
    runDetails.set(id, detail)
    const projection = projectOrchRun(detail.run, detail)
    orchRuns.value = orchRuns.value.map(item => item.id === id ? projection : item)
    updateRunPlanets()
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

    const running = runs.filter(run => run.status === 'running')
    const selected = priorityId ?? activeRun.value?.id
    const first = running.findIndex(run => run.id === selected)
    if (first > 0) running.unshift(...running.splice(first, 1))
    const fresh = new Map<string, OrchRunDetail>()
    if (priorityId && first < 0) applyRunSnapshots(runs, fresh)
    await Promise.allSettled(running.slice(0, 10).map(async run => {
      const detail = await readRunDetail(run.id, request.signal).promise
      if (!isCurrent()) return
      fresh.set(run.id, detail)
      if (run.id === priorityId) applyRunSnapshots(runs, fresh)
    }))
    if (isCurrent()) applyRunSnapshots(runs, fresh)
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

watch(
  [() => fleet.nodes.slice(), () => Object.keys(fleet.sessionsByKey), () => fleet.pendingApprovalsList.slice()],
  () => loadUniverseData(),
)

watch(() => ({ ...fleet.runningBySession }), (running, previous) => {
  for (const planet of planets.value) {
    if (planet.kind === 'run') continue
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
const activeRunHasDetails = computed(() => {
  const run = activeRun.value
  return Boolean(run && runDetails.get(run.id)?.run.status === run.status)
})

watch([() => popoverRun.value?.id, () => popoverRun.value?.status], () => {
  if (popoverRun.value) void loadRunDetail(popoverRun.value)
})

const activeRunAttempts = computed(() => activeRun.value?.tasks.reduce((sum, task) => sum + task.attempts, 0) ?? 0)
const activeRunRows = computed(() => {
  const run = activeRun.value
  if (!run) return []
  const gates = new Map(run.pendingGates?.map(gate => [gate.id, gate]))
  const tasks = run.tasks.map(task => {
    const gate = task.gateId ? gates.get(task.gateId) : undefined
    if (gate) gates.delete(gate.id)
    return { key: `task:${task.key}`, title: task.key, task, gate }
  })
  return [...tasks, ...Array.from(gates.values(), gate => ({ key: `gate:${gate.id}`, title: gate.summary, task: undefined, gate }))]
})
const runPlanets = computed(() => planets.value.filter(planet => planet.kind === 'run'))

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

function setRunIcon(id: string, el: unknown) {
  if (el instanceof HTMLElement) runIcons.set(id, el)
  else runIcons.delete(id)
}

// Place the Opus glyph over the avatar so the existing Canvas orbit and gate effects can stay in use.
function updateRunIcons() {
  for (const planet of runPlanets.value) {
    const icon = runIcons.get(planet.id)
    const star = stars.value.find(item => item.id === planet.starId)
    if (!icon || !star) continue
    const pos = getPlanetPosition(stars.value, planet)
    const { x, y } = worldToScreen(pos.x, pos.y)
    const idle = !star.online || planet.status === 'idle'
    const scale = cam.zoom * planet.hoverScale * (1 + Math.sin(planet.hitPop * Math.PI) * 0.22) * (idle ? 0.93 : 1)
    icon.style.transform = `translate3d(${x}px, ${y}px, 0) translate(-50%, -50%) scale(${scale})`
    icon.style.color = planet.status === 'gate' ? palette.warn
      : planet.status === 'running' ? PROVIDER_COLORS[planet.provider].hex : palette.textMuted
    icon.style.setProperty('--run-icon-opacity', star.online ? (idle ? '0.65' : '1') : '0.55')
    icon.hidden = false
  }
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
  if (!popoverOpen.value || props.mobile) return
  const anchor = getSelectedWorldAnchor()
  if (!anchor) return
  const sc = worldToScreen(anchor.x, anchor.y)
  const cardW = popoverEl.value?.offsetWidth || 268
  const cardH = popoverEl.value?.offsetHeight || 180
  const pad = 14
  const gap = 18

  if (recomputeSide) {
    popoverPreferLeft = false
    if ((selectedType.value === 'planet' || selectedType.value === 'moon') && activeStar.value) {
      popoverPreferLeft = anchor.x < activeStar.value.x - 6
    }
  }

  let left = popoverPreferLeft ? sc.x - cardW - gap : sc.x + gap
  if (left + cardW + pad > viewW) left = sc.x - cardW - gap
  if (left < pad) left = sc.x + gap
  left = Math.max(pad, Math.min(viewW - cardW - pad, left))

  let top = sc.y - cardH * 0.42
  if ((selectedType.value === 'planet' || selectedType.value === 'moon') && activeStar.value) {
    const dy = anchor.y - activeStar.value.y
    if (Math.abs(dy) > 20) top += dy > 0 ? 12 : -12
  }
  top = Math.max(pad, Math.min(viewH - cardH - pad, top))

  popoverStyle.value = { left: `${left.toFixed(1)}px`, top: `${top.toFixed(1)}px` }
}

function closePopover() {
  popoverOpen.value = false
  draftMessage.value = ''
}

function spawnRipple(x: number, y: number, color: string, maxR = 20) {
  ripples.push({ x, y, r: 2.5, maxR, alpha: 0.9, color })
}

function emitImpactSparks(x: number, y: number, dirX: number, dirY: number, color: string, count = 5) {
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

function fireBullet(opts: {
  kind: TracerBullet['kind']
  fromPt: { x: number; y: number }
  toPlanetId?: string | null
  toClient?: boolean
  toCore?: boolean
  relay?: TracerBulletRelay
  color: string
  text?: string
  fromName?: string
  outbox?: boolean
  bend?: number
  speed?: number
}) {
  const defaultBend = opts.toCore
    ? 0.16
    : opts.kind === 'reply' ? -0.22 : opts.kind === 'cross' ? -0.28 : 0.24
  const defaultSpeed = opts.toCore
    ? 2.35
    : opts.kind === 'reply' ? 1.55 : opts.kind === 'gatePing' ? 1.2 : 1.4
  bullets.push({
    kind: opts.kind,
    fromPt: { x: opts.fromPt.x, y: opts.fromPt.y },
    toPlanetId: opts.toPlanetId ?? null,
    toClient: Boolean(opts.toClient),
    toCore: Boolean(opts.toCore),
    relay: opts.relay,
    color: opts.color,
    text: opts.text ?? '',
    fromName: opts.fromName ?? '',
    bend: opts.bend ?? defaultBend,
    u: 0,
    speed: opts.speed ?? defaultSpeed,
    outbox: Boolean(opts.outbox),
    stalled: false,
    reigniteT: 0,
    trail: [],
  })
}

async function sendMessageToPlanet(planet: UniversePlanet, text: string) {
  const star = stars.value.find(s => s.id === planet.starId)
  if (!star) return
  try {
    await fleet.sendPromptToSpecificSession(planet.realSessionKey, text)
  } catch (error) {
    emit('action', error instanceof Error ? error.message : '发送指令失败')
    return
  }
  const orb = star.agentOrbits.find(o => o.provider === planet.provider)

  client.value.pulse = 1
  planet.messages.push({ role: 'user', text })

  if (orb) {
    orb.requests += 6
    syncOrbitRanks(star)
  }

  closePopover()

  const bColor = star.online ? (orb?.colorHex || palette.accent) : palette.warn
  applyMuzzleRecoil('client', core.value, bColor)

  if (!star.online) {
    fireBullet({
      kind: 'outbox',
      fromPt: client.value,
      toCore: true,
      color: palette.warn,
      text,
      relay: {
        kind: 'outbox',
        toPlanetId: planet.id,
        color: palette.warn,
        text,
        outbox: true,
        bend: 0.24,
      },
    })
    emit('action', `${star.name} 离线，指令已加入待发队列`)
    bumpUi()
    return
  }

  fireBullet({
    kind: 'prompt',
    fromPt: client.value,
    toCore: true,
    color: bColor,
    text,
    relay: {
      kind: 'prompt',
      toPlanetId: planet.id,
      color: bColor,
      text,
      bend: 0.22,
    },
  })
  bumpUi()
}

function handleSubmitMessage() {
  const txt = draftMessage.value.trim()
  if (!txt || !activePlanet.value) return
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
      fireBullet({
        kind: b.relay.kind,
        fromPt: { x: core.value.x, y: core.value.y },
        toPlanetId: b.relay.toPlanetId,
        toClient: b.relay.toClient,
        color: b.relay.color,
        text: b.relay.text,
        fromName: b.relay.fromName,
        outbox: b.relay.outbox,
        bend: b.relay.bend,
      })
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

function resolveGate(callId: string, approve: boolean) {
  if (fleet.wsState !== 'online') {
    emit('action', '节点连接不可用，无法提交审批')
    return
  }
  fleet.respondPermission(callId, approve ? 'allow_once' : 'deny')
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

function focusPlanetWithPopover(planet: UniversePlanet) {
  const pp = getPlanetPosition(stars.value, planet)
  targetCam.x = pp.x
  targetCam.y = pp.y
  targetCam.zoom = Math.max(1.55, targetCam.zoom)
  activeCameraId.value = planet.starId
  selectedType.value = 'planet'
  selectedId.value = planet.id
  selectedParentId.value = null
  selectionAnim = 0
  popoverOpen.value = true
  spawnRipple(pp.x, pp.y, PROVIDER_COLORS[planet.provider]?.hex || palette.accent, 18)
  bumpUi()
  void nextTick(() => updatePopoverPosition(true))
}

function focusOrbitPlanet(starId: string, provider: UniversePlanet['provider']) {
  const p = planets.value.find(x => x.starId === starId && x.provider === provider)
  if (p) focusPlanetWithPopover(p)
}

function focusNextGate() {
  const next = openGates.value[0]
  if (!next) return
  focusPlanetWithPopover(next)
}

function openInRealChat() {
  const p = activePlanet.value
  if (p) {
    void fleet.activateSession(p.realSessionKey)
  }
  emit('navigate', 'Chat')
}

function countPeersOnOrbit(starId: string, provider: UniversePlanet['provider']) {
  return planets.value.filter(x => x.kind !== 'run' && x.starId === starId && x.provider === provider).length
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
  if (cam.zoom >= 0.72) {
    for (const p of planets.value) {
      for (const m of p.moons) {
        const mp = getMoonPosition(stars.value, p, m)
        if (Math.hypot(w.x - mp.x, w.y - mp.y) <= 7.5 / Math.max(0.8, cam.zoom)) {
          return { type: 'moon', id: m.id, parentId: p.id, x: mp.x, y: mp.y }
        }
      }
    }
  }
  for (const p of planets.value) {
    const pp = getPlanetPosition(stars.value, p)
    if (Math.hypot(w.x - pp.x, w.y - pp.y) <= p.radius + 6) {
      return { type: 'planet', id: p.id, x: pp.x, y: pp.y }
    }
  }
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

function onPointerDown(e: PointerEvent) {
  const canvas = canvasEl.value
  if (!canvas) return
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
      hoveringEntity.value = Boolean(hit)
    }
  }
  if (!dragging) return
  const dx = e.clientX - dsX
  const dy = e.clientY - dsY
  if (Math.hypot(dx, dy) > 4) dragMoved = true
  targetCam.x = csX - dx / cam.zoom
  targetCam.y = csY - dy / cam.zoom
}

function onPointerLeave() {
  pointerInside = false
  hoveredRef = null
  hoveringEntity.value = false
}

function onPointerCancel(e: PointerEvent) {
  activePointers.delete(e.pointerId)
  if (activePointers.size < 2) pinching = false
  if (activePointers.size === 0) dragging = false
}

function onPointerUp(e: PointerEvent) {
  activePointers.delete(e.pointerId)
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
  const hit = hitTest(e.clientX - rect.left, e.clientY - rect.top)
  if (!hit) {
    closePopover()
    return
  }
  selectedType.value = hit.type
  selectedId.value = hit.id
  selectedParentId.value = hit.parentId ?? null
  selectionAnim = 0
  popoverOpen.value = true

  let selColor = palette.accent
  if (hit.type === 'planet') {
    const p = planets.value.find(item => item.id === hit.id)
    if (p) selColor = p.status === 'gate' ? palette.warn : (PROVIDER_COLORS[p.provider]?.hex || palette.accent)
  } else if (hit.type === 'moon') {
    const parent = planets.value.find(item => item.id === hit.parentId)
    const m = parent?.moons.find(item => item.id === hit.id)
    selColor = m ? (PROVIDER_COLORS[m.provider]?.hex || palette.moonBlue) : palette.moonBlue
  } else if (hit.type === 'star') {
    const st = stars.value.find(item => item.id === hit.id)
    selColor = st?.online ? palette.text : palette.danger
  } else if (hit.type === 'core') {
    selColor = core.value.online ? palette.text : palette.danger
  }
  spawnRipple(hit.x, hit.y, selColor, hit.type === 'star' || hit.type === 'core' ? 28 : hit.type === 'moon' ? 12 : 18)

  bumpUi()
  void nextTick(() => {
    updatePopoverPosition(true)
    if (hit.type === 'planet' && !props.mobile) {
      msgInputEl.value?.focus()
    }
  })
}

function onDoubleClick(e: MouseEvent) {
  if (!canvasEl.value) return
  const rect = canvasEl.value.getBoundingClientRect()
  const hit = hitTest(e.clientX - rect.left, e.clientY - rect.top)
  if (!hit) {
    focusCamera('overview')
    return
  }
  targetCam.x = hit.x
  targetCam.y = hit.y
  targetCam.zoom = hit.type === 'star' ? 1.68 : 2.15
  if (hit.type === 'star') activeCameraId.value = hit.id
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
}

function onKeyDown(e: KeyboardEvent) {
  if (e.key === 'Escape' && popoverOpen.value) {
    closePopover()
  }
}

function tick(now: number) {
  const dt = Math.min(0.05, (now - lastTs) / 1000)
  lastTs = now
  const anim = !motionPaused.value
  if (anim) {
    clock += dt
    gatePingTimer += dt
  }

  cam.x += (targetCam.x - cam.x) * Math.min(1, dt * 8.5)
  cam.y += (targetCam.y - cam.y) * Math.min(1, dt * 8.5)
  cam.zoom += (targetCam.zoom - cam.zoom) * Math.min(1, dt * 8.5)

  const lockedPlanet = popoverOpen.value && (selectedType.value === 'planet' || selectedType.value === 'moon')
    ? activePlanet.value
    : undefined

  // 1. 恒星冷启动波、悬停缩放、以及 Agent 轨道弹簧换轨与极慢速选中公转
  for (const s of stars.value) {
    if (s.bootWave > 0) {
      s.bootWave += dt * 1.45
      if (s.bootWave >= 1) s.bootWave = 0
    }
    const sHoverTarget = hoveredRef?.type === 'star' && hoveredRef.id === s.id ? 1.1 : 1
    s.hoverScale += (sHoverTarget - s.hoverScale) * Math.min(1, dt * 12)

    for (const orb of s.agentOrbits) {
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

      const isLockedOrbit = lockedPlanet && lockedPlanet.starId === s.id && lockedPlanet.provider === orb.provider
      if (anim && s.online) {
        const speedMul = isLockedOrbit ? 0.08 : 1
        orb.phase += orb.speed * speedMul * dt
      }
    }
  }

  // 2. 同轨星体弹簧平分、命中回弹与卫星运动
  syncEqualSpacing(stars.value, planets.value)
  for (const p of planets.value) {
    const star = stars.value.find(s => s.id === p.starId)
    const angDiff = shortestAngleDelta(p.angle, p.targetAngle)
    p.angleVel += (angDiff * 72 - p.angleVel * 13) * dt
    p.angle += p.angleVel * dt

    if (p.birth < 1) p.birth = Math.min(1, p.birth + dt * (anim ? 3.2 : 10))
    if (p.hitPop > 0) p.hitPop = Math.max(0, p.hitPop - dt * 3.2)
    p.recoilX *= Math.pow(0.001, dt)
    p.recoilY *= Math.pow(0.001, dt)

    const pHoverTarget = hoveredRef?.type === 'planet' && hoveredRef.id === p.id ? 1.18 : 1
    p.hoverScale += (pHoverTarget - p.hoverScale) * Math.min(1, dt * 14)

    const isLockedMoonOwner = popoverOpen.value && selectedType.value === 'moon' && selectedParentId.value === p.id
    if (anim && star?.online) {
      const moonRunMul = isLockedMoonOwner ? 0.06 : 1
      const moonIdleMul = isLockedMoonOwner ? 0.1 : 1
      p.moonPhaseRun += 1.45 * moonRunMul * dt
      p.moonPhaseIdle += 0.3 * moonIdleMul * dt
    }

    for (let i = p.moons.length - 1; i >= 0; i--) {
      const m = p.moons[i]
      if (m.birth < 1) m.birth = Math.min(1, m.birth + dt * (anim ? 2.5 : 10))
      if (m.orbitDraw < 1) m.orbitDraw = Math.min(1, m.orbitDraw + dt * (anim ? 2.2 : 10))
      m.r += (m.targetR - m.r) * Math.min(1, dt * 6.5)

      const mDiff = shortestAngleDelta(m.angle, m.targetAngle)
      m.angleVel += (mDiff * 80 - m.angleVel * 14) * dt
      m.angle += m.angleVel * dt

      if (anim && star?.online && m.status === 'running') {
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
  if (anim && gatePingTimer >= 3.4) {
    gatePingTimer = 0
    const openG = planets.value.filter(p => p.status === 'gate' && p.gate?.state === 'open')
    openG.forEach((gp, idx) => {
      window.setTimeout(() => {
        if (gp.status === 'gate' && gp.gate?.state === 'open') {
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
    let toPt: { x: number; y: number }
    if (b.toCore) {
      toPt = core.value
    } else if (b.toClient) {
      toPt = client.value
    } else {
      const tp = planets.value.find(p => p.id === b.toPlanetId)
      if (!tp) {
        bullets.splice(i, 1)
        continue
      }
      toPt = getPlanetPosition(stars.value, tp)
    }

    if (b.outbox) {
      const tp = planets.value.find(p => p.id === b.toPlanetId)
      const st = tp ? stars.value.find(s => s.id === tp.starId) : undefined
      if (st && !st.online && b.u >= 0.72) {
        if (!b.stalled) {
          b.stalled = true
          b.stalledBasePt = parabolaPoint(b.fromPt, toPt, b.bend, bulletEase(b.u))
        }
        if (b.stalledBasePt) {
          const drift = Math.sin(clock * 3.2) * 1.6
          b.trail = [{ x: b.stalledBasePt.x + drift, y: b.stalledBasePt.y + drift * 0.5 }]
        }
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

    b.u += b.speed * dt
    const pt = parabolaPoint(b.fromPt, toPt, b.bend, bulletEase(b.u))
    b.trail.push(pt)
    const maxTrail = b.kind === 'reply' ? 11 : b.outbox ? 22 : 18
    if (b.trail.length > maxTrail) b.trail.shift()

    if (b.u >= 1) {
      onBulletHit(b)
      bullets.splice(i, 1)
    }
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
    selectionAnim = Math.min(1, selectionAnim + dt * (anim ? 4.2 : 12))
  }
  const targetStrength = anim && pointerInside ? 1 : 0
  pointerField.strength += (targetStrength - pointerField.strength) * Math.min(1, dt * 6.5)
  pointerField.x += (rawPointerX - pointerField.x) * Math.min(1, dt * 11)
  pointerField.y += (rawPointerY - pointerField.y) * Math.min(1, dt * 11)

  const ctx = hasNodes.value ? canvasEl.value?.getContext('2d') : null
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
      popoverOpen.value ? { type: selectedType.value, id: selectedId.value } : { type: 'client', id: '' },
      hoveredRef,
      pointerField,
      selectionAnim,
    )
    updateRunIcons()
  }

  if (popoverOpen.value) {
    updatePopoverPosition()
  }

  rafId = requestAnimationFrame(tick)
}

onMounted(() => {
  mounted = true
  palette = readStudioloPalette()
  resizeCanvas()
  loadUniverseData(true)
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
  orchRuns.value = []
  decidingGates.clear()
  submittedGates.clear()
  releaseSessionOpen?.()
  if (mounted) {
    updateRunPlanets()
    syncRunPolling()
  }
})

function handleMobileBack(): boolean {
  if (!popoverOpen.value) return false
  closePopover()
  return true
}

defineExpose({ handleMobileBack })

onUnmounted(() => {
  mounted = false
  document.removeEventListener('visibilitychange', syncRunPolling)
  stopRunPolling()
  stopLoadingRunDetails()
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
      v-show="hasNodes"
      ref="canvasEl"
      class="universe-canvas"
      :class="{ 'is-pointer': hoveringEntity }"
      @pointerdown="onPointerDown"
      @pointermove="onPointerMove"
      @pointerup="onPointerUp"
      @pointercancel="onPointerCancel"
      @pointerleave="onPointerLeave"
      @dblclick="onDoubleClick"
      @wheel.prevent="onWheel"
    />
    <span
      v-for="planet in runPlanets"
      :key="planet.id"
      :ref="el => setRunIcon(planet.id, el)"
      class="run-orbit-glyph"
      aria-hidden="true"
      hidden
    ><OpusIcon name="branch" /></span>

    <div v-if="!hasNodes" class="universe-empty">
      <p>还没有接入任何节点</p>
      <button type="button" class="sp-btn sp-btn--primary" @click="emit('navigate', 'Devices')">前往设备页接入节点</button>
    </div>

    <!-- 左上角极简视角浮片 -->
    <div v-if="stars.length" class="hud-tl">
      <div class="hud-pill hud-pill--cams" role="group" aria-label="视角聚焦">
        <button type="button" :class="{ active: activeCameraId === 'overview' }" @click="focusCamera('overview')">全景</button>
        <button
          v-for="s in stars"
          :key="s.id"
          type="button"
          :class="{ active: activeCameraId === s.id }"
          @click="focusCamera(s.id)"
        >
          {{ s.name }}
        </button>
      </div>
    </div>

    <!-- 左下角极简缩放与动效开关（手机端打开底卡时避让） -->
    <div v-if="hasNodes && !(mobile && popoverOpen)" class="hud-bl">
      <div class="hud-pill">
        <button type="button" aria-label="缩小" @click="targetCam.zoom = Math.max(mobile ? 0.4 : 0.52, targetCam.zoom * 0.82)">−</button>
        <button type="button" aria-label="全景居中" @click="focusCamera('overview')">◎</button>
        <button type="button" aria-label="放大" @click="targetCam.zoom = Math.min(3.5, targetCam.zoom * 1.22)">+</button>
        <span class="hud-pill__sep" aria-hidden="true" />
        <button type="button" class="hud-pill__motion" @click="motionPaused = !motionPaused">
          {{ motionPaused ? '恢复动效' : '暂停动效' }}
        </button>
      </div>
    </div>

    <!-- 右下角待批 Gate 定位点（仅存在待批项且未遮挡手机底卡时出现） -->
    <button
      v-if="openGates.length > 0 && !(mobile && popoverOpen)"
      type="button"
      class="hud-br-gate is-warn"
      :title="`定位待批 Gate (${openGates.length})`"
      :aria-label="`定位待批 Gate (${openGates.length})`"
      @click="focusNextGate"
    >
      <span class="hud-br-gate__dot" />
    </button>

    <!-- 点选星体就地轻卡片（桌面端沿径向外侧弹性浮现；手机端贴底部 TabBar 上方滑出） -->
    <Transition :name="mobile ? 'sp-sheet' : 'sp-pop'">
      <section
        v-if="popoverOpen"
        ref="popoverEl"
        class="star-popover"
        :class="{ 'is-mobile': mobile }"
        :style="mobile ? undefined : popoverStyle"
        role="dialog"
        aria-label="星体详情"
        @pointerdown.stop
      >
        <template v-if="activeRun && activePlanet && (selectedType === 'planet' || selectedType === 'moon')">
          <header class="sp-head">
            <span class="sp-run-glyph"><OpusIcon name="branch" /></span>
            <div class="sp-head__copy">
              <div class="sp-title" :title="`Run · ${activeRun.title}`">{{ activePlanet.title }}</div>
            </div>
            <span class="sp-run-status" :class="{ 'is-warn': activePlanet.status === 'gate' }">
              {{ activePlanet.status === 'gate' ? '等待审批' : orchStatusLabels[activeRun.status] }}
            </span>
            <button type="button" class="sp-icon-btn" aria-label="关闭" @click="closePopover"><OpusIcon name="x" /></button>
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
            <li v-for="row in activeRunRows" :key="row.key" class="sp-run-task__row">
              <span class="sp-run-task__key" :title="row.task?.title">{{ row.title }}</span>
              <span v-if="row.gate" class="sp-run-status is-warn" :title="row.gate.summary">等待审批</span>
              <span v-else-if="row.task" class="sp-run-status" :class="{ 'is-ok': row.task.status === 'succeeded', 'is-failed': row.task.status === 'failed' }">
                {{ orchStatusLabels[row.task.status] ?? row.task.status }}
              </span>
              <button v-if="row.task?.sessionId" type="button" class="sp-btn" :disabled="openingSession" @click="openRunSession(row.task)">打开会话</button>
              <div v-if="row.gate" class="sp-gate__btns">
                <button type="button" class="sp-btn sp-btn--primary" :disabled="decidingGates.has(row.gate.id) || submittedGates.has(row.gate.id)" @click="resolveRunGate(activeRun.id, row.gate.id, 'approve')">批准</button>
                <button type="button" class="sp-btn" :disabled="decidingGates.has(row.gate.id) || submittedGates.has(row.gate.id)" @click="resolveRunGate(activeRun.id, row.gate.id, 'deny')">拒绝</button>
              </div>
            </li>
          </ul>
        </template>

        <template v-else-if="selectedType === 'planet' && activePlanet && activeStar">
          <header class="sp-head">
            <span class="sp-dot" :style="{ background: activeOrbit?.colorHex || 'var(--accent)' }" />
            <div class="sp-head__copy">
              <div class="sp-title" :title="activePlanet.title">{{ activePlanet.title }}</div>
              <div class="sp-sub">{{ activePlanet.name }}<template v-if="activePlanet.status === 'running'"> · 运行中</template> · {{ activeStar.name }} · {{ activeOrbit?.requests ?? 0 }} req</div>
            </div>
            <button type="button" class="sp-icon-btn" title="进入 Agent 对话页" aria-label="进入 Agent 对话页" @click="openInRealChat">
              <OpusIcon name="external" />
            </button>
            <button type="button" class="sp-icon-btn" title="关闭" aria-label="关闭" @click="closePopover">
              <OpusIcon name="x" />
            </button>
          </header>

          <div v-if="activePlanet.status === 'gate' && activePlanet.gate?.state === 'open'" class="sp-gates">
            <div v-for="gate in activePlanet.gates" :key="gate.id" class="sp-gate">
              <div class="sp-gate__title">⚠ {{ gate.label }}</div>
              <div class="sp-gate__cmd">{{ gate.command }}</div>
              <div v-if="gate.id === activePlanet.gate.id" class="sp-gate__btns">
                <button type="button" class="sp-btn sp-btn--primary" @click="resolveGate(gate.id, true)">批准放行</button>
                <button type="button" class="sp-btn" @click="resolveGate(gate.id, false)">拒绝</button>
              </div>
            </div>
          </div>

          <div v-else class="sp-summary">
            <span v-if="!latestMessages.length" class="sp-summary__text">暂无消息历史</span>
            <div v-for="(msg, i) in latestMessages" :key="i" class="sp-summary__line">
              <span class="sp-summary__role">{{ msg.role === 'user' ? '你' : (msg.tool || 'Agent') }}</span>
              <span class="sp-summary__text">{{ msg.text }}</span>
            </div>
          </div>

          <form class="sp-composer" @submit.prevent="handleSubmitMessage">
            <input ref="msgInputEl" v-model="draftMessage" type="text" placeholder="发送指令…" />
            <button type="submit" class="sp-btn sp-btn--primary" aria-label="发送">↑</button>
          </form>
        </template>

        <template v-else-if="selectedType === 'moon' && activePlanet && activeMoon">
          <header class="sp-head">
            <span class="sp-dot" :style="{ background: PROVIDER_COLORS[activeMoon.provider]?.hex || '#3b82f6' }" />
            <div class="sp-head__copy">
              <div class="sp-title">{{ activeMoon.name }} · {{ activeMoon.role }}</div>
              <div class="sp-sub">隶属 {{ activePlanet.name }} · {{ activeMoon.status === 'running' ? '运行中' : '待命' }}</div>
            </div>
            <button type="button" class="sp-icon-btn" aria-label="关闭" @click="closePopover"><OpusIcon name="x" /></button>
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
            <button type="button" class="sp-icon-btn" aria-label="关闭" @click="closePopover"><OpusIcon name="x" /></button>
          </header>
          <div class="sp-orbits">
            <button
              v-for="(orb, idx) in sortedActiveOrbits"
              :key="orb.provider"
              type="button"
              class="sp-orbit-row sp-orbit-row--btn"
              @click="focusOrbitPlanet(activeStar.id, orb.provider)"
            >
              <span class="sp-dot" :style="{ background: orb.colorHex }" />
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
            <button type="button" class="sp-icon-btn" aria-label="关闭" @click="closePopover"><OpusIcon name="x" /></button>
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
            <button type="button" class="sp-icon-btn" aria-label="关闭" @click="closePopover"><OpusIcon name="x" /></button>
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

.run-orbit-glyph {
  position: absolute;
  top: 0;
  left: 0;
  width: 13px;
  height: 13px;
  border-radius: 50%;
  background: var(--bg);
  pointer-events: none;
}

.run-orbit-glyph :deep(svg) {
  display: block;
  width: 100%;
  height: 100%;
  fill: none;
  stroke: currentColor;
  stroke-width: 2.6;
  stroke-linecap: round;
  opacity: var(--run-icon-opacity, 1);
}

.universe-empty {
  position: absolute;
  inset: 0;
  display: grid;
  place-content: center;
  justify-items: center;
  gap: 12px;
  text-align: center;
}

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

.sp-btn:hover {
  background: var(--surface-2);
}

.sp-btn--primary {
  background: var(--accent);
  color: var(--accent-ink);
  border-color: var(--accent);
  font-weight: 500;
}

.sp-btn--primary:hover {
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
