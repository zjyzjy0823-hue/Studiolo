/**
 * Studiolo 多星系空间视图的核心数据模型与物理动效算法。
 *
 * 规则：
 * 1. 每台宿主机节点为一颗恒星（Star），在线时对时空点阵产生微弱引力场；
 * 2. 每个 Agent（provider）拥有专属轨道，按累计请求量由内向外排布，换轨带欠阻尼弹簧与光扫；
 * 3. 同轨行星与卫星按 2π / N 弹簧平滑平分圆周；
 * 4. 消息与跨星系协作采用抛物线变速拖尾子弹，带出膛后坐力、命中散射微粒与点阵尾波。
 */

import type { OrchDispatch, OrchRun, OrchRunDetail } from '../../services/orch'
import type { AdapterProvider, AgentNode, ChatMessage, ChatSession, PermissionRequestCard } from '../../types/fleet'

export type StarPlatformIcon = 'apple' | 'ubuntu' | 'windows' | 'client'
export type PlanetStatus = 'running' | 'gate' | 'idle'
export type SessionPlanetTier = 'full' | 'anchor'
export type MoonStatus = 'running' | 'idle' | 'failed' | 'done'
export type UniverseProvider = 'hermes' | 'codex' | 'opencode' | 'claude' | 'antigravity' | 'mock'

export interface OrchRunProjection {
  id: string
  title: string
  status: OrchRun['status']
  activityAt: number
  nodeId: string | null
  tasks: Array<{
    id?: string
    key: string
    title: string
    status: string
    attempts: number
    sessionId: string | null
    gateId: string | null
    nodeId: string | null
    provider?: string | null
  }>
  pendingGates?: Array<{ id: string; taskKey: string | null; summary: string }>
}

export interface UniverseBodyTarget {
  type: 'planet' | 'moon' | 'star' | 'client' | 'core'
  id: string
  parentId?: string
}

export interface AgentOrbit {
  provider: UniverseProvider
  label: string
  colorHex: string
  requests: number
  phase: number
  r: number
  targetR: number
  /** 换轨欠阻尼弹簧径向速度 */
  rVel: number
  /** 换轨晋升扫描光弧进度（0 表示未激活，0..1 扫过整圈） */
  sweep: number
  speed: number
  rank: number
}

export interface UniverseStar {
  id: string
  icon: StarPlatformIcon
  name: string
  fullName: string
  x: number
  y: number
  online: boolean
  /** 上线冷启动点亮波进度 0..1 */
  bootWave: number
  coreR: number
  hoverScale: number
  runPhase: number
  agentOrbits: AgentOrbit[]
}

export interface UniverseMoon {
  id: string
  /** 卫星对应的 Agent 类型（默认继承母行星，用于绘制对应 Agent 头像） */
  provider: UniverseProvider
  name: string
  role: string
  status: MoonStatus
  angle: number
  targetAngle: number
  angleVel: number
  r: number
  targetR: number
  /** 0..1 切线抛射入轨进度 */
  birth: number
  /** 0..1 蓝色子轨道圆规描边展开进度 */
  orbitDraw: number
  /** 工作中周期性向母星发射数据微粒的计时相位 */
  pingPhase: number
  hoverScale: number
  returning: boolean
  /** 0..1 螺旋回流进度 */
  retT: number
  retStartAngle: number
}

export interface UniverseGate {
  id: string
  label: string
  command: string
  state: 'open' | 'approved' | 'denied'
}

export interface UniverseMessage {
  role: 'user' | 'assistant'
  tool?: string
  text: string
}

export interface UniversePlanet {
  id: string
  kind?: 'session' | 'run'
  sessionTier?: SessionPlanetTier
  starId: string
  provider: UniverseProvider
  name: string
  title: string
  worktree: string
  status: PlanetStatus
  angle: number
  targetAngle: number
  /** 同轨平分时的角度弹簧速度 */
  angleVel: number
  radius: number
  birth: number
  /** 命中弹性鼓胀进度 1 -> 0 */
  hitPop: number
  /** 发射出膛微后坐力位移 */
  recoilX: number
  recoilY: number
  /** 悬停磁性微放大插值 1.0 -> 1.16 */
  hoverScale: number
  moonPhaseRun: number
  moonPhaseIdle: number
  gate?: UniverseGate
  gates: UniverseGate[]
  messages: UniverseMessage[]
  moons: UniverseMoon[]
  realSessionKey: string
}

