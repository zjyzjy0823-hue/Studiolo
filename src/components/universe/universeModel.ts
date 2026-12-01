/**
 * Studiolo 多星系空间视图的核心数据模型与物理动效算法。
 *
 * 规则：
 * 1. 每台宿主机节点为一颗恒星（Star），在线时对时空点阵产生微弱引力场；
 * 2. 每个 Agent（provider）拥有专属轨道，按累计请求量由内向外排布，换轨带欠阻尼弹簧与光扫；
 * 3. 同轨行星与卫星按 2π / N 弹簧平滑平分圆周；
 * 4. 消息与跨星系协作采用抛物线变速拖尾子弹，带出膛后坐力、命中散射微粒与点阵尾波。
 */

import type { AdapterProvider, AgentNode, ChatMessage, ChatSession, PermissionRequestCard } from '../../types/fleet'

export type StarPlatformIcon = 'apple' | 'ubuntu' | 'windows' | 'client'
export type PlanetStatus = 'running' | 'gate' | 'idle'
export type MoonStatus = 'running' | 'idle'
export type UniverseProvider = 'hermes' | 'codex' | 'opencode' | 'claude' | 'antigravity' | 'mock'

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
  messages: UniverseMessage[]
  moons: UniverseMoon[]
  realSessionKey?: string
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
export const MOON_RADIUS = { running: 14.5, idle: 21.5 } as const