export interface ClientBeacon {
  id: string
  name: string
  x: number
  y: number
  r: number
  pulse: number
  recoilX: number
  recoilY: number
  muzzleFlash: number
  hoverScale: number
}

/** Studiolo Core 中枢网关节点（位于 Client 与各宿主机 Agent Node 之间） */
export interface CoreHub {
  id: string
  name: string
  x: number
  y: number
  r: number
  online: boolean
  pulse: number
  recoilX: number
  recoilY: number
  muzzleFlash: number
  hoverScale: number
}

export interface TracerBulletRelay {
  kind: TracerBullet['kind']
  toPlanetId?: string | null
  toClient?: boolean
  color: string
  text?: string
  fromName?: string
  outbox?: boolean
  bend?: number
}

export interface TracerBullet {
  kind: 'prompt' | 'reply' | 'cross' | 'spawn' | 'outbox' | 'gatePing'
  fromPt: { x: number; y: number }
  toPlanetId: string | null
  toClient: boolean
  /** 若为 true，则本段先飞向 Studiolo Core，命中 Core 后自动转发 relay 下一跳 */
  toCore?: boolean
  relay?: TracerBulletRelay
  color: string
  text: string
  fromName: string
  bend: number
  u: number
  speed: number
  outbox: boolean
  stalled: boolean
  /** 离线恢复上线时的蓄力二次点火倒计时（>0 时短暂蓄力微缩再爆发） */
  reigniteT: number
  stalledBasePt?: { x: number; y: number }
  trail: Array<{ x: number; y: number }>
}

export interface UniverseRipple {
  x: number
  y: number
  r: number
  maxR: number
  alpha: number
  color: string
}

/** 轻量微粒：支持命中散射（scatter）、新建行星向心吸积（accrete）与卫星汇报微点（data） */
export interface UniverseSpark {
  kind: 'scatter' | 'accrete' | 'muzzle'
  x: number
  y: number
  vx: number
  vy: number
  targetX?: number
  targetY?: number
  life: number
  maxLife: number
  size: number
  color: string
}

export const ORBIT_SLOTS = [48, 84, 120, 156] as const
export const FULL_PLANET_RADIUS = 5.5
export const ANCHOR_PLANET_RADIUS = FULL_PLANET_RADIUS * 0.9
export const MAX_EXTRA_SESSIONS_PER_ORBIT = 5
export const MOON_RADIUS = { running: 14.5, idle: 21.5 } as const
export const RUN_RING_COLOR = '#34ee9f'
export const SESSION_WINDOW = 24 * 60 * 60 * 1000
export const RUN_WINDOW = 30 * 60 * 1000
export const REPLY_BULLET_THROTTLE_MS = 800

/**
 * 同步各会话已见 assistant 消息 ID 集合，并返回本次新增了 assistant 消息的会话 key 列表。
 * 严格基于消息 id 集合做差，不依赖数组长度（兼容裁剪与流式原地更新）。
 */
export function diffNewAssistantMessageSessions(
  seenBySession: Map<string, Set<string>>,
  messagesBySession: Readonly<Record<string, readonly Pick<ChatMessage, 'id' | 'role'>[] | undefined>>,
  options: { seedOnly?: boolean } = {},
): string[] {
  const newSessions: string[] = []
  const activeKeys = new Set<string>()

  for (const [sKey, messages] of Object.entries(messagesBySession)) {
    if (!sKey) continue
    activeKeys.add(sKey)
    const prevIds = seenBySession.get(sKey)
    const nextIds = new Set<string>()
    let hasNewAssistant = false

    for (const msg of messages ?? []) {
      if (msg.role !== 'assistant' || !msg.id) continue
      nextIds.add(msg.id)
      if (!options.seedOnly && (!prevIds || !prevIds.has(msg.id))) {
        hasNewAssistant = true
      }
    }

    seenBySession.set(sKey, nextIds)
    if (hasNewAssistant) newSessions.push(sKey)
  }

  for (const key of seenBySession.keys()) {
    if (!activeKeys.has(key)) seenBySession.delete(key)
  }

  return newSessions
}

/**
 * 同一会话在节流窗口内最多发射一次回复光弹。
 * 允许发射时记录时间戳并返回 true，否则返回 false。
 */
export function allowThrottledSessionReply(
  lastFiredAtBySession: Map<string, number>,
  sessionKey: string,
  now: number,
  throttleMs = REPLY_BULLET_THROTTLE_MS,
): boolean {
  const lastFired = lastFiredAtBySession.get(sessionKey)
  if (lastFired !== undefined && now - lastFired < throttleMs) return false
  lastFiredAtBySession.set(sessionKey, now)
  return true
}

function timeInMilliseconds(value: number | string | undefined): number {
  if (value === undefined) return 0
  const numeric = Number(value)
  if (Number.isFinite(numeric)) return numeric < 1e12 ? numeric * 1000 : numeric
  return Date.parse(String(value)) || 0
}

export function sessionActivityAt(session: ChatSession, messages: ChatMessage[] | undefined): number {
  let lastTurn = timeInMilliseconds(session.lastTurnAt)
  for (const message of messages ?? []) {
    if (message.role === 'system' || message.delivery === 'failed' || message.inferredCreatedAt) continue
    lastTurn = Math.max(lastTurn, timeInMilliseconds(message.createdAt))
  }
  return lastTurn || timeInMilliseconds(session.updatedAt)
}

export function isActiveRun(run: Pick<OrchRun, 'status'>): boolean {
  return run.status === 'running' || run.status === 'queued'
}

export function isRetryableTask(task: { id?: string; status: string }): boolean {
  return Boolean(task.id) && (task.status === 'failed' || task.status === 'skipped')
}

export function hasRetryableTasks(run: Pick<OrchRunProjection, 'tasks'>): boolean {
  return run.tasks.some(task => task.status === 'failed' || task.status === 'skipped')
}

export function collectFocusableBodies(
  stars: UniverseStar[],
  planets: UniversePlanet[],
  core: Pick<CoreHub, 'id'>,
  client: Pick<ClientBeacon, 'id'>,
): UniverseBodyTarget[] {
  if (!stars.length) return []
  const targets: UniverseBodyTarget[] = []
  for (const star of stars) {
    targets.push({ type: 'star', id: star.id })
    for (const planet of planets) {
      if (planet.starId !== star.id || planet.kind === 'run') continue
      targets.push({ type: 'planet', id: planet.id })
    }
    for (const planet of planets) {
      if (planet.starId !== star.id || planet.kind !== 'run') continue
      targets.push({ type: 'planet', id: planet.id })
      for (const moon of planet.moons) {
        if (moon.returning) continue
        targets.push({ type: 'moon', id: moon.id, parentId: planet.id })
      }
    }
  }
  targets.push({ type: 'core', id: core.id })
  targets.push({ type: 'client', id: client.id })
  return targets
}

export function hasPendingGate(run: Pick<OrchRunProjection, 'pendingGates' | 'tasks'>): boolean {
  return run.pendingGates !== undefined
    ? run.pendingGates.length > 0
    : run.tasks.some(task => Boolean(task.gateId))
}

function sessionOrbitKey(item: {
  nodeId?: string
  provider?: AdapterProvider | UniverseProvider
  session?: Pick<ChatSession, 'nodeId' | 'provider'>
}): string {
  const nodeId = item.session?.nodeId ?? item.nodeId ?? ''
  const rawProvider = item.session?.provider ?? item.provider
  const provider = rawProvider ? mapProvider(rawProvider) : ''
  return `${nodeId}::${provider}`
}

export function selectVisibleSessions<
  T extends {
    activityAt: number
    nodeId?: string
    provider?: AdapterProvider | UniverseProvider
    session?: Pick<ChatSession, 'nodeId' | 'provider'>
  },
>(sessions: T[], now: number): { anchor: T[]; full: T[]; archivedCount: number } {
  const groups = new Map<string, T[]>()
  for (const session of sessions) {
    const orbitKey = sessionOrbitKey(session)
    const list = groups.get(orbitKey)
    if (list) list.push(session)
    else groups.set(orbitKey, [session])
  }

  const anchor: T[] = []
  const full: T[] = []
  const cutoff = now - SESSION_WINDOW

  for (const list of groups.values()) {
    list.sort((a, b) => b.activityAt - a.activityAt)
    // 每条 (nodeId, provider) 轨道无条件常驻最近 1 条会话作为锚点
    anchor.push(list[0])
    // 除锚点外，24h 内有过活动的会话按时间倒序每组最多再加 5 条
    let extraCount = 0
    for (let i = 1; i < list.length && extraCount < MAX_EXTRA_SESSIONS_PER_ORBIT; i++) {
      const candidate = list[i]
      if (candidate.activityAt > cutoff && candidate.activityAt <= now && candidate.activityAt > 0) {
        full.push(candidate)
        extraCount++
      }
    }
  }

  anchor.sort((a, b) => b.activityAt - a.activityAt)
  full.sort((a, b) => b.activityAt - a.activityAt)
  return { anchor, full, archivedCount: sessions.length - anchor.length - full.length }
}