export const PROVIDER_COLORS: Record<UniverseProvider, { label: string; hex: string }> = {
  hermes: { label: 'Hermes', hex: '#8b5cf6' },
  codex: { label: 'Codex', hex: '#10b981' },
  opencode: { label: 'OpenCode', hex: '#3b82f6' },
  claude: { label: 'Claude', hex: '#d97706' },
  antigravity: { label: 'Antigravity', hex: '#2563eb' },
  mock: { label: 'Mock', hex: '#6366f1' },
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
    syncOrbitRanks(star)
    for (const orb of star.agentOrbits) {
      const peers = planets.filter(p => p.starId === star.id && p.provider === orb.provider)
      const count = Math.max(1, peers.length)
      peers.forEach((planet, idx) => {
        planet.targetAngle = orb.phase + (idx / count) * Math.PI * 2
      })
    }
  }
  for (const planet of planets) {
    for (const st of ['running', 'idle'] as const) {
      const peers = planet.moons.filter(m => !m.returning && m.status === st)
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
  const r = orb ? orb.r : 46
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

export function createDemoUniverse(): {
  stars: UniverseStar[]
  planets: UniversePlanet[]
  client: ClientBeacon
  core: CoreHub
} {
  const stars: UniverseStar[] = [
    {
      id: 'star-mac', icon: 'apple', name: 'MacBook', fullName: 'MacBook-Studio',
      x: -135, y: -18, online: true, bootWave: 0, coreR: 16.5, hoverScale: 1,
      agentOrbits: [
        { provider: 'hermes', label: 'Hermes', colorHex: PROVIDER_COLORS.hermes.hex, requests: 42, phase: -2.1, r: 48, targetR: 48, rVel: 0, sweep: 0, speed: 0.22, rank: 0 },
        { provider: 'codex', label: 'Codex', colorHex: PROVIDER_COLORS.codex.hex, requests: 26, phase: 0.4, r: 84, targetR: 84, rVel: 0, sweep: 0, speed: 0.14, rank: 1 },
        { provider: 'opencode', label: 'OpenCode', colorHex: PROVIDER_COLORS.opencode.hex, requests: 14, phase: 2.2, r: 120, targetR: 120, rVel: 0, sweep: 0, speed: 0.09, rank: 2 },
      ],
    },
    {
      id: 'star-gpu', icon: 'ubuntu', name: 'Ubuntu', fullName: 'Ubuntu-GPU-01',
      x: 215, y: -72, online: true, bootWave: 0, coreR: 16, hoverScale: 1,
      agentOrbits: [
        { provider: 'codex', label: 'Codex', colorHex: PROVIDER_COLORS.codex.hex, requests: 35, phase: -0.9, r: 48, targetR: 48, rVel: 0, sweep: 0, speed: 0.2, rank: 0 },
        { provider: 'claude', label: 'Claude', colorHex: PROVIDER_COLORS.claude.hex, requests: 19, phase: 1.8, r: 84, targetR: 84, rVel: 0, sweep: 0, speed: 0.12, rank: 1 },
        { provider: 'antigravity', label: 'Antigravity', colorHex: PROVIDER_COLORS.antigravity.hex, requests: 11, phase: 0.3, r: 120, targetR: 120, rVel: 0, sweep: 0, speed: 0.09, rank: 2 },
      ],
    },
    {
      id: 'star-win', icon: 'windows', name: 'Win11', fullName: 'Win11-Lab',
      x: 175, y: 142, online: false, bootWave: 0, coreR: 15, hoverScale: 1,
      agentOrbits: [
        { provider: 'hermes', label: 'Hermes', colorHex: PROVIDER_COLORS.hermes.hex, requests: 8, phase: -1.1, r: 48, targetR: 48, rVel: 0, sweep: 0, speed: 0.08, rank: 0 },
      ],
    },
  ]

  const planets: UniversePlanet[] = [
    {
      id: 'p-hermes-1', starId: 'star-mac', provider: 'hermes',
      name: 'Hermes #1', title: '架构总管 · 协同调度', worktree: 'wt/main',
      status: 'running', angle: -2.1, targetAngle: -2.1, angleVel: 0, radius: 5.8,
      birth: 1, hitPop: 0, recoilX: 0, recoilY: 0, hoverScale: 1,
      moonPhaseRun: 0.4, moonPhaseIdle: 2.6,
      messages: [
        { role: 'user', text: '统筹阶段 0 安全加固与前端 P1 清理。' },
        { role: 'assistant', tool: 'subagent ×2 · 运行中', text: '已分配 2 项并行子任务，正在汇总执行进度。' },
      ],
      moons: [
        { id: 'm-1', provider: 'hermes', name: 'Scout', role: '检索子代理', status: 'running', angle: 0.4, targetAngle: 0.4, angleVel: 0, r: MOON_RADIUS.running, targetR: MOON_RADIUS.running, birth: 1, orbitDraw: 1, pingPhase: 0.2, hoverScale: 1, returning: false, retT: 0, retStartAngle: 0 },
        { id: 'm-2', provider: 'hermes', name: 'Spec', role: '核对子代理', status: 'idle', angle: 3.5, targetAngle: 3.5, angleVel: 0, r: MOON_RADIUS.idle, targetR: MOON_RADIUS.idle, birth: 1, orbitDraw: 1, pingPhase: 0.6, hoverScale: 1, returning: false, retT: 0, retStartAngle: 0 },
      ],
    },
    {
      id: 'p-codex-1', starId: 'star-mac', provider: 'codex',
      name: 'Codex #1', title: '修复 /inbox/preview 白名单', worktree: 'wt/d-204',
      status: 'gate', angle: 0.4, targetAngle: 0.4, angleVel: 0, radius: 5.6,
      birth: 1, hitPop: 0, recoilX: 0, recoilY: 0, hoverScale: 1,
      moonPhaseRun: 0.4, moonPhaseIdle: 2.6,
      gate: { id: 'gate-01', label: '批 pytest 回归', command: 'pytest backend/tests/test_fleet_relay_and_blobs.py -q', state: 'open' },
      messages: [
        { role: 'user', text: '移除对 node.allowed_roots_json 的信任，改为 Core 静态白名单。' },
        { role: 'assistant', tool: '等待审批', text: '变更已就绪，等待批准执行回归测试。' },
      ],
      moons: [],
    },
    {
      id: 'p-codex-2', starId: 'star-mac', provider: 'codex',
      name: 'Codex #2', title: 'client-log 大小上限与轮转', worktree: 'wt/d-206',
      status: 'running', angle: 0.4 + Math.PI, targetAngle: 0.4 + Math.PI, angleVel: 0, radius: 5.4,
      birth: 1, hitPop: 0, recoilX: 0, recoilY: 0, hoverScale: 1,
      moonPhaseRun: 0.4, moonPhaseIdle: 2.6,
      messages: [
        { role: 'assistant', tool: 'edit_file(routes.py)', text: '正在补齐日志大小上限与自动轮转单测。' },
      ],
      moons: [],
    },
    {
      id: 'p-oc-1', starId: 'star-mac', provider: 'opencode',
      name: 'OpenCode #1', title: '前端 P1 字段兼容回退', worktree: 'wt/d-205',
      status: 'idle', angle: 2.2, targetAngle: 2.2, angleVel: 0, radius: 5.3,
      birth: 1, hitPop: 0, recoilX: 0, recoilY: 0, hoverScale: 1,
      moonPhaseRun: 0.4, moonPhaseIdle: 2.6,
      messages: [
        { role: 'assistant', tool: '待命', text: '当前会话空闲，可直接发送新指令唤醒。' },
      ],
      moons: [],
    },
    {
      id: 'p-gpu-codex-1', starId: 'star-gpu', provider: 'codex',
      name: 'Codex-G1', title: 'SQLite 单事务压测', worktree: 'wt/g-301',
      status: 'running', angle: -0.9, targetAngle: -0.9, angleVel: 0, radius: 5.6,
      birth: 1, hitPop: 0, recoilX: 0, recoilY: 0, hoverScale: 1,
      moonPhaseRun: 0.4, moonPhaseIdle: 2.6,
      messages: [
        { role: 'assistant', tool: 'bench_sqlite.py', text: '正在执行高并发事务压测与延迟采样。' },
      ],
      moons: [
        { id: 'm-3', provider: 'codex', name: 'Bench', role: '压测子代理', status: 'running', angle: 1.4, targetAngle: 1.4, angleVel: 0, r: MOON_RADIUS.running, targetR: MOON_RADIUS.running, birth: 1, orbitDraw: 1, pingPhase: 0.5, hoverScale: 1, returning: false, retT: 0, retStartAngle: 0 },
      ],
    },
    {
      id: 'p-gpu-claude-1', starId: 'star-gpu', provider: 'claude',
      name: 'Claude-R1', title: '合并前 Diff 终审', worktree: 'wt/g-305',
      status: 'gate', angle: 1.8, targetAngle: 1.8, angleVel: 0, radius: 5.6,
      birth: 1, hitPop: 0, recoilX: 0, recoilY: 0, hoverScale: 1,
      moonPhaseRun: 0.4, moonPhaseIdle: 2.6,
      gate: { id: 'gate-02', label: '批合并 wt/g-305', command: 'git merge --no-ff wt/g-305 (+34/-9)', state: 'open' },
      messages: [
        { role: 'assistant', tool: '655 passed', text: '审阅完成，等待批复合并。' },
      ],
      moons: [],
    },
    {
      id: 'p-gpu-agy-1', starId: 'star-gpu', provider: 'antigravity',
      name: 'AGY-01', title: '跨端联调验证', worktree: 'wt/g-309',
      status: 'running', angle: 0.3, targetAngle: 0.3, angleVel: 0, radius: 5.5,
      birth: 1, hitPop: 0, recoilX: 0, recoilY: 0, hoverScale: 1,
      moonPhaseRun: 0.4, moonPhaseIdle: 2.6,
      messages: [
        { role: 'assistant', tool: 'browser e2e', text: '正在执行浏览器端到端回归巡检。' },
      ],
      moons: [],
    },
    {
      id: 'p-win-1', starId: 'star-win', provider: 'hermes',
      name: 'Win-Audit', title: 'Windows 路径验证', worktree: 'wt/w-09',
      status: 'idle', angle: -1.1, targetAngle: -1.1, angleVel: 0, radius: 5.2,
      birth: 1, hitPop: 0, recoilX: 0, recoilY: 0, hoverScale: 1,
      moonPhaseRun: 0.4, moonPhaseIdle: 2.6,
      messages: [
        { role: 'assistant', tool: '节点离线', text: 'Win11-Lab 当前离线，新指令将暂存于 Core 队列。' },
      ],
      moons: [],
    },
  ]

  syncEqualSpacing(stars, planets)
  planets.forEach(p => {
    p.angle = p.targetAngle
    p.moons.forEach(m => { m.angle = m.targetAngle })
  })

  return {
    stars,
    planets,
    client: { id: 'client-beacon', name: 'Client', x: -405, y: 140, r: 14.5, pulse: 0, recoilX: 0, recoilY: 0, muzzleFlash: 0, hoverScale: 1 },
    core: { id: 'studiolo-core', name: 'Core', x: -308, y: 76, r: 16, online: true, pulse: 0, recoilX: 0, recoilY: 0, muzzleFlash: 0, hoverScale: 1 },
  }
}

function mapPlatformIcon(platform: string | null | undefined): StarPlatformIcon {
  const lower = (platform || '').toLowerCase()
  if (lower.includes('mac') || lower.includes('darwin')) return 'apple'
  if (lower.includes('win')) return 'windows'
  return 'ubuntu'
}

function mapProvider(provider: AdapterProvider): UniverseProvider {
  if (provider === 'dsh') return 'claude'
  if (provider === 'openclaw') return 'hermes'
  if (provider === 'hermes' || provider === 'codex' || provider === 'opencode' || provider === 'antigravity' || provider === 'mock') {
    return provider
  }
  return 'antigravity'
}

export function buildLiveFleetUniverse(
  nodes: AgentNode[],
  sessionsByKey: Record<string, ChatSession>,
  messagesBySession: Record<string, ChatMessage[]>,
  runningBySession: Record<string, string>,
  pendingApprovals: PermissionRequestCard[],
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
    const pos = layouts[idx] ?? { x: (idx % 3 - 1) * 260, y: Math.floor(idx / 3) * 210 - 30 }
    const nodeSessions = Object.entries(sessionsByKey).filter(([, s]) => s.nodeId === node.id)
    const providerBuckets = new Map<UniverseProvider, Array<[string, ChatSession]>>()

    for (const [sKey, session] of nodeSessions) {
      const prov = mapProvider(session.provider)
      const list = providerBuckets.get(prov) ?? []
      list.push([sKey, session])
      providerBuckets.set(prov, list)
    }

    if (providerBuckets.size === 0) {
      const fallbackProv: UniverseProvider = node.adapters[0] ? mapProvider(node.adapters[0].provider) : 'hermes'
      providerBuckets.set(fallbackProv, [])
    }

    const agentOrbits: AgentOrbit[] = []
    let oIdx = 0
    for (const [prov, sessList] of providerBuckets.entries()) {
      const reqCount = Math.max(1, sessList.reduce((acc, [k]) => acc + Math.max(2, (messagesBySession[k] ?? []).length), 0))
      const meta = PROVIDER_COLORS[prov]
      agentOrbits.push({
        provider: prov,
        label: meta.label,
        colorHex: meta.hex,
        requests: reqCount,
        phase: -1.8 + oIdx * 1.4,
        r: ORBIT_SLOTS[oIdx] ?? 156,
        targetR: ORBIT_SLOTS[oIdx] ?? 156,
        rVel: 0,
        sweep: 0,
        speed: node.status === 'online' ? Math.max(0.08, 0.22 - oIdx * 0.04) : 0,
        rank: oIdx,
      })
      oIdx++

      sessList.forEach(([sKey, session], pIdx) => {
        const approval = pendingApprovals.find(a => a.nodeId === node.id && a.sessionId === session.sessionId)
        const isRunning = Boolean(runningBySession[sKey])
        const status: PlanetStatus = approval ? 'gate' : isRunning ? 'running' : 'idle'
        const sessMessages = messagesBySession[sKey] ?? []
        const recentMsgs: UniverseMessage[] = sessMessages.slice(-6).map(m => ({
          role: m.role === 'user' ? 'user' : 'assistant',
          text: m.text || (m.toolCalls?.length ? `调用了 ${m.toolCalls.length} 个工具` : '（事件帧）'),
        }))
        planets.push({
          id: `live-${sKey}`,
          realSessionKey: sKey,
          starId: node.id,
          provider: prov,
          name: `${meta.label} #${pIdx + 1}`,
          title: session.title || session.sessionId,
          worktree: session.worktreePath ? session.worktreePath.split(/[\\/]/).pop() || 'wt' : 'main',
          status,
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
          gate: approval ? {
            id: approval.callId,
            label: '待审批命令',
            command: approval.command,
            state: 'open',
          } : undefined,
          messages: recentMsgs.length ? recentMsgs : [{ role: 'assistant', text: '该会话暂无消息历史，可直接发指令测试。' }],
          moons: [],
        })
      })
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
      agentOrbits,
    })
  })

  syncEqualSpacing(stars, planets)
  planets.forEach(p => { p.angle = p.targetAngle })

  return {
    stars,
    planets,
    client: { id: 'client-beacon', name: 'Client', x: -405, y: 140, r: 14.5, pulse: 0, recoilX: 0, recoilY: 0, muzzleFlash: 0, hoverScale: 1 },
    core: { id: 'studiolo-core', name: 'Core', x: -308, y: 76, r: 16, online: true, pulse: 0, recoilX: 0, recoilY: 0, muzzleFlash: 0, hoverScale: 1 },
  }
}