export function selectVisibleRuns(runs: OrchRunProjection[], now: number): OrchRunProjection[] {
  return runs
    .filter(run => hasPendingGate(run) || isActiveRun(run) || (run.activityAt > now - RUN_WINDOW && run.activityAt <= now))
    .sort((a, b) =>
      Number(hasPendingGate(b)) - Number(hasPendingGate(a))
      || Number(isActiveRun(b)) - Number(isActiveRun(a))
      || b.activityAt - a.activityAt,
    )
    .slice(0, 3)
}

export function isRunDetailFresh(run: Pick<OrchRun, 'id' | 'status' | 'updatedAt'>, detail?: OrchRunDetail): boolean {
  if (!detail || detail.run.status !== run.status) return false
  const detailUpdated = Date.parse(detail.run.updatedAt)
  const listUpdated = Date.parse(run.updatedAt)
  if (Number.isFinite(detailUpdated) && Number.isFinite(listUpdated)) {
    return detailUpdated >= listUpdated
  }
  return true
}

export function planRunDetailRefresh(
  listedRuns: Pick<OrchRun, 'id' | 'status' | 'updatedAt'>[],
  projectedRuns: OrchRunProjection[],
  visibleRuns: OrchRunProjection[],
  cachedDetails: ReadonlyMap<string, OrchRunDetail>,
  options: { priorityId?: string; selectedId?: string } = {},
): { immediate: string[]; background: string[] } {
  const listedById = new Map(listedRuns.map(run => [run.id, run]))
  const visibleIds = new Set(visibleRuns.map(run => run.id))
  const needsDetail = (run: OrchRunProjection) => {
    const listed = listedById.get(run.id)
    return !listed || !isRunDetailFresh(listed, cachedDetails.get(run.id))
  }

  const immediate: string[] = []
  const background: string[] = []
  for (const run of projectedRuns) {
    const refreshNeeded = isActiveRun(run) || hasPendingGate(run) || needsDetail(run)
    if (run.id === options.priorityId
      || ((visibleIds.has(run.id) || run.id === options.selectedId) && refreshNeeded)) {
      immediate.push(run.id)
    } else if (refreshNeeded) {
      background.push(run.id)
    }
  }
  return { immediate, background }
}

function getMaxAgentOrbitRadius(star: UniverseStar): number {
  return star.agentOrbits.length > 0
    ? Math.max(...star.agentOrbits.map(orbit => orbit.targetR))
    : ORBIT_SLOTS[0]
}

export function getRunOrbitRadius(star: UniverseStar): number {
  return getMaxAgentOrbitRadius(star) + 48
}

export const PROVIDER_COLORS: Record<UniverseProvider, { label: string; hex: string }> = {
  hermes: { label: 'Hermes', hex: '#8b5cf6' },
  codex: { label: 'Codex', hex: '#10b981' },
  opencode: { label: 'OpenCode', hex: '#3b82f6' },
  claude: { label: 'Claude', hex: '#d97706' },
  antigravity: { label: 'Antigravity', hex: '#f97316' },
  mock: { label: 'Mock', hex: '#6366f1' },
}

/** 浅色主题下 provider 色深一档（对比度均 ≥ 4.5:1，避免浅底发灰） */
export const PROVIDER_COLORS_LIGHT: Record<UniverseProvider, string> = {
  hermes: '#7c3aed',
  codex: '#047857',
  opencode: '#2563eb',
  claude: '#b45309',
  antigravity: '#c2410c',
  mock: '#4f46e5',
}

export function getProviderColor(provider: UniverseProvider, isDark: boolean): string {
  if (isDark) return PROVIDER_COLORS[provider]?.hex ?? '#6366f1'
  return PROVIDER_COLORS_LIGHT[provider] ?? PROVIDER_COLORS[provider]?.hex ?? '#4f46e5'
}

export function shortestAngleDelta(from: number, to: number): number {
  let d = (to - from) % (Math.PI * 2)
  if (d > Math.PI) d -= Math.PI * 2
  if (d < -Math.PI) d += Math.PI * 2
  return d
}

/** 按请求量降序重排宿主机上的 Agent 轨道；返回发生晋升的轨道列表 */
export function syncOrbitRanks(star: UniverseStar): AgentOrbit[] {
  const sorted = [...star.agentOrbits].sort((a, b) => b.requests - a.requests)
  const promoted: AgentOrbit[] = []
  sorted.forEach((orb, idx) => {
    const prevRank = orb.rank
    orb.rank = idx
    orb.targetR = ORBIT_SLOTS[idx] ?? (ORBIT_SLOTS[ORBIT_SLOTS.length - 1] + (idx - ORBIT_SLOTS.length + 1) * 36)
    if (idx < prevRank) {
      orb.sweep = 0.01
      promoted.push(orb)
    }
  })
  return promoted
}

export function syncEqualSpacing(stars: UniverseStar[], planets: UniversePlanet[]): void {
  for (const star of stars) {
    const occupiedOrbits = star.agentOrbits.filter(orb =>
      planets.some(p => p.kind !== 'run' && p.starId === star.id && p.provider === orb.provider),
    )
    if (occupiedOrbits.length !== star.agentOrbits.length) {
      star.agentOrbits = occupiedOrbits
    }
    syncOrbitRanks(star)
    for (const orb of star.agentOrbits) {
      const peers = planets.filter(p => p.kind !== 'run'
        && p.starId === star.id && p.provider === orb.provider)
      const count = Math.max(1, peers.length)
      peers.forEach((planet, idx) => {
        planet.targetAngle = orb.phase + (idx / count) * Math.PI * 2
      })
    }
    const runs = planets.filter(p => p.kind === 'run' && p.starId === star.id)
    runs.forEach((run, idx) => {
      run.targetAngle = star.runPhase + (idx / runs.length) * Math.PI * 2
    })
  }
  for (const planet of planets) {
    for (const st of ['running', 'idle'] as const) {
      const peers = planet.moons.filter(m => !m.returning && (m.status === 'running' ? 'running' : 'idle') === st)
      const basePhase = st === 'running' ? planet.moonPhaseRun : planet.moonPhaseIdle
      const count = Math.max(1, peers.length)
      peers.forEach((moon, idx) => {
        moon.targetAngle = basePhase + (idx / count) * Math.PI * 2
      })
    }
  }
}

export function bulletEase(u: number): number {
  const clamped = Math.max(0, Math.min(1, u))
  return 1 - Math.pow(1 - clamped, 2.55)
}

export function parabolaPoint(
  a: { x: number; y: number },
  b: { x: number; y: number },
  bend: number,
  t: number,
): { x: number; y: number } {
  const mx = (a.x + b.x) / 2
  const my = (a.y + b.y) / 2
  const dx = b.x - a.x
  const dy = b.y - a.y
  const cpX = mx - dy * bend
  const cpY = my + dx * bend
  const mt = 1 - t
  return {
    x: mt * mt * a.x + 2 * mt * t * cpX + t * t * b.x,
    y: mt * mt * a.y + 2 * mt * t * cpY + t * t * b.y,
  }
}

export function getPlanetPosition(stars: UniverseStar[], planet: UniversePlanet): { x: number; y: number } {
  const star = stars.find(s => s.id === planet.starId)
  if (!star) return { x: 0, y: 0 }
  const orb = star.agentOrbits.find(o => o.provider === planet.provider)
  const r = planet.kind === 'run'
    ? getRunOrbitRadius(star)
    : orb?.r ?? 46
  return {
    x: star.x + Math.cos(planet.angle) * r + planet.recoilX,
    y: star.y + Math.sin(planet.angle) * r + planet.recoilY,
  }
}

export function getMoonPosition(
  stars: UniverseStar[],
  planet: UniversePlanet,
  moon: UniverseMoon,
): { x: number; y: number } {
  const pp = getPlanetPosition(stars, planet)
  if (moon.returning) {
    // 半圈收缩螺旋卷回母星核心
    const eased = 1 - Math.pow(1 - moon.retT, 2)
    const dist = moon.r * (1 - eased)
    const spiralAngle = moon.retStartAngle + eased * Math.PI * 1.15
    return { x: pp.x + Math.cos(spiralAngle) * dist, y: pp.y + Math.sin(spiralAngle) * dist }
  }
  if (moon.birth < 1) {
    // 切线弧线甩入蓝轨
    const eased = 1 - Math.pow(1 - moon.birth, 3)
    const dist = moon.r * eased
    const flingAngle = moon.angle - (1 - eased) * 1.05
    return { x: pp.x + Math.cos(flingAngle) * dist, y: pp.y + Math.sin(flingAngle) * dist }
  }
  return { x: pp.x + Math.cos(moon.angle) * moon.r, y: pp.y + Math.sin(moon.angle) * moon.r }
}

function mapPlatformIcon(platform: string | null | undefined): StarPlatformIcon {
  const lower = (platform || '').toLowerCase()
  if (lower.includes('mac') || lower.includes('darwin')) return 'apple'
  if (lower.includes('win')) return 'windows'
  return 'ubuntu'
}

function mapProvider(provider: AdapterProvider | UniverseProvider): UniverseProvider {
  if (provider === 'dsh' || provider === 'claude') return 'claude'
  if (provider === 'openclaw') return 'hermes'
  if (provider === 'hermes' || provider === 'codex' || provider === 'opencode' || provider === 'antigravity' || provider === 'mock') {
    return provider
  }
  return 'antigravity'
}

function isActiveDispatch(dispatch: OrchDispatch): boolean {
  return dispatch.status === 'leased' || dispatch.status === 'running'
}

export function projectOrchRun(run: OrchRun, detail?: OrchRunDetail): OrchRunProjection {
  const tasks = detail?.tasks ?? []
  const taskKeys = new Map(tasks.map(task => [task.id, task.key]))
  const pendingGates = (detail?.gates ?? []).filter(gate => gate.status === 'pending').map(gate => ({
    id: gate.id,
    taskKey: taskKeys.get(gate.taskId ?? '') ?? null,
    summary: gate.summary,
  }))
  // A rejected dispatch has a nodeId too. Prefer a node executing now, then the last dispatch that opened a session.
  const dispatches = tasks.flatMap(task => task.dispatches)
    .filter(dispatch => isActiveDispatch(dispatch) || dispatch.sessionId)
    .sort((a, b) => Number(isActiveDispatch(b)) - Number(isActiveDispatch(a)) || Date.parse(b.createdAt) - Date.parse(a.createdAt))

  return {
    id: run.id,
    title: run.title,
    status: run.status,
    activityAt: timeInMilliseconds(run.finishedAt ?? run.updatedAt),
    nodeId: dispatches[0]?.nodeId ?? null,
    pendingGates,
    tasks: tasks.map(task => {
      const dispatch = dispatches.find(item => item.taskId === task.id && (!task.sessionId || item.sessionId === task.sessionId))
      return {
        id: task.id,
        key: task.key,
        title: task.title,
        status: task.status,
        attempts: task.attempts,
        sessionId: task.sessionId ?? dispatch?.sessionId ?? null,
        gateId: pendingGates.find(gate => gate.taskKey === task.key)?.id ?? null,
        nodeId: dispatch?.nodeId ?? null,
        provider: dispatch?.provider ?? task.provider,
      }
    }),
  }
}

export function truncateTitle(title: string, limit: number): string {
  const chars = Array.from(title)
  return chars.length > limit ? `${chars.slice(0, limit - 1).join('')}…` : title
}

function projectTaskMoon(planetId: string, task: OrchRunProjection['tasks'][number]): UniverseMoon {
  const status: MoonStatus = task.status === 'running' || task.status === 'dispatched' ? 'running'
    : task.status === 'succeeded' ? 'done' : task.status === 'failed' ? 'failed' : 'idle'
  const r = status === 'running' ? MOON_RADIUS.running : MOON_RADIUS.idle
  return {
    id: `${planetId}:${task.key}`,
    // Task moons use a vector glyph so the status color also works on avatar-based orbits.
    provider: 'mock',
    name: task.key,
    role: truncateTitle(task.title, 18),
    status,
    angle: 0,
    targetAngle: 0,
    angleVel: 0,
    r,
    targetR: r,
    birth: 1,
    orbitDraw: 1,
    pingPhase: 0,
    hoverScale: 1,
    returning: false,
    retT: 0,
    retStartAngle: 0,
  }
}

function projectRunPlanet(run: OrchRunProjection, star: UniverseStar): UniversePlanet {
  const id = `run:${run.id}`
  const title = `Run · ${truncateTitle(run.title, 18)}`
  const provider = star.agentOrbits[0]?.provider ?? 'hermes'
  const gates = (run.pendingGates ?? run.tasks.flatMap(task =>
    task.gateId ? [{ id: task.gateId, summary: task.title }] : [],
  )).map<UniverseGate>(gate => ({ id: gate.id, label: gate.summary, command: '', state: 'open' }))
  return {
    id,
    kind: 'run',
    starId: star.id,
    provider,
    name: title,
    title,
    worktree: '',
    status: gates.length ? 'gate' : run.status === 'running' ? 'running' : 'idle',
    angle: 0,
    targetAngle: 0,
    angleVel: 0,
    radius: 5.5,
    birth: 1,
    hitPop: 0,
    recoilX: 0,
    recoilY: 0,
    hoverScale: 1,
    moonPhaseRun: 0.4,
    moonPhaseIdle: 2.5,
    gate: gates[0],
    gates,
    messages: [],
    moons: run.tasks.map(task => projectTaskMoon(id, task)),
    realSessionKey: '',
  }
}

export function projectRunPlanets(stars: UniverseStar[], runs: OrchRunProjection[]): UniversePlanet[] {
  return runs.flatMap(run => {
    const star = stars.find(item => item.id === run.nodeId) ?? stars[0]
    return star ? [projectRunPlanet(run, star)] : []
  })
}

export function buildLiveFleetUniverse(
  nodes: AgentNode[],
  sessionsByKey: Record<string, ChatSession>,
  messagesBySession: Record<string, ChatMessage[]>,
  runningBySession: Record<string, string>,
  pendingApprovals: PermissionRequestCard[],
  runs: OrchRunProjection[],
  anchorSessionsByKey: Record<string, ChatSession> = {},
): { stars: UniverseStar[]; planets: UniversePlanet[]; client: ClientBeacon; core: CoreHub } {
  const layouts = [
    { x: -135, y: -18 },
    { x: 215, y: -66 },
    { x: 175, y: 142 },
    { x: -135, y: 175 },
  ]
  const stars: UniverseStar[] = []
  const planets: UniversePlanet[] = []

  nodes.forEach((node, idx) => {
    const pos = nodes.length === 1
      ? { x: 0, y: 0 }
      : layouts[idx] ?? { x: (idx % 3 - 1) * 260, y: Math.floor(idx / 3) * 210 - 30 }
    const nodeSessions = Object.entries(sessionsByKey).filter(([, s]) => s.nodeId === node.id)
    const nodeAnchorSessions = Object.entries(anchorSessionsByKey).filter(([, s]) => s.nodeId === node.id)
    const providerBuckets = new Map<UniverseProvider, Array<[string, ChatSession]>>()
    const anchorByProvider = new Map<UniverseProvider, [string, ChatSession]>()

    // 1. 节点已就绪（status === 'ready'）的 adapter 各自拥有一条轨道（即便一条会话都没有）
    for (const adapter of node.adapters ?? []) {
      if (!adapter?.provider || adapter.status !== 'ready') continue
      const prov = mapProvider(adapter.provider)
      if (!providerBuckets.has(prov)) providerBuckets.set(prov, [])
    }

    // 2. 每条 provider 轨道的锚点会话（最近一条，无条件保留）
    for (const [sKey, session] of nodeAnchorSessions) {
      const prov = mapProvider(session.provider)
      if (!providerBuckets.has(prov)) providerBuckets.set(prov, [])
      if (!anchorByProvider.has(prov)) anchorByProvider.set(prov, [sKey, session])
    }

    // 3. 除锚点外的 24h 内额外会话
    for (const [sKey, session] of nodeSessions) {
      const prov = mapProvider(session.provider)
      if (anchorByProvider.get(prov)?.[0] === sKey) continue
      const list = providerBuckets.get(prov) ?? []
      list.push([sKey, session])
      providerBuckets.set(prov, list)
    }

    const agentOrbits: AgentOrbit[] = []
    function addSessionPlanet(
      sKey: string, session: ChatSession, prov: UniverseProvider,
      ordinal: number, sessionTier: SessionPlanetTier, angle = 0,
    ) {
      const meta = PROVIDER_COLORS[prov]
      const gates = pendingApprovals
        .filter(a => a.nodeId === node.id && a.provider === session.provider && a.sessionId === session.sessionId)
        .map<UniverseGate>(approval => ({
          id: approval.callId,
          label: approval.title || '待审批命令',
          command: approval.command,
          state: 'open',
        }))
      const gate = gates[0]
      const isRunning = Boolean(runningBySession[sKey])
      const status: PlanetStatus = gate ? 'gate' : isRunning ? 'running' : 'idle'
      const sessMessages = messagesBySession[sKey] ?? []
      const recentMsgs: UniverseMessage[] = sessMessages.slice(-6).map(m => ({
        role: m.role === 'user' ? 'user' : 'assistant',
        text: m.text || (m.toolCalls?.length ? `调用了 ${m.toolCalls.length} 个工具` : '（事件帧）'),
      }))
      planets.push({
        id: `live-${sKey}`,
        kind: 'session',
        sessionTier,
        realSessionKey: sKey,
        starId: node.id,
        provider: prov,
        name: `${meta.label} #${ordinal}`,
        title: session.title?.trim() || session.sessionId,
        worktree: session.worktreePath ? session.worktreePath.split(/[\\/]/).pop() || 'wt' : 'main',
        status,
        angle,
        targetAngle: angle,
        angleVel: 0,
        radius: sessionTier === 'anchor' ? ANCHOR_PLANET_RADIUS : FULL_PLANET_RADIUS,
        birth: 1,
        hitPop: 0,
        recoilX: 0,
        recoilY: 0,
        hoverScale: 1,
        moonPhaseRun: 0.4,
        moonPhaseIdle: 2.5,
        gate,
        gates,
        messages: recentMsgs,
        moons: [],
      })
    }

    function addEmptyAnchorPlanet(prov: UniverseProvider, angle = 0) {
      const meta = PROVIDER_COLORS[prov]
      planets.push({
        id: `anchor-${node.id}-${prov}`,
        kind: 'session',
        sessionTier: 'anchor',
        realSessionKey: '',
        starId: node.id,
        provider: prov,
        name: meta.label,
        title: '',
        worktree: '',
        status: 'idle',
        angle,
        targetAngle: angle,
        angleVel: 0,
        radius: ANCHOR_PLANET_RADIUS,
        birth: 1,
        hitPop: 0,
        recoilX: 0,
        recoilY: 0,
        hoverScale: 1,
        moonPhaseRun: 0.4,
        moonPhaseIdle: 2.5,
        gate: undefined,
        gates: [],
        messages: [],
        moons: [],
      })
    }

    let oIdx = 0
    for (const [prov, extraList] of providerBuckets.entries()) {
      const anchorEntry = anchorByProvider.get(prov)
      const allOrbitSessions: Array<[string, ChatSession]> = [
        ...(anchorEntry ? [anchorEntry] : []),
        ...extraList,
      ]
      const reqCount = allOrbitSessions.length > 0
        ? allOrbitSessions.reduce((acc, [k]) => acc + Math.max(2, (messagesBySession[k] ?? []).length), 0)
        : 1
      const meta = PROVIDER_COLORS[prov]
      const slotR = ORBIT_SLOTS[oIdx] ?? (ORBIT_SLOTS[ORBIT_SLOTS.length - 1] + (oIdx - ORBIT_SLOTS.length + 1) * 36)
      const phase = -1.8 + oIdx * 1.4
      const beforePlanetCount = planets.length

      let ordinal = 1
      if (anchorEntry) {
        addSessionPlanet(anchorEntry[0], anchorEntry[1], prov, ordinal++, 'anchor', phase)
      } else if (extraList.length === 0) {
        addEmptyAnchorPlanet(prov, phase)
      }
      for (const [key, session] of extraList) {
        addSessionPlanet(key, session, prov, ordinal++, 'full', phase)
      }
      if (planets.length === beforePlanetCount) continue

      agentOrbits.push({
        provider: prov,
        label: meta.label,
        colorHex: meta.hex,
        requests: reqCount,
        phase,
        r: slotR,
        targetR: slotR,
        rVel: 0,
        sweep: 0,
        speed: Math.max(0.08, 0.22 - oIdx * 0.04),
        rank: oIdx,
      })
      oIdx++
    }

    stars.push({
      id: node.id,
      icon: mapPlatformIcon(node.platform),
      name: node.name,
      fullName: node.name,
      x: pos.x,
      y: pos.y,
      online: node.status === 'online',
      bootWave: 0,
      coreR: 16.5,
      hoverScale: 1,
      runPhase: -0.61,
      agentOrbits,
    })
  })

  planets.push(...projectRunPlanets(stars, runs))
  syncEqualSpacing(stars, planets)
  for (const star of stars) {
    if (star.online) continue
    for (const orbit of star.agentOrbits) {
      orbit.r = orbit.targetR
      orbit.sweep = 0
    }
  }
  for (const planet of planets) {
    planet.angle = planet.targetAngle
    for (const moon of planet.moons) moon.angle = moon.targetAngle
  }

  return {
    stars,
    planets,
    client: { id: 'client-beacon', name: 'Client', x: -405, y: 140, r: 14.5, pulse: 0, recoilX: 0, recoilY: 0, muzzleFlash: 0, hoverScale: 1 },
    core: { id: 'studiolo-core', name: 'Core', x: -308, y: 76, r: 16, online: true, pulse: 0, recoilX: 0, recoilY: 0, muzzleFlash: 0, hoverScale: 1 },
  }
}
