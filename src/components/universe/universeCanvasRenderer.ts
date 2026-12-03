/**
 * Studiolo 零文字纯净星系 Canvas 绘制引擎（全 10 项微动效细节版）。
 *
 * 包含细节：
 * 1. 高密时空点阵：叠加鼠标轻量引力透镜 + 在线恒星微弱静态引力弯折 + 飞行子弹尾波拨动；
 * 2. 运行中行星轨道贴合渐变弧形尾迹；
 * 3. 换轨晋升扫描光弧；
 * 4. 出膛微后坐力与发射闪芒；
 * 5. 命中弹性鼓胀与微粒散射 + 新行星向心吸积光点；
 * 6. 卫星圆规描轨展开、切线抛射、工作中数据微点回传与螺旋回流；
 * 7. 悬停磁性微放大与轨道轻聚焦提亮。
 */

import {
  MOON_RADIUS,
  PLANET_TITLE_MAX_WIDTH,
  RUN_RING_COLOR,
  formatPlanetTitle,
  getMoonPosition,
  getPlanetPosition,
  getProviderColor,
  getRunOrbitRadius,
  type ClientBeacon,
  type CoreHub,
  type StarPlatformIcon,
  type TracerBullet,
  type UniversePlanet,
  type UniverseProvider,
  type UniverseRipple,
  type UniverseSpark,
  type UniverseStar,
} from './universeModel'
import { drawDebrisArc, type ArcGeometry } from './nebulaArc'
import { FONT_SCALE_OPTIONS } from '../../composables/useFontScale'

export interface UniversePalette {
  bg: string
  surface: string
  line: string
  lineStrong: string
  text: string
  textMuted: string
  accent: string
  ok: string
  warn: string
  danger: string
  moonBlue: string
  isDark?: boolean
}

export interface CameraState {
  x: number
  y: number
  zoom: number
}

export interface RenderSelection {
  type: 'planet' | 'moon' | 'star' | 'client' | 'core'
  id: string
}

export interface PointerFieldState {
  x: number
  y: number
  strength: number
}

export interface PlanetSendIndicator {
  status: 'pending' | 'failed'
  message?: string
}

export const PLANET_TITLE_ZOOM_CLOSE = 1.15
export const PLANET_TITLE_ZOOM_FAR = 0.85
export { PLANET_TITLE_MAX_WIDTH }
export const PLANET_TITLE_FADE_MS = 200

export function shouldShowPlanetTitle(
  zoom: number,
  flags: { selected: boolean; hovered: boolean; running: boolean; gate: boolean },
): boolean {
  if (zoom < PLANET_TITLE_ZOOM_FAR) return false
  if (zoom >= PLANET_TITLE_ZOOM_CLOSE) return true
  return flags.selected || flags.hovered || flags.running || flags.gate
}

export function stepPlanetTitleVisibility(
  visibilityMap: Map<string, number>,
  stars: readonly UniverseStar[],
  planets: readonly UniversePlanet[],
  zoom: number,
  selection: RenderSelection,
  hovered: RenderSelection | null,
  dtMs: number,
  immediate = false,
): void {
  const starById = new Map(stars.map(star => [star.id, star]))
  const activeIds = new Set<string>()
  const delta = Math.max(0, dtMs) / PLANET_TITLE_FADE_MS

  for (const planet of planets) {
    if (planet.kind === 'run' || !planet.title) continue
    const star = starById.get(planet.starId)
    if (!star) continue
    activeIds.add(planet.id)

    const isActiveGate = star.online && planet.status === 'gate' && (!planet.gate || planet.gate.state === 'open')
    const isRunning = star.online && planet.status === 'running' && !isActiveGate
    const visible = shouldShowPlanetTitle(zoom, {
      selected: selection.type === 'planet' && selection.id === planet.id,
      hovered: hovered?.type === 'planet' && hovered.id === planet.id,
      running: isRunning,
      gate: isActiveGate,
    })

    const current = visibilityMap.get(planet.id)
    if (current === undefined || immediate) {
      visibilityMap.set(planet.id, visible ? 1 : 0)
    } else if (visible) {
      visibilityMap.set(planet.id, Math.min(1, current + delta))
    } else {
      visibilityMap.set(planet.id, Math.max(0, current - delta))
    }
  }

  for (const id of visibilityMap.keys()) {
    if (!activeIds.has(id)) visibilityMap.delete(id)
  }
}

const AGENT_PATHS: Record<Exclude<UniverseProvider, 'hermes'>, Path2D[]> = {
  codex: [
    new Path2D('M8.086.457a6.105 6.105 0 0 1 3.046-.415c1.333.153 2.521.72 3.564 1.7a.117.117 0 0 0 .107.029c1.408-.346 2.762-.224 4.061.366l.063.03.154.076c1.357.703 2.33 1.77 2.918 3.198.278.679.418 1.388.421 2.126a5.655 5.655 0 0 1-.18 1.631.167.167 0 0 0 .04.155 5.982 5.982 0 0 1 1.578 2.891c.385 1.901-.01 3.615-1.183 5.14l-.182.22a6.063 6.063 0 0 1-2.934 1.851.162.162 0 0 0-.108.102c-.255.736-.511 1.364-.987 1.992-1.199 1.582-2.962 2.462-4.948 2.451-1.583-.008-2.986-.587-4.21-1.736a.145.145 0 0 0-.14-.032c-.518.167-1.04.191-1.604.185a5.924 5.924 0 0 1-2.595-.622 6.058 6.058 0 0 1-2.146-1.781c-.203-.269-.404-.522-.551-.821a7.74 7.74 0 0 1-.495-1.283 6.11 6.11 0 0 1-.017-3.064.166.166 0 0 0 .008-.074.115.115 0 0 0-.037-.064 5.958 5.958 0 0 1-1.38-2.202 5.196 5.196 0 0 1-.333-1.589 6.915 6.915 0 0 1 .188-2.132c.45-1.484 1.309-2.648 2.577-3.493.282-.188.55-.334.802-.438.286-.12.573-.22.861-.304a.129.129 0 0 0 .087-.087A6.016 6.016 0 0 1 5.635 2.31C6.315 1.464 7.132.846 8.086.457zm-.804 7.85a.848.848 0 0 0-1.473.842l1.694 2.965-1.688 2.848a.849.849 0 0 0 1.46.864l1.94-3.272a.849.849 0 0 0 .007-.854l-1.94-3.393zm5.446 6.24a.849.849 0 0 0 0 1.695h4.848a.849.849 0 0 0 0-1.696h-4.848z'),
  ],
  opencode: [new Path2D('M16 6H8v12h8V6zm4 16H4V2h16v20z')],
  claude: [
    new Path2D('M4.709 15.955l4.72-2.647.08-.23-.08-.128H9.2l-.79-.048-2.698-.073-2.339-.097-2.266-.122-.571-.121L0 11.784l.055-.352.48-.321.686.06 1.52.103 2.278.158 1.652.097 2.449.255h.389l.055-.157-.134-.098-.103-.097-2.358-1.596-2.552-1.688-1.336-.972-.724-.491-.364-.462-.158-1.008.656-.722.881.06.225.061.893.686 1.908 1.476 2.491 1.833.365.304.145-.103.019-.073-.164-.274-1.355-2.446-1.446-2.49-.644-1.032-.17-.619a2.97 2.97 0 0 1-.104-.729L6.283.134 6.696 0l.996.134.42.364.62 1.414 1.002 2.229 1.555 3.03.456.898.243.832.091.255h.158V9.01l.128-1.706.237-2.095.23-2.695.08-.76.376-.91.747-.492.584.28.48.685-.067.444-.286 1.851-.559 2.903-.364 1.942h.212l.243-.242.985-1.306 1.652-2.064.73-.82.85-.904.547-.431h1.033l.76 1.129-.34 1.166-1.064 1.347-.881 1.142-1.264 1.7-.79 1.36.073.11.188-.02 2.856-.606 1.543-.28 1.841-.315.833.388.091.395-.328.807-1.969.486-2.309.462-3.439.813-.042.03.049.061 1.549.146.662.036h1.622l3.02.225.79.522.474.638-.079.485-1.215.62-1.64-.389-3.829-.91-1.312-.329h-.182v.11l1.093 1.068 2.006 1.81 2.509 2.33.127.578-.322.455-.34-.049-2.205-1.657-.851-.747-1.926-1.62h-.128v.17l.444.649 2.345 3.521.122 1.08-.17.353-.608.213-.668-.122-1.374-1.925-1.415-2.167-1.143-1.943-.14.08-.674 7.254-.316.37-.729.28-.607-.461-.322-.747.322-1.476.389-1.924.315-1.53.286-1.9.17-.632-.012-.042-.14.018-1.434 1.967-2.18 2.945-1.726 1.845-.414.164-.717-.37.067-.662.401-.589 2.388-3.036 1.44-1.882.93-1.086-.006-.158h-.055L4.132 18.56l-1.13.146-.487-.456.061-.746.231-.243 1.908-1.312-.006.006z'),
  ],
  antigravity: [
    new Path2D('M21.751 22.607c1.34 1.005 3.35.335 1.508-1.508C17.73 15.74 18.904 1 12.037 1 5.17 1 6.342 15.74.815 21.1c-2.01 2.009.167 2.511 1.507 1.506 5.192-3.517 4.857-9.714 9.715-9.714 4.857 0 4.522 6.197 9.714 9.715z'),
  ],
  mock: [new Path2D('M12 3 4.5 6v6c0 4.5 3.2 7.8 7.5 9 4.3-1.2 7.5-4.5 7.5-9V6z')],
}
const OPENCODE_INNER_PATH = new Path2D('M16 12H8v6h8v-6z')
/** Studiolo Core 官方几何 S 徽标（取自 opus-icons.ts） */
const STUDIOLO_CORE_PATH = new Path2D('M4 4h16v4.96h-2.88V6.08h-1.76v2.88H8.32v2.72H20V20H8.64v-3.04H6.88V20H4v-4.32h11.36v-2.56H4Z')

const hermesAvatar = new Image()
hermesAvatar.src = '/hermes-agent.png'
const OFFLINE_GRAY = '#808080'
const OFFLINE_ALPHA = 0.6
const LIGHT_ORBIT_BASE_ALPHA = 0.22
const DARK_ORBIT_BASE_ALPHA = 0.2
const LIGHT_OFFLINE_ORBIT_MAX_ALPHA = 0.14
const DARK_OFFLINE_ORBIT_MAX_ALPHA = 0.15
const ORBIT_PROVIDER_TINT_ALPHA = 0.1
const ORBIT_PROVIDER_TINT_HIGHLIGHT_ALPHA = 0.12
const grayscaleColors = new Map<string, string>()
let colorSampleContext: CanvasRenderingContext2D | null = null
let grayscaleHermesAvatar: HTMLCanvasElement | undefined

function adjustRgbaAlpha(color: string, transform: (alpha: number) => number): string {
  const trimmed = color.trim()
  const commaMatch = trimmed.match(
    /^rgba?\(\s*(\d+(?:\.\d+)?)\s*,\s*(\d+(?:\.\d+)?)\s*,\s*(\d+(?:\.\d+)?)(?:\s*,\s*(\d*\.?\d+)(%?))?\s*\)$/i,
  )
  if (commaMatch) {
    const [, r, g, b, rawA, pct] = commaMatch
    const current = rawA !== undefined ? (pct ? Number(rawA) / 100 : Number(rawA)) : 1
    if (Number.isFinite(current)) {
      const next = Math.max(0, Math.min(1, transform(current)))
      return `rgba(${r}, ${g}, ${b}, ${Number(next.toFixed(4))})`
    }
  }
  const slashMatch = trimmed.match(
    /^rgba?\(\s*(\d+(?:\.\d+)?)\s+(\d+(?:\.\d+)?)\s+(\d+(?:\.\d+)?)(?:\s*\/\s*(\d*\.?\d+)(%?))?\s*\)$/i,
  )
  if (slashMatch) {
    const [, r, g, b, rawA, pct] = slashMatch
    const current = rawA !== undefined ? (pct ? Number(rawA) / 100 : Number(rawA)) : 1
    if (Number.isFinite(current)) {
      const next = Math.max(0, Math.min(1, transform(current)))
      return `rgba(${r}, ${g}, ${b}, ${Number(next.toFixed(4))})`
    }
  }
  return color
}

function strengthenLineStrong(color: string, dark: boolean): string {
  const target = dark ? DARK_ORBIT_BASE_ALPHA : LIGHT_ORBIT_BASE_ALPHA
  return adjustRgbaAlpha(color, alpha => Math.max(alpha, target))
}

function softenOfflineLineStrong(color: string, dark: boolean): string {
  const maxAlpha = dark ? DARK_OFFLINE_ORBIT_MAX_ALPHA : LIGHT_OFFLINE_ORBIT_MAX_ALPHA
  return adjustRgbaAlpha(color, alpha => Math.min(alpha, maxAlpha))
}

function luminance(red: number, green: number, blue: number): number {
  return Math.round(red * 0.2126 + green * 0.7152 + blue * 0.0722)
}

function grayscaleColor(color: string): string {
  const cached = grayscaleColors.get(color)
  if (cached) return cached
  if (!colorSampleContext) {
    const canvas = document.createElement('canvas')
    canvas.width = canvas.height = 1
    colorSampleContext = canvas.getContext('2d', { willReadFrequently: true })
  }
  const ctx = colorSampleContext
  if (!ctx) return OFFLINE_GRAY
  ctx.clearRect(0, 0, 1, 1)
  ctx.fillStyle = color
  ctx.fillRect(0, 0, 1, 1)
  const [red, green, blue, alpha] = ctx.getImageData(0, 0, 1, 1).data
  const gray = luminance(red, green, blue)
  const result = `rgba(${gray}, ${gray}, ${gray}, ${alpha / 255})`
  grayscaleColors.set(color, result)
  return result
}

function getGrayscaleHermesAvatar(): HTMLCanvasElement | undefined {
  if (grayscaleHermesAvatar) return grayscaleHermesAvatar
  const canvas = document.createElement('canvas')
  canvas.width = canvas.height = 64
  const ctx = canvas.getContext('2d')
  if (!ctx) return
  ctx.drawImage(hermesAvatar, 0, 0, canvas.width, canvas.height)
  const pixels = ctx.getImageData(0, 0, canvas.width, canvas.height)
  const data = pixels.data
  for (let i = 0; i < data.length; i += 4) {
    const gray = luminance(data[i], data[i + 1], data[i + 2])
    data[i] = data[i + 1] = data[i + 2] = gray
  }
  ctx.putImageData(pixels, 0, 0)
  grayscaleHermesAvatar = canvas
  return canvas
}

/** 绘制 Studiolo Core 官方几何徽标 */
function drawCoreEmblemIcon(
  ctx: CanvasRenderingContext2D,
  x: number,
  y: number,
  size: number,
  color: string,
): void {
  ctx.save()
  ctx.translate(x, y)
  const scale = size / 24
  ctx.scale(scale, scale)
  ctx.translate(-12, -12)
  ctx.fillStyle = color
  ctx.fill(STUDIOLO_CORE_PATH)
  ctx.restore()
}

function parseHexLuminance(color: string): number | null {
  const hex = color.trim().replace(/^#/, '')
  if (hex.length === 3) {
    const r = parseInt(hex[0] + hex[0], 16)
    const g = parseInt(hex[1] + hex[1], 16)
    const b = parseInt(hex[2] + hex[2], 16)
    return Number.isNaN(r + g + b) ? null : luminance(r, g, b)
  }
  if (hex.length === 6) {
    const r = parseInt(hex.slice(0, 2), 16)
    const g = parseInt(hex.slice(2, 4), 16)
    const b = parseInt(hex.slice(4, 6), 16)
    return Number.isNaN(r + g + b) ? null : luminance(r, g, b)
  }
  return null
}

function isDarkMode(palette: UniversePalette): boolean {
  if (typeof palette.isDark === 'boolean') return palette.isDark
  const lum = parseHexLuminance(palette.bg)
  if (lum !== null) return lum < 128
  return document.documentElement.dataset.mode === 'dark'
}

export function readStudioloPalette(): UniversePalette {
  const cs = getComputedStyle(document.documentElement)
  const get = (name: string, fallback: string) => cs.getPropertyValue(name).trim() || fallback
  const bg = get('--bg', '#fdfdfe')
  const lum = parseHexLuminance(bg)
  const isDark = lum !== null ? lum < 128 : document.documentElement.dataset.mode === 'dark'
  const rawLineStrong = get(
    '--line-strong',
    isDark ? 'rgba(240, 246, 252, 0.2)' : 'rgba(15, 23, 42, 0.22)',
  )
  return {
    bg,
    surface: get('--surface', '#ffffff'),
    line: get('--line', 'rgba(15, 23, 42, 0.09)'),
    lineStrong: strengthenLineStrong(rawLineStrong, isDark),
    text: get('--text', '#121317'),
    textMuted: get('--text-3', '#7c8490'),
    accent: get('--accent', '#121317'),
    ok: get('--ok', '#16803c'),
    warn: get('--warn', '#d97706'),
    danger: get('--danger', '#dc2626'),
    moonBlue: '#3b82f6',
    isDark,
  }
}

function drawPlatformVectorIcon(
  ctx: CanvasRenderingContext2D,
  kind: StarPlatformIcon,
  x: number,
  y: number,
  size: number,
  color: string,
): void {
  ctx.save()
  ctx.translate(x, y)
  ctx.fillStyle = color
  ctx.strokeStyle = color

  if (kind === 'apple') {
    const s = size / 16
    ctx.scale(s, s)
    ctx.beginPath()
    ctx.ellipse(2.2, -9.8, 2.2, 3.6, 0.55, 0, Math.PI * 2)
    ctx.fill()
    ctx.beginPath()
    ctx.moveTo(0, -5.2)
    ctx.bezierCurveTo(-4.8, -6.8, -9.2, -3.2, -8.5, 2.4)
    ctx.bezierCurveTo(-8.0, 6.8, -4.6, 10.2, -1.8, 9.6)
    ctx.bezierCurveTo(-0.5, 9.3, 0.5, 9.3, 1.8, 9.6)
    ctx.bezierCurveTo(4.6, 10.2, 7.6, 7.2, 8.4, 3.6)
    ctx.bezierCurveTo(5.6, 2.4, 5.4, -1.8, 8.1, -3.3)
    ctx.bezierCurveTo(6.6, -5.8, 3.2, -6.4, 0, -5.2)
    ctx.closePath()
    ctx.fill()
  } else if (kind === 'ubuntu') {
    const r = size * 0.48
    ctx.lineWidth = Math.max(1.4, size * 0.12)
    ctx.beginPath()
    ctx.arc(0, 0, r, 0, Math.PI * 2)
    ctx.stroke()
    for (let i = 0; i < 3; i++) {
      const a = (i * Math.PI * 2) / 3 - Math.PI / 6
      ctx.beginPath()
      ctx.arc(Math.cos(a) * r, Math.sin(a) * r, size * 0.17, 0, Math.PI * 2)
      ctx.fill()
    }
  } else if (kind === 'windows') {
    const g = size * 0.11
    const w = size * 0.42
    ctx.fillRect(-w - g * 0.5, -w - g * 0.5, w, w)
    ctx.fillRect(g * 0.5, -w - g * 0.5, w, w)
    ctx.fillRect(-w - g * 0.5, g * 0.5, w, w)
    ctx.fillRect(g * 0.5, g * 0.5, w, w)
  } else {
    const w = size * 0.92
    const h = size * 0.62
    ctx.lineWidth = Math.max(1.4, size * 0.11)
    ctx.beginPath()
    ctx.roundRect(-w / 2, -h / 2 - size * 0.1, w, h, 2)
    ctx.stroke()
    ctx.beginPath()
    ctx.moveTo(0, h / 2 - size * 0.1)
    ctx.lineTo(0, h / 2 + size * 0.18)
    ctx.moveTo(-w * 0.28, h / 2 + size * 0.18)
    ctx.lineTo(w * 0.28, h / 2 + size * 0.18)
    ctx.stroke()
  }
  ctx.restore()
}

function drawAgentPlanetIcon(
  ctx: CanvasRenderingContext2D,
  provider: UniverseProvider,
  x: number,
  y: number,
  size: number,
  color: string,
  muted = false,
  offline = false,
  hermesIdleFilter = 'grayscale(0.84) brightness(1.06)',
): void {
  // Hermes 使用线上圆形微头像，不加外描边；仅节点离线时做灰度处理
  if (provider === 'hermes' && hermesAvatar.complete && hermesAvatar.naturalWidth > 0) {
    const r = size * 0.5
    ctx.save()
    if (muted && !offline) ctx.filter = hermesIdleFilter
    ctx.beginPath()
    ctx.arc(x, y, r, 0, Math.PI * 2)
    ctx.clip()
    const avatar = offline ? getGrayscaleHermesAvatar() : hermesAvatar
    if (avatar) ctx.drawImage(avatar, x - r, y - r, size, size)
    ctx.restore()
    return
  }

  const key = provider === 'hermes' ? 'antigravity' : provider
  const paths = AGENT_PATHS[key] ?? AGENT_PATHS.antigravity
  ctx.save()
  ctx.translate(x, y)
  const scale = size / 24
  ctx.scale(scale, scale)
  ctx.translate(-12, -12)
  ctx.fillStyle = color
  for (const path of paths) {
    ctx.fill(path, 'evenodd')
  }
  if (provider === 'opencode') {
    ctx.globalAlpha *= 0.36
    ctx.fill(OPENCODE_INNER_PATH, 'evenodd')
  }
  ctx.restore()
}

interface GravityWell {
  x: number
  y: number
  r: number
  r2: number
  disp: number
  fade: number
}

/** 深色 #0d1117 与浅色 #fdfdfe 两套主题下的行星三态（running / gate / idle）与轨道锚点视觉标定 */
const STATUS_THEME = {
  dark: {
    // 运行中：高频细密波场（深空贴体辐射）
    runGlowAlpha: [0.16, 0.25] as const,
    runWaveAlpha: 0.78,
    runRimAlpha: [0.34, 0.56] as const,
    runRingColor: RUN_RING_COLOR,
    runRingActiveAlpha: 1.0,
    runRingIdleAlpha: 0.9,
    runAdditive: true,

    // 待审批：余光告警信标（高明度琥珀金）
    gatePrimary: '#f59e0b',
    gateHot: '#fbbf24',
    gateCore: '#fef3c7',
    gateBadgeFill: '#ff9f1a',
    gateGlowAlpha: [0.20, 0.42] as const,
    gateWaveAlpha: 0.92,
    gateBracketAlpha: [0.82, 1.0] as const,

    // 在线空闲（含锚点）：满饱和 + 0.9 主体不透明度，靠有无波场/信标区分运行与空闲
    idleBodyAlpha: 0.9,
    idleLabelAlpha: 0.88,
    anchorIdleBodyAlpha: 0.9,
    anchorIdleLabelAlpha: 0.88,
    activeLabelAlpha: 0.94,
    hermesIdleFilter: 'grayscale(0.86) brightness(0.78)',
  },
  light: {
    // 运行中：高频细密波场（浅底清晰细纹，禁 lighter）
    runGlowAlpha: [0.11, 0.18] as const,
    runWaveAlpha: 0.82,
    runRimAlpha: [0.36, 0.58] as const,
    runRingColor: '#047857',
    runRingActiveAlpha: 0.96,
    runRingIdleAlpha: 0.9,
    runAdditive: false,

    // 待审批：余光告警信标（白底高对比朱琥珀）
    gatePrimary: '#d97706',
    gateHot: '#ea580c',
    gateCore: '#fffbeb',
    gateBadgeFill: '#ea580c',
    gateGlowAlpha: [0.16, 0.34] as const,
    gateWaveAlpha: 0.88,
    gateBracketAlpha: [0.86, 1.0] as const,

    // 在线空闲（含锚点）：满饱和 + 0.9 主体不透明度，靠有无波场/信标区分运行与空闲
    idleBodyAlpha: 0.9,
    idleLabelAlpha: 0.88,
    anchorIdleBodyAlpha: 0.9,
    anchorIdleLabelAlpha: 0.88,
    activeLabelAlpha: 0.94,
    hermesIdleFilter: 'grayscale(0.84) brightness(1.06)',
  },
} as const

type StatusThemeSpec = (typeof STATUS_THEME)[keyof typeof STATUS_THEME]

/**
 * 运行中行星高频细密波场参数：
 * - 普通会话行星：4 圈等距细波贴体连续外扩（周期 1.08s → 发射频率 ~3.70 Hz，波程 7.6u）
 * - Run 行星：3 圈等距细波（周期 0.81s → 同频 ~3.70 Hz，波程 4.85u，严格收束在 14.5 Task 卫星内轨之内）
 */
const RUN_WAVE_SESSION = { count: 4, period: 1.08, reach: 7.6 } as const
const RUN_WAVE_RUN = { count: 3, period: 0.81, reach: 4.85 } as const
const GATE_CYCLE_SECONDS = 2.15

const planetSeedCache = new Map<string, number>()

function hashPlanetSeed(id: string): number {
  const cached = planetSeedCache.get(id)
  if (cached !== undefined) return cached
  let h = 2166136261
  for (let i = 0; i < id.length; i++) {
    h ^= id.charCodeAt(i)
    h = Math.imul(h, 16777619)
  }
  const value = ((h >>> 0) % 1000) / 1000
  planetSeedCache.set(id, value)
  return value
}

/** 单次告警脉冲包络（每 ~2.15s 喊一次后静默锁定），与运行态持续高频微震彻底拉开节奏 */
function gateBeatEnvelope(cycle: number): number {
  return Math.exp(-Math.pow((cycle - 0.08) / 0.085, 2))
}

/** 绘制运行态底层渐变呼吸柔光晕 */
function drawRunningGlow(
  ctx: CanvasRenderingContext2D,
  x: number,
  y: number,
  baseR: number,
  color: string,
  pulse: number,
  alphaScale = 1,
  alphaRange: readonly [number, number] = [0.19, 0.33],
  additive = false,
): void {
  const outerR = baseR * (2.05 + pulse * 0.28)
  ctx.save()
  if (additive) ctx.globalCompositeOperation = 'lighter'
  const grad = ctx.createRadialGradient(x, y, baseR * 0.28, x, y, outerR)
  grad.addColorStop(0, color)
  grad.addColorStop(0.48, color)
  grad.addColorStop(1, 'rgba(0,0,0,0)')
  const [minA, maxA] = alphaRange
  ctx.globalAlpha = (minA + pulse * (maxA - minA)) * alphaScale
  ctx.fillStyle = grad
  ctx.beginPath()
  ctx.arc(x, y, outerR, 0, Math.PI * 2)
  ctx.fill()
  ctx.restore()
}

/**
 * 绘制运行中行星「高频细密波场」：
 * 从行星表面连续不断向外辐射一层追一层的极细同心波纹，匀速传播、振幅轻、贴近本体即淡出，
 * 表达“内部持续运算”的稳定微震感，在波宽、波程、连续性与节奏上与待审批单次粗声呐大波彻底分离。
 */
function drawRunningWaveField(
  ctx: CanvasRenderingContext2D,
  x: number,
  y: number,
  drawRad: number,
  bodyEdge: number,
  isRunPlanet: boolean,
  color: string,
  clock: number,
  seed: number,
  camZoom: number,
  dimFactor: number,
  theme: StatusThemeSpec,
): void {
  const spec = isRunPlanet ? RUN_WAVE_RUN : RUN_WAVE_SESSION
  const strokeComp = 1 / Math.max(0.78, Math.min(1.85, camZoom))
  const rStart = isRunPlanet ? bodyEdge + 0.35 : drawRad + 1.0
  const basePhase = ((clock / spec.period) + seed) % 1

  ctx.save()
  ctx.strokeStyle = color
  if (theme.runAdditive) ctx.globalCompositeOperation = 'lighter'

  // 1. 表面高频微震辐射边缘（仅会话行星绘制；Run 行星已有实体绿环作为辐射源边界）
  if (!isRunPlanet) {
    const rimPulse = 0.5 + 0.5 * Math.sin(basePhase * spec.count * Math.PI * 2)
    const [rimMin, rimMax] = theme.runRimAlpha
    ctx.beginPath()
    ctx.arc(x, y, rStart, 0, Math.PI * 2)
    ctx.globalAlpha = (rimMin + rimPulse * (rimMax - rimMin)) * dimFactor
    ctx.lineWidth = 0.78 * strokeComp
    ctx.stroke()
  }

  // 2. 连续等距细密波列（一层追一层，贴体清晰、极近即淡出）
  for (let i = 0; i < spec.count; i++) {
    const u = (basePhase + i / spec.count) % 1
    const r = rStart + u * spec.reach
    const inFade = u < 0.14 ? Math.sin((u / 0.14) * Math.PI * 0.5) : 1
    const outFade = Math.pow(1 - u, 1.45)
    const alpha = inFade * outFade * theme.runWaveAlpha * dimFactor
    if (alpha <= 0.008) continue

    ctx.beginPath()
    ctx.arc(x, y, r, 0, Math.PI * 2)
    ctx.globalAlpha = alpha
    ctx.lineWidth = (0.42 + (1 - u) * 0.54) * strokeComp
    ctx.stroke()
  }

  ctx.restore()
}

/**
 * 绘制待审批（Gate）底层广域单次声呐大波与暖色光池（先于所有行星本体绘制，不遮挡邻居与文字）。
 * 每 ~2.15s 发出一次粗大远距声呐波（外扩至 bodyEdge + 27），随后静默锁定等待审批，
 * 与运行中连续、细密、近体淡出的高频波场形成彻底反差。
 */
function drawGateUnderlay(
  ctx: CanvasRenderingContext2D,
  x: number,
  y: number,
  bodyEdge: number,
  clock: number,
  seed: number,
  camZoom: number,
  dimFactor: number,
  theme: StatusThemeSpec,
): void {
  const cycle = ((clock / GATE_CYCLE_SECONDS) + seed * 0.65) % 1
  const beat = gateBeatEnvelope(cycle)
  const zoomNorm = Math.max(0.8, camZoom)

  ctx.save()
  // 1. 底层暖色光池（低缩放/远余光下持续形成明显暖色热区，随喊话脉动放大）
  const poolR = bodyEdge * (2.35 + beat * 0.6)
  const grad = ctx.createRadialGradient(x, y, bodyEdge * 0.35, x, y, poolR)
  grad.addColorStop(0, theme.gateHot)
  grad.addColorStop(0.52, theme.gatePrimary)
  grad.addColorStop(1, 'rgba(0,0,0,0)')
  const [gMin, gMax] = theme.gateGlowAlpha
  ctx.globalAlpha = (gMin + beat * (gMax - gMin)) * dimFactor
  ctx.fillStyle = grad
  ctx.beginPath()
  ctx.arc(x, y, poolR, 0, Math.PI * 2)
  ctx.fill()

  // 2. 单次粗大广域声呐波（u in [0, 0.56]，随后 ~0.95s 静默留白，节奏“隔两秒喊一次”）
  const waveStart = 0.02
  const waveDur = 0.56
  const raw = (cycle - waveStart + 1) % 1
  if (raw <= waveDur) {
    const u = raw / waveDur
    const eased = 1 - Math.pow(1 - u, 2.35)
    const r = bodyEdge + 2.0 + eased * 25.0
    const fade = Math.pow(1 - u, 1.35)
    ctx.beginPath()
    ctx.arc(x, y, r, 0, Math.PI * 2)
    ctx.strokeStyle = theme.gateHot
    ctx.globalAlpha = fade * theme.gateWaveAlpha * dimFactor
    ctx.lineWidth = (0.85 + (1 - u) * 1.85) / zoomNorm
    ctx.stroke()
  }
  ctx.restore()
}

/**
 * 绘制待审批（Gate）前景结构：静止 45° 四角菱形锁定框 + 右上角高反差脉冲警示灯。
 * 菱形折角打破星系全圆形视觉单调性且永不旋转，即使静止帧或 Hermes 头像也能一眼识别。
 */
function drawGateOverlay(
  ctx: CanvasRenderingContext2D,
  x: number,
  y: number,
  bodyEdge: number,
  isRunPlanet: boolean,
  clock: number,
  seed: number,
  camZoom: number,
  dimFactor: number,
  bgColor: string,
  theme: StatusThemeSpec,
): void {
  const cycle = ((clock / GATE_CYCLE_SECONDS) + seed * 0.65) % 1
  const beat = gateBeatEnvelope(cycle)
  const zoomNorm = Math.max(0.8, camZoom)
  const badgeComp = 1 / Math.max(0.75, Math.min(1.5, camZoom))

  // Run 行星框紧贴绿环外缘（<= 11.6），保持在 14.5 Task 卫星轨道之内
  const tipDist = isRunPlanet
    ? bodyEdge + 1.9 + beat * 0.8
    : bodyEdge + 3.8 + beat * 1.35
  const arm = isRunPlanet ? 2.8 : 2.55
  const [bMin, bMax] = theme.gateBracketAlpha

  ctx.save()
  // 1. 四角静止菱形锁定折角（北 / 东 / 南 / 西）
  ctx.strokeStyle = beat > 0.35 ? theme.gateHot : theme.gatePrimary
  ctx.globalAlpha = (bMin + beat * (bMax - bMin)) * dimFactor
  ctx.lineWidth = (1.55 + beat * 0.45) / zoomNorm
  ctx.lineCap = 'round'
  ctx.lineJoin = 'round'
  ctx.beginPath()
  // 上顶点
  ctx.moveTo(x - arm, y - tipDist + arm)
  ctx.lineTo(x, y - tipDist)
  ctx.lineTo(x + arm, y - tipDist + arm)
  // 右顶点
  ctx.moveTo(x + tipDist - arm, y - arm)
  ctx.lineTo(x + tipDist, y)
  ctx.lineTo(x + tipDist - arm, y + arm)
  // 下顶点
  ctx.moveTo(x - arm, y + tipDist - arm)
  ctx.lineTo(x, y + tipDist)
  ctx.lineTo(x + arm, y + tipDist - arm)
  // 左顶点
  ctx.moveTo(x - tipDist + arm, y - arm)
  ctx.lineTo(x - tipDist, y)
  ctx.lineTo(x - tipDist + arm, y + arm)
  ctx.stroke()

  // 2. 右上角（-45° 对角空隙处）高反差脉冲琥珀警示灯
  const pipDist = bodyEdge + 0.45
  const pipX = x + Math.SQRT1_2 * pipDist
  const pipY = y - Math.SQRT1_2 * pipDist

  ctx.globalAlpha = dimFactor
  ctx.beginPath()
  ctx.arc(pipX, pipY, 2.85 * badgeComp, 0, Math.PI * 2)
  ctx.fillStyle = bgColor
  ctx.fill()

  ctx.beginPath()
  ctx.arc(pipX, pipY, (1.85 + beat * 0.4) * badgeComp, 0, Math.PI * 2)
  ctx.fillStyle = theme.gateBadgeFill
  ctx.fill()

  ctx.globalAlpha = (0.68 + beat * 0.32) * dimFactor
  ctx.beginPath()
  ctx.arc(pipX, pipY, 0.72 * badgeComp, 0, Math.PI * 2)
  ctx.fillStyle = theme.gateCore
  ctx.fill()

  ctx.restore()
}

/**
 * 绘制行星外圈发送状态轻量弧：
 * - 发送中（pending）：1.5px 细进度弧，以 1 秒/圈旋转
 * - 发送失败（failed）：1.5px 红色细弧，悬停时轻微提亮
 */
function drawPlanetSendIndicator(
  ctx: CanvasRenderingContext2D,
  x: number,
  y: number,
  radius: number,
  status: PlanetSendIndicator['status'],
  color: string,
  dangerColor: string,
  clock: number,
  camZoom: number,
  dimFactor: number,
  hovered: boolean,
): void {
  const zoomNorm = Math.max(0.6, camZoom)
  ctx.save()
  ctx.lineCap = 'round'

  if (status === 'pending') {
    ctx.beginPath()
    ctx.arc(x, y, radius, 0, Math.PI * 2)
    ctx.strokeStyle = color
    ctx.globalAlpha = 0.16 * dimFactor
    ctx.lineWidth = 1.0 / zoomNorm
    ctx.stroke()

    const startAngle = -Math.PI / 2 + clock * Math.PI * 2
    const arcSpan = Math.PI * 0.72
    ctx.beginPath()
    ctx.arc(x, y, radius, startAngle, startAngle + arcSpan)
    ctx.strokeStyle = color
    ctx.globalAlpha = 0.9 * dimFactor
    ctx.lineWidth = 1.5 / zoomNorm
    ctx.stroke()
  } else {
    ctx.beginPath()
    ctx.arc(x, y, radius, 0, Math.PI * 2)
    ctx.strokeStyle = dangerColor
    ctx.globalAlpha = (hovered ? 0.28 : 0.2) * dimFactor
    ctx.lineWidth = 1.0 / zoomNorm
    ctx.stroke()

    const startAngle = -Math.PI * 0.72
    const arcSpan = Math.PI * 1.44
    ctx.beginPath()
    ctx.arc(x, y, radius, startAngle, startAngle + arcSpan)
    ctx.strokeStyle = dangerColor
    ctx.globalAlpha = (hovered ? 1 : 0.92) * dimFactor
    ctx.lineWidth = (hovered ? 1.8 : 1.5) / zoomNorm
    ctx.stroke()
  }

  ctx.restore()
}

/** 绘制选中体的柔光晕（无硬边，衬托头像与星体立体悬浮感） */
function drawSelectionAura(
  ctx: CanvasRenderingContext2D,
  x: number,
  y: number,
  innerR: number,
  color: string,
  clock: number,
  lockT: number,
  intensity: number,
): void {
  const eased = 1 - Math.pow(1 - Math.max(0, Math.min(1, lockT)), 3)
  if (eased <= 0.01) return
  const breathe = 1 + Math.sin(clock * 2.6) * 0.06
  const outerR = innerR * 2.35 * breathe
  ctx.save()
  const grad = ctx.createRadialGradient(x, y, innerR * 0.35, x, y, outerR)
  grad.addColorStop(0, color)
  grad.addColorStop(0.55, color)
  grad.addColorStop(1, 'rgba(0,0,0,0)')
  ctx.globalAlpha = 0.16 * eased * intensity
  ctx.fillStyle = grad
  ctx.beginPath()
  ctx.arc(x, y, outerR, 0, Math.PI * 2)
  ctx.fill()
  ctx.restore()
}

/** 绘制精密光学四段旋转准星（带入场锁焦收束、轻呼吸与对角微游标点） */
function drawSelectionReticle(
  ctx: CanvasRenderingContext2D,
  x: number,
  y: number,
  radius: number,
  color: string,
  clock: number,
  lockT: number,
  camZoom: number,
  compact = false,
  intensity = 1,
): void {
  const t = Math.max(0, Math.min(1, lockT))
  const eased = 1 - Math.pow(1 - t, 3)
  if (eased <= 0.01) return

  // 入场由 1.48x 平滑锁焦收束至 1.0x，随后轻微呼吸
  const lockScale = 1 + (1 - eased) * 0.48
  const breathe = Math.sin(clock * 2.4) * (compact ? 0.25 : 0.42)
  const r = radius * lockScale + breathe
  const zoomNorm = Math.max(0.8, camZoom)
  const rot = clock * (compact ? 0.55 : 0.38) + (1 - eased) * 0.55

  ctx.save()
  ctx.strokeStyle = color
  ctx.fillStyle = color

  // 1. 极细精密基轨环（衬托准星几何层次）
  ctx.beginPath()
  ctx.arc(x, y, r, 0, Math.PI * 2)
  ctx.globalAlpha = 0.16 * eased * intensity
  ctx.lineWidth = 0.7 / zoomNorm
  ctx.stroke()

  // 2. 四段式圆角弧形取景卡口
  const arcSpan = compact ? 0.58 : 0.52
  ctx.globalAlpha = 0.88 * eased * intensity
  ctx.lineWidth = (compact ? 1.15 : 1.45) / zoomNorm
  ctx.lineCap = 'round'
  for (let i = 0; i < 4; i++) {
    const mid = rot + (i * Math.PI) / 2
    ctx.beginPath()
    ctx.arc(x, y, r, mid - arcSpan * 0.5, mid + arcSpan * 0.5)
    ctx.stroke()
  }

  // 3. 大/中星体附加两枚对角精密游标微点
  if (!compact) {
    const dotR = 1.1 / zoomNorm
    const tickDist = r + 2.5
    ctx.globalAlpha = 0.72 * eased * intensity
    for (let i = 0; i < 2; i++) {
      const a = rot + Math.PI / 4 + i * Math.PI
      ctx.beginPath()
      ctx.arc(x + Math.cos(a) * tickDist, y + Math.sin(a) * tickDist, dotR, 0, Math.PI * 2)
      ctx.fill()
    }
  }

  ctx.restore()
}

// Same branch mark as OpusIcon, in the planet layer with the other glyphs.
const runGlyph = new Path2D('M7 8.2v7.6M17 10.2c0 3-2.5 4.8-10 4.8')
for (const [x, y] of [[7, 6], [7, 18], [17, 8]]) {
  runGlyph.moveTo(x + 2.2, y)
  runGlyph.arc(x, y, 2.2, 0, Math.PI * 2)
}

function drawRunGlyph(ctx: CanvasRenderingContext2D, x: number, y: number, radius: number, color: string, alpha: number) {
  const scale = radius * 2.35 / 24
  ctx.save()
  ctx.translate(x - 12 * scale, y - 12 * scale)
  ctx.scale(scale, scale)
  ctx.strokeStyle = color
  ctx.globalAlpha = alpha
  ctx.lineWidth = 2.6
  ctx.lineCap = 'round'
  ctx.stroke(runGlyph)
  ctx.restore()
}

export function renderUniverseFrame(
  ctx: CanvasRenderingContext2D,
  width: number,
  height: number,
  dpr: number,
  cam: CameraState,
  clock: number,
  palette: UniversePalette,
  stars: UniverseStar[],
  planets: UniversePlanet[],
  client: ClientBeacon,
  core: CoreHub,
  bullets: TracerBullet[],
  ripples: UniverseRipple[],
  sparks: UniverseSpark[],
  selection: RenderSelection,
  hovered: RenderSelection | null,
  pointerField?: PointerFieldState,
  selectionAnim = 1,
  debrisArc?: ArcGeometry,
  planetSendStates?: ReadonlyMap<string, PlanetSendIndicator>,
  planetTitleVisibility?: ReadonlyMap<string, number>,
): void {
  ctx.save()
  ctx.scale(dpr, dpr)
  ctx.fillStyle = palette.bg
  ctx.fillRect(0, 0, width, height)

  // 1. 收集所有时空点阵引力井：鼠标悬浮场 + Core 中枢 + 在线恒星静态微弯 + 飞行子弹尾波拨动
  const wells: GravityWell[] = []
  if (pointerField && pointerField.strength > 0.002) {
    const r = 165
    wells.push({ x: pointerField.x, y: pointerField.y, r, r2: r * r, disp: 11.5 * pointerField.strength, fade: 0.48 * pointerField.strength })
  }
  if (core.online) {
    const sx = (core.x - cam.x) * cam.zoom + width / 2
    const sy = (core.y - cam.y) * cam.zoom + height / 2
    const r = Math.max(48, 64 * cam.zoom)
    wells.push({ x: sx, y: sy, r, r2: r * r, disp: 3.2, fade: 0.18 })
  }
  for (const star of stars) {
    if (!star.online) continue
    const sx = (star.x - cam.x) * cam.zoom + width / 2
    const sy = (star.y - cam.y) * cam.zoom + height / 2
    const r = Math.max(54, 72 * cam.zoom)
    wells.push({ x: sx, y: sy, r, r2: r * r, disp: 3.6, fade: 0.22 })
  }
  for (const b of bullets) {
    if (!b.trail.length || b.stalled) continue
    const head = b.trail[b.trail.length - 1]
    const sx = (head.x - cam.x) * cam.zoom + width / 2
    const sy = (head.y - cam.y) * cam.zoom + height / 2
    const r = 56
    wells.push({ x: sx, y: sy, r, r2: r * r, disp: 4.2, fade: 0.14 })
  }

  // 绘制高密时空点阵：未受扭曲静点单次批绘制，受影响点叠加微弯与轻淡化
  const rawStep = 15 * cam.zoom
  const step = Math.max(13, Math.min(21, rawStep))
  const ox = ((-cam.x * cam.zoom + width / 2) % step + step) % step
  const oy = ((-cam.y * cam.zoom + height / 2) % step + step) % step
  const baseAlpha = 0.26
  const baseDotR = 0.95

  ctx.fillStyle = palette.textMuted
  ctx.globalAlpha = baseAlpha
  ctx.beginPath()

  const warpedDots: Array<{ x: number; y: number; r: number; a: number }> = []
  const wellCount = wells.length

  for (let gx = ox - step; gx < width + step; gx += step) {
    for (let gy = oy - step; gy < height + step; gy += step) {
      let offX = 0
      let offY = 0
      let fadeAcc = 0
      let touched = false

      for (let w = 0; w < wellCount; w++) {
        const well = wells[w]
        const dx = gx - well.x
        const dy = gy - well.y
        const dist2 = dx * dx + dy * dy
        if (dist2 < well.r2 && dist2 > 0.01) {
          const dist = Math.sqrt(dist2)
          const u = dist / well.r
          const env = Math.sin(u * Math.PI) * (1 - u)
          const push = env * well.disp
          offX += (dx / dist) * push
          offY += (dy / dist) * push
          fadeAcc = Math.max(fadeAcc, (1 - u) * (1 - u) * well.fade)
          touched = true
        }
      }

      if (touched) {
        warpedDots.push({
          x: gx + offX,
          y: gy + offY,
          r: baseDotR * (1 - 0.16 * fadeAcc),
          a: baseAlpha * (1 - fadeAcc),
        })
      } else {
        ctx.moveTo(gx + baseDotR, gy)
        ctx.arc(gx, gy, baseDotR, 0, Math.PI * 2)
      }
    }
  }
  ctx.fill()

  for (const d of warpedDots) {
    ctx.globalAlpha = d.a
    ctx.beginPath()
    ctx.arc(d.x, d.y, d.r, 0, Math.PI * 2)
    ctx.fill()
  }
  ctx.globalAlpha = 1

  // 进入世界坐标系
  ctx.translate(width / 2, height / 2)
  ctx.scale(cam.zoom, cam.zoom)
  ctx.translate(-cam.x, -cam.y)
  if (debrisArc) drawDebrisArc(ctx, debrisArc, clock)

  const particleEffects: (() => void)[] = []
  let selectionEffect: (() => void) | undefined
  function queueSelection(x: number, y: number, radius: number, reticle: number, color: string, compact = false, offline = false) {
    const effectClock = offline ? 0 : clock
    const lock = offline ? 1 : selectionAnim
    const intensity = offline ? OFFLINE_ALPHA : 1
    selectionEffect = () => {
      // Keep the aura outside the body when compositing the selection above the other layers.
      ctx.save()
      ctx.beginPath()
      ctx.arc(x, y, radius * 4, 0, Math.PI * 2)
      ctx.arc(x, y, radius, 0, Math.PI * 2)
      ctx.clip('evenodd')
      drawSelectionAura(ctx, x, y, radius, color, effectClock, lock, intensity)
      ctx.restore()
      drawSelectionReticle(ctx, x, y, reticle, color, effectClock, lock, cam.zoom, compact, intensity)
    }
  }

  const selectedPlanet = selection.type === 'planet'
    ? planets.find(p => p.id === selection.id)
    : selection.type === 'moon'
      ? planets.find(p => p.moons.some(m => m.id === selection.id))
      : undefined
  const hoveredPlanet = hovered?.type === 'planet'
    ? planets.find(p => p.id === hovered.id)
    : hovered?.type === 'moon'
      ? planets.find(p => p.moons.some(m => m.id === hovered.id))
      : undefined
  const selectedStarId = selection.id
    ? (selection.type === 'star' ? selection.id : selectedPlanet?.starId ?? null)
    : null
  const focusStarId = hovered?.type === 'star'
    ? hovered.id
    : hoveredPlanet?.starId ?? selectedStarId

  // 1.5 交互态星型拓扑导引丝：仅在悬停或选中 Core / Client 时轻柔显影，平时保持画布极净
  const showTopology =
    hovered?.type === 'core'
    || hovered?.type === 'client'
    || (selection.id !== '' && (selection.type === 'core' || selection.type === 'client'))

  if (showTopology) {
    const zoomNorm = Math.max(0.8, cam.zoom)
    ctx.save()
    ctx.lineCap = 'round'
    ctx.setLineDash([3.5 / zoomNorm, 4.5 / zoomNorm])
    ctx.lineDashOffset = -clock * 14

    // Client <-> Core
    ctx.beginPath()
    ctx.moveTo(client.x, client.y)
    ctx.lineTo(core.x, core.y)
    ctx.strokeStyle = palette.accent
    ctx.globalAlpha = 0.28
    ctx.lineWidth = 1.15 / zoomNorm
    ctx.stroke()

    // Core <-> 各宿主机恒星
    for (const star of stars) {
      ctx.beginPath()
      ctx.moveTo(core.x, core.y)
      const mx = (core.x + star.x) / 2
      const my = (core.y + star.y) / 2
      const bend = star.y < core.y ? -0.1 : 0.1
      ctx.quadraticCurveTo(mx - (star.y - core.y) * bend, my + (star.x - core.x) * bend, star.x, star.y)
      ctx.lineDashOffset = star.online ? -clock * 14 : 0
      ctx.strokeStyle = star.online ? palette.textMuted : grayscaleColor(palette.textMuted)
      ctx.globalAlpha = 0.24 * (star.online ? 1 : OFFLINE_ALPHA)
      ctx.lineWidth = 1.05 / zoomNorm
      ctx.stroke()
    }
    ctx.setLineDash([])
    ctx.restore()
  }

  const dark = isDarkMode(palette)
  const statusTheme = dark ? STATUS_THEME.dark : STATUS_THEME.light

  // 2. 宿主机恒星与 Agent 专属轨道（带换轨光扫与上线冷启动波）
  const occupiedOrbits = new Set<string>()
  for (const planet of planets) {
    if (planet.kind !== 'run') occupiedOrbits.add(`${planet.starId}::${planet.provider}`)
  }

  for (const star of stars) {
    const isSelStar = selection.type === 'star' && selection.id === star.id
    const dimFactor = focusStarId && focusStarId !== star.id ? 0.8 : 1
    ctx.save()

    // 上线冷启动由内向外点亮波
    if (star.online && star.bootWave > 0 && star.bootWave < 1) {
      const bwR = star.coreR + star.bootWave * 145
      ctx.beginPath()
      ctx.arc(star.x, star.y, bwR, 0, Math.PI * 2)
      ctx.strokeStyle = palette.ok
      ctx.globalAlpha = (1 - star.bootWave) * 0.55
      ctx.lineWidth = 1.6
      ctx.stroke()
    }

    const zoomNorm = Math.max(0.8, cam.zoom)
    const onlineOrbitBaseColor = strengthenLineStrong(palette.lineStrong, dark)
    const offlineOrbitBaseColor = grayscaleColor(softenOfflineLineStrong(palette.lineStrong, dark))

    for (const orb of star.agentOrbits) {
      if (!occupiedOrbits.has(`${star.id}::${orb.provider}`)) continue
      const isSelOrbit = selectedPlanet?.kind !== 'run' && selectedPlanet?.starId === star.id && selectedPlanet?.provider === orb.provider
      const isHovOrbit = hoveredPlanet?.kind !== 'run' && hoveredPlanet?.starId === star.id && hoveredPlanet?.provider === orb.provider
      const isFocusedOrbit = isSelOrbit || isHovOrbit
      const highlight = isFocusedOrbit || isSelStar
      const providerColor = getProviderColor(orb.provider, dark)

      if (star.online) {
        const orbitLineWidth = (isFocusedOrbit ? 1.6 : 1.05) / zoomNorm
        ctx.beginPath()
        ctx.arc(star.x, star.y, orb.r, 0, Math.PI * 2)
        ctx.strokeStyle = isFocusedOrbit ? providerColor : onlineOrbitBaseColor
        ctx.globalAlpha = (highlight ? 0.92 : 0.78) * dimFactor
        ctx.lineWidth = orbitLineWidth
        ctx.stroke()

        // 极淡 provider 色叠层：一眼区分四条轨道归属，同时远弱于行星本体
        if (!isFocusedOrbit) {
          ctx.beginPath()
          ctx.arc(star.x, star.y, orb.r, 0, Math.PI * 2)
          ctx.strokeStyle = providerColor
          ctx.globalAlpha = (isSelStar ? ORBIT_PROVIDER_TINT_HIGHLIGHT_ALPHA : ORBIT_PROVIDER_TINT_ALPHA) * dimFactor
          ctx.lineWidth = orbitLineWidth
          ctx.stroke()
        }
      } else {
        // 离线节点保持灰度与原有低亮度细线，避免因在线轨道提亮而发亮
        ctx.beginPath()
        ctx.arc(star.x, star.y, orb.r, 0, Math.PI * 2)
        ctx.strokeStyle = isFocusedOrbit ? grayscaleColor(providerColor) : offlineOrbitBaseColor
        ctx.globalAlpha = (highlight ? 0.68 : 0.56) * dimFactor * OFFLINE_ALPHA
        ctx.lineWidth = (isFocusedOrbit ? 1.35 : 0.82) / zoomNorm
        ctx.stroke()
      }

      // 换轨晋升扫描高亮光弧
      if (star.online && orb.sweep > 0 && orb.sweep < 1) {
        const startA = orb.phase + orb.sweep * Math.PI * 2
        const arcLen = Math.PI * 0.65 * (1 - orb.sweep * 0.4)
        ctx.beginPath()
        ctx.arc(star.x, star.y, orb.r, startA - arcLen, startA)
        ctx.strokeStyle = providerColor
        ctx.globalAlpha = Math.sin(orb.sweep * Math.PI) * 0.85
        ctx.lineWidth = 2.0 / zoomNorm
        ctx.lineCap = 'round'
        ctx.stroke()
      }
    }

    if (planets.some(planet => planet.kind === 'run' && planet.starId === star.id)) {
      const highlighted = (selectedPlanet?.kind === 'run' && selectedPlanet.starId === star.id)
        || (hoveredPlanet?.kind === 'run' && hoveredPlanet.starId === star.id)
      ctx.beginPath()
      ctx.arc(star.x, star.y, getRunOrbitRadius(star), 0, Math.PI * 2)
      ctx.strokeStyle = statusTheme.runRingColor
      ctx.globalAlpha = (highlighted ? 0.42 : 0.23) * dimFactor
      ctx.lineWidth = 0.9 / Math.max(0.8, cam.zoom)
      ctx.stroke()
    }

    // 恒星圆球主体（悬停磁性微放大 + 选中精密光学准星）
    const sRad = star.coreR * star.hoverScale
    if (isSelStar) {
      const selCol = star.online ? palette.text : grayscaleColor(palette.text)
      queueSelection(star.x, star.y, sRad, sRad + 5.4, selCol, false, !star.online)
    }
    ctx.globalAlpha = (star.online ? 1 : OFFLINE_ALPHA) * dimFactor
    ctx.beginPath()
    ctx.arc(star.x, star.y, sRad, 0, Math.PI * 2)
    ctx.fillStyle = star.online ? palette.text : grayscaleColor(palette.text)
    ctx.fill()
    ctx.lineWidth = 1.4
    ctx.strokeStyle = star.online ? palette.lineStrong : offlineOrbitBaseColor
    ctx.stroke()
    ctx.setLineDash([])

    drawPlatformVectorIcon(ctx, star.icon, star.x, star.y, sRad * 0.92, star.online ? palette.bg : grayscaleColor(palette.bg))

    ctx.restore()
  }

  // 2.5 Studiolo Core 中枢网关节点（位于 Client 与各星系之间，采用官方 Studiolo S 徽标 + 双环枢纽）
  {
    const kx = core.x + core.recoilX
    const ky = core.y + core.recoilY
    const kRad = core.r * core.hoverScale
    const isSelCore = selection.type === 'core' && selection.id === core.id
    const isHovCore = hovered?.type === 'core'
    const coreAccent = core.online ? palette.text : palette.danger

    ctx.save()
    if (isSelCore) {
      queueSelection(kx, ky, kRad, kRad + 6.4, coreAccent)
    }

    // Core 转发脉冲波
    if (core.pulse > 0) {
      ctx.beginPath()
      ctx.arc(kx, ky, kRad + 3.5 + (1 - core.pulse) * 14, 0, Math.PI * 2)
      ctx.strokeStyle = palette.ok
      ctx.globalAlpha = core.pulse * 0.52
      ctx.lineWidth = 1.25
      ctx.stroke()
      ctx.globalAlpha = 1
    }

    if (core.muzzleFlash > 0) {
      const fR = kRad + 4.5 + (1 - core.muzzleFlash) * 5.5
      ctx.beginPath()
      ctx.arc(kx, ky, fR, 0, Math.PI * 2)
      ctx.fillStyle = coreAccent
      ctx.globalAlpha = core.muzzleFlash * 0.2
      ctx.fill()
      ctx.globalAlpha = 1
    }

    // 外层精密双环枢纽圈（区别于单环 Client 与实心宿主机恒星）
    ctx.beginPath()
    ctx.arc(kx, ky, kRad + 3.4, 0, Math.PI * 2)
    ctx.strokeStyle = isSelCore || isHovCore ? coreAccent : palette.lineStrong
    ctx.globalAlpha = isSelCore || isHovCore ? 0.55 : 0.72
    ctx.lineWidth = 0.9 / Math.max(0.8, cam.zoom)
    ctx.setLineDash([3, 3])
    ctx.stroke()
    ctx.setLineDash([])
    ctx.globalAlpha = 1

    // Core 实体内核圆盘
    ctx.beginPath()
    ctx.arc(kx, ky, kRad, 0, Math.PI * 2)
    ctx.fillStyle = palette.surface
    ctx.fill()
    ctx.lineWidth = 1.75
    ctx.strokeStyle = coreAccent
    ctx.stroke()

    // 官方 Studiolo 几何 S 徽标
    drawCoreEmblemIcon(ctx, kx, ky, kRad * 1.1, coreAccent)

    // 右上角在线呼吸心跳绿灯
    const kDotX = kx + kRad * 0.72
    const kDotY = ky - kRad * 0.72
    ctx.beginPath()
    ctx.arc(kDotX, kDotY, 3.1, 0, Math.PI * 2)
    ctx.fillStyle = palette.bg
    ctx.fill()
    ctx.beginPath()
    ctx.arc(kDotX, kDotY, 2.05, 0, Math.PI * 2)
    ctx.fillStyle = core.online ? palette.ok : palette.danger
    ctx.fill()

    ctx.restore()
  }

  // 3. 星系外客户端圆球（带出膛微后坐力 + 发射闪芒 + 悬停微放大 + 选中精密准星）
  {
    const cx = client.x + client.recoilX
    const cy = client.y + client.recoilY
    const cRad = client.r * client.hoverScale
    const isSelClient = selection.type === 'client' && selection.id === client.id
    ctx.save()
    if (isSelClient) {
      queueSelection(cx, cy, cRad, cRad + 5.2, palette.accent)
    }
    if (client.pulse > 0) {
      ctx.beginPath()
      ctx.arc(cx, cy, cRad + 3 + (1 - client.pulse) * 12, 0, Math.PI * 2)
      ctx.strokeStyle = palette.accent
      ctx.globalAlpha = client.pulse * 0.48
      ctx.lineWidth = 1.2
      ctx.stroke()
      ctx.globalAlpha = 1
    }
    if (client.muzzleFlash > 0) {
      // 短暂锐利发射星芒
      const fR = cRad + 4 + (1 - client.muzzleFlash) * 5
      ctx.beginPath()
      ctx.arc(cx, cy, fR, 0, Math.PI * 2)
      ctx.fillStyle = palette.accent
      ctx.globalAlpha = client.muzzleFlash * 0.24
      ctx.fill()
      ctx.globalAlpha = 1
    }
    ctx.beginPath()
    ctx.arc(cx, cy, cRad, 0, Math.PI * 2)
    ctx.fillStyle = palette.surface
    ctx.fill()
    ctx.lineWidth = 1.6
    ctx.strokeStyle = isSelClient ? palette.text : palette.accent
    ctx.stroke()
    drawPlatformVectorIcon(ctx, 'client', cx, cy, cRad * 0.95, palette.accent)
    ctx.restore()
  }

  // 4. 行星三态底层场（待审批单次粗声呐大波 / 运行中高频细密波场）+ 行星本体 + 前景锁定框（待审批）
  const fontScaleId = document.documentElement.dataset.fontSize
  const fontScale = FONT_SCALE_OPTIONS.find(option => option.id === fontScaleId)?.factor ?? 1
  const sessionFont = `500 ${0.6875 * fontScale / cam.zoom}rem system-ui, sans-serif`

  interface ResolvedPlanetRender {
    planet: UniversePlanet
    star: UniverseStar
    orb: UniverseStar['agentOrbits'][number] | undefined
    pp: { x: number; y: number }
    isRun: boolean
    isAnchor: boolean
    isSel: boolean
    dimFactor: number
    offlineSession: boolean
    isActiveGate: boolean
    isRunning: boolean
    isIdle: boolean
    rad: number
    drawRad: number
    bodyEdge: number
    seed: number
    signalColor: string
    iconColor: string
  }

  const resolvedPlanets: ResolvedPlanetRender[] = []
  for (const planet of planets) {
    const star = stars.find(s => s.id === planet.starId)
    if (!star) continue
    const pp = getPlanetPosition(stars, planet)
    const orb = star.agentOrbits.find(o => o.provider === planet.provider)
    const isRun = planet.kind === 'run'
    const isAnchor = planet.sessionTier === 'anchor'
    const isSel = selection.type === 'planet' && selection.id === planet.id
    const dimFactor = focusStarId && focusStarId !== star.id ? 0.84 : 1
    const offlineSession = !star.online && !isRun

    const birthScale = planet.birth < 1
      ? (Math.sin(planet.birth * Math.PI * 0.72) / Math.sin(Math.PI * 0.72)) * 1.1
      : 1
    // 命中弹性鼓胀（1 -> 1.22 -> 1）
    const hitScale = planet.hitPop > 0 ? 1 + Math.sin(planet.hitPop * Math.PI) * 0.22 : 1
    const rad = planet.radius * birthScale * hitScale * planet.hoverScale

    const isActiveGate = !offlineSession && planet.status === 'gate' && (!planet.gate || planet.gate.state === 'open')
    const isRunning = star.online && planet.status === 'running' && !isActiveGate
    const isIdle = !isRunning && !isActiveGate

    // 闲置行星收敛至 0.88x，与活跃/待审批行星拉开静默与主角层级
    const drawRad = isIdle ? rad * 0.88 : rad
    const bodyEdge = isRun ? drawRad + 3.4 : drawRad + 0.55
    const signalColor = isRun ? statusTheme.runRingColor : getProviderColor(planet.provider, dark)
    const onlineIconColor = isActiveGate
      ? statusTheme.gateHot
      : signalColor
    const iconColor = offlineSession ? grayscaleColor(onlineIconColor) : onlineIconColor

    resolvedPlanets.push({
      planet,
      star,
      orb,
      pp,
      isRun,
      isAnchor,
      isSel,
      dimFactor,
      offlineSession,
      isActiveGate,
      isRunning,
      isIdle,
      rad,
      drawRad,
      bodyEdge,
      seed: hashPlanetSeed(planet.id),
      signalColor,
      iconColor,
    })
  }

  // 4.0 底层状态光场预渲染：保证待审批广域声呐波与运行中高频细密波场始终位于所有行星与标签之下
  for (const item of resolvedPlanets) {
    if (item.isActiveGate) {
      drawGateUnderlay(ctx, item.pp.x, item.pp.y, item.bodyEdge, clock, item.seed, cam.zoom, item.dimFactor, statusTheme)
    } else if (item.isRunning) {
      const pulse = 0.5 + 0.5 * Math.sin(clock * 5.8 + item.seed * Math.PI * 2)
      drawRunningGlow(
        ctx,
        item.pp.x,
        item.pp.y,
        item.isRun ? item.bodyEdge * 0.68 : item.rad * 0.88,
        item.signalColor,
        pulse,
        item.dimFactor,
        statusTheme.runGlowAlpha,
        statusTheme.runAdditive,
      )
      drawRunningWaveField(
        ctx,
        item.pp.x,
        item.pp.y,
        item.drawRad,
        item.bodyEdge,
        item.isRun,
        item.signalColor,
        clock,
        item.seed,
        cam.zoom,
        item.dimFactor,
        statusTheme,
      )
    }
  }

  // 4.1 行星本体（运行中带微幅高频内震）+ 前景状态层（待审批菱形锁定框与角灯）
  for (const item of resolvedPlanets) {
    const {
      planet, star, orb, pp, isRun, isAnchor, isSel, dimFactor, offlineSession,
      isActiveGate, isRunning, isIdle, rad, drawRad, bodyEdge, seed, signalColor, iconColor,
    } = item

    // 4a. 运行中行星：恒星径向供能脉冲微光粒
    if (isRunning && orb && planet.birth >= 0.95) {
      const zoomNorm = Math.max(0.8, cam.zoom)
      const feedCycle = ((clock * 0.48) + ((planet.angle % (Math.PI * 2)) + Math.PI * 2) * 0.159) % 1
      if (feedCycle < 0.48) {
        const k = feedCycle / 0.48
        const rStart = star.coreR + 2.5
        const orbitR = isRun ? getRunOrbitRadius(star) : orb.r
        const rEnd = Math.max(rStart + 6, orbitR - bodyEdge - 2.5)
        const rHead = rStart + (rEnd - rStart) * k
        const rTail = Math.max(rStart, rHead - 8.5)
        const cosA = Math.cos(planet.angle)
        const sinA = Math.sin(planet.angle)
        const pulseAlpha = Math.sin(k * Math.PI) * 0.62 * dimFactor

        particleEffects.push(() => {
          ctx.save()
          ctx.lineCap = 'round'
          ctx.beginPath()
          ctx.moveTo(star.x + cosA * rTail, star.y + sinA * rTail)
          ctx.lineTo(star.x + cosA * rHead, star.y + sinA * rHead)
          ctx.strokeStyle = signalColor
          ctx.globalAlpha = pulseAlpha * 0.72
          ctx.lineWidth = 1.25 / zoomNorm
          ctx.stroke()

          ctx.beginPath()
          ctx.arc(star.x + cosA * rHead, star.y + sinA * rHead, 1.35 / zoomNorm, 0, Math.PI * 2)
          ctx.fillStyle = signalColor
          ctx.globalAlpha = pulseAlpha
          ctx.fill()
          ctx.restore()
        })
      }
    }

    ctx.save()
    const planetBaseAlpha = (offlineSession
      ? OFFLINE_ALPHA * (planet.status === 'idle' ? 0.56 : 1)
      : !star.online && isRun && !isActiveGate
        ? 0.38
        : isIdle
          ? (isAnchor ? statusTheme.anchorIdleBodyAlpha : statusTheme.idleBodyAlpha)
          : 1) * dimFactor
    ctx.globalAlpha = planetBaseAlpha

    if (isSel) {
      const selReticleR = isRun ? Math.max(rad + 4.8, drawRad + 5.6) : rad + 4.8
      queueSelection(pp.x, pp.y, rad, selReticleR, isActiveGate ? statusTheme.gateHot : iconColor, false, offlineSession)
    }

    const bodyHumScale = isRunning ? 1 + Math.sin(clock * 12.0 + seed * Math.PI * 2) * 0.026 : 1
    const bodyDrawRad = drawRad * bodyHumScale

    // 底层背景遮罩，防止轨道线穿透行星图标
    ctx.save()
    ctx.globalAlpha = 1
    ctx.beginPath()
    ctx.arc(pp.x, pp.y, drawRad + 0.8, 0, Math.PI * 2)
    ctx.fillStyle = palette.bg
    ctx.fill()
    ctx.restore()

    if (isRun) {
      const runRingAlpha = isActiveGate
        ? 0.88
        : isRunning
          ? statusTheme.runRingActiveAlpha
          : statusTheme.runRingIdleAlpha
      ctx.globalAlpha = runRingAlpha * dimFactor * (star.online || isActiveGate ? 1 : OFFLINE_ALPHA)
      ctx.strokeStyle = statusTheme.runRingColor
      ctx.lineWidth = isRunning ? 2.15 : isActiveGate ? 2.0 : 1.45
      ctx.beginPath()
      ctx.arc(pp.x, pp.y, drawRad + 2.4 + (bodyDrawRad - drawRad), 0, Math.PI * 2)
      ctx.stroke()
      drawRunGlyph(ctx, pp.x, pp.y, bodyDrawRad, isActiveGate ? statusTheme.gateHot : statusTheme.runRingColor, planetBaseAlpha)
    } else {
      drawAgentPlanetIcon(
        ctx,
        planet.provider,
        pp.x,
        pp.y,
        bodyDrawRad * 2.15,
        iconColor,
        false,
        offlineSession,
        statusTheme.hermesIdleFilter,
      )
    }

    // 前景贴体状态表达：待审批静止菱形锁定框 + 警示灯（运行中波场已在 4.0 底层绘制，不遮挡本体与标签）
    if (isActiveGate) {
      drawGateOverlay(
        ctx,
        pp.x,
        pp.y,
        bodyEdge,
        isRun,
        clock,
        seed,
        cam.zoom,
        dimFactor,
        palette.bg,
        statusTheme,
      )
    }

    const sendIndicator = !isRun && planet.realSessionKey
      ? planetSendStates?.get(planet.realSessionKey)
      : undefined
    if (sendIndicator) {
      const isHovPlanet = hovered?.type === 'planet' && hovered.id === planet.id
      drawPlanetSendIndicator(
        ctx,
        pp.x,
        pp.y,
        bodyEdge + 2.2,
        sendIndicator.status,
        offlineSession ? palette.warn : signalColor,
        palette.danger,
        clock,
        cam.zoom,
        dimFactor,
        isHovPlanet,
      )
    }

    if (!isRun && planet.title) {
      const isHovPlanet = hovered?.type === 'planet' && hovered.id === planet.id
      const targetVisible = shouldShowPlanetTitle(cam.zoom, {
        selected: isSel,
        hovered: isHovPlanet,
        running: isRunning,
        gate: isActiveGate,
      })
      const rawFade = planetTitleVisibility?.get(planet.id) ?? (targetVisible ? 1 : 0)
      const clampedFade = Math.max(0, Math.min(1, rawFade))
      const titleFade = clampedFade * clampedFade * (3 - 2 * clampedFade)
      if (titleFade > 0.005) {
        // 使用最大峰值静态偏移，确保标题在待审批脉动时纹丝不动且不与菱形下顶点重叠
        const maxGateTip = bodyEdge + 5.15
        const sendRingBottom = sendIndicator ? bodyEdge + 2.2 + 2.2 / cam.zoom : 0
        const baseLabelOffset = isActiveGate
          ? Math.max(drawRad + 4 / cam.zoom, maxGateTip + 2.2 / cam.zoom)
          : isRunning
            ? Math.max(drawRad + 4 / cam.zoom, bodyEdge + 3.4 + 2.0 / cam.zoom)
            : drawRad + 4 / cam.zoom
        const labelY = pp.y + Math.max(baseLabelOffset, sendRingBottom)
        ctx.font = sessionFont
        ctx.textAlign = 'center'
        ctx.textBaseline = 'top'
        ctx.fillStyle = offlineSession ? grayscaleColor(palette.text) : palette.text
        ctx.globalAlpha = (offlineSession
          ? 0.85 * OFFLINE_ALPHA
          : isIdle
            ? (isAnchor ? statusTheme.anchorIdleLabelAlpha : statusTheme.idleLabelAlpha)
            : statusTheme.activeLabelAlpha) * dimFactor * titleFade
        ctx.fillText(formatPlanetTitle(planet.title, PLANET_TITLE_MAX_WIDTH), pp.x, labelY)
      }
    }

    ctx.restore()
  }

  // Task moons draw over both sets of planet bodies.
  for (const planet of planets) {
    if (planet.kind !== 'run' || planet.moons.length === 0) continue
    const star = stars.find(s => s.id === planet.starId)
    if (!star) continue
    const pp = getPlanetPosition(stars, planet)
    const dimFactor = focusStarId && focusStarId !== star.id ? 0.84 : 1

    const selMoonOnPlanet = selection.type === 'moon'
      ? planet.moons.find(m => m.id === selection.id)
      : undefined
    ctx.save()
    const maxDrawRun = Math.max(0, ...planet.moons.filter(m => !m.returning && m.status === 'running').map(m => m.orbitDraw))
    const maxDrawIdle = Math.max(0, ...planet.moons.filter(m => !m.returning && m.status === 'idle').map(m => m.orbitDraw))
    if (maxDrawRun > 0.01) {
      const runHi = selMoonOnPlanet?.status === 'running'
      ctx.beginPath()
      ctx.arc(pp.x, pp.y, MOON_RADIUS.running, -Math.PI / 2, -Math.PI / 2 + Math.PI * 2 * maxDrawRun)
      ctx.strokeStyle = palette.moonBlue
      ctx.globalAlpha = (runHi ? 0.74 : 0.44) * dimFactor
      ctx.lineWidth = (runHi ? 1.1 : 0.75) / Math.max(0.8, cam.zoom)
      ctx.stroke()
    }
    if (maxDrawIdle > 0.01) {
      const idleHi = selMoonOnPlanet?.status === 'idle'
      ctx.beginPath()
      ctx.arc(pp.x, pp.y, MOON_RADIUS.idle, -Math.PI / 2, -Math.PI / 2 + Math.PI * 2 * maxDrawIdle)
      ctx.strokeStyle = palette.moonBlue
      ctx.globalAlpha = (idleHi ? 0.62 : 0.24) * dimFactor
      ctx.lineWidth = (idleHi ? 1.0 : 0.65) / Math.max(0.8, cam.zoom)
      ctx.setLineDash([1.8, 2.6])
      ctx.stroke()
      ctx.setLineDash([])
    }
    ctx.restore()

    for (const moon of planet.moons) {
      const mp = getMoonPosition(stars, planet, moon)
      const mSel = selection.type === 'moon' && selection.id === moon.id
      const mWork = moon.status === 'running'
      const mActive = star.online && mWork && !moon.returning
      const mProvider = moon.provider || planet.provider
      const mAccent = getProviderColor(mProvider, dark) || palette.moonBlue
      const mIconColor = {
        running: mAccent,
        idle: palette.textMuted,
        done: palette.ok,
        failed: palette.danger,
      }[moon.status]
      const mRad = (mWork ? 3.55 : 3.05) * (mSel ? 1.12 : 1) * moon.hoverScale
      const retAlpha = moon.returning ? 1 - moon.retT * 0.45 : 1

      // 工作中卫星：清晰带尾迹的回传光点
      if (mActive && moon.birth >= 0.95) {
        const zoomNorm = Math.max(0.8, cam.zoom)
        const ptT = moon.pingPhase % 1
        if (ptT < 0.65) {
          const k = ptT / 0.65
          const kTail = Math.max(0, k - 0.22)
          const hx = mp.x + (pp.x - mp.x) * k
          const hy = mp.y + (pp.y - mp.y) * k
          const tx = mp.x + (pp.x - mp.x) * kTail
          const ty = mp.y + (pp.y - mp.y) * kTail
          const pAlpha = Math.sin(k * Math.PI) * 0.88 * dimFactor
          particleEffects.push(() => {
            ctx.save()
            ctx.lineCap = 'round'
            ctx.strokeStyle = palette.moonBlue
            ctx.globalAlpha = pAlpha * 0.72
            ctx.lineWidth = 1.05 / zoomNorm
            ctx.beginPath()
            ctx.moveTo(tx, ty)
            ctx.lineTo(hx, hy)
            ctx.stroke()

            ctx.fillStyle = palette.moonBlue
            ctx.globalAlpha = pAlpha
            ctx.beginPath()
            ctx.arc(hx, hy, 1.3 / zoomNorm, 0, Math.PI * 2)
            ctx.fill()
            ctx.restore()
          })
        }
      }

      ctx.save()
      ctx.globalAlpha = retAlpha * dimFactor

      if (mSel) {
        queueSelection(mp.x, mp.y, mRad, mRad + 3.1, mAccent, true)
      } else if (mActive) {
        const mPulse = 0.5 + 0.5 * Math.sin(clock * 3.5 + moon.angle)
        drawRunningGlow(ctx, mp.x, mp.y, mRad, mAccent, mPulse, retAlpha * dimFactor)
      }

      // 纯净背景遮罩圆，避免蓝色子轨道线穿过 Agent 头像（无外描边）
      ctx.beginPath()
      ctx.arc(mp.x, mp.y, mRad + 0.55, 0, Math.PI * 2)
      ctx.fillStyle = palette.bg
      ctx.fill()

      // 闲置卫星靠半透明拉开与运行态差距，仅节点离线时灰度
      ctx.globalAlpha = (mWork && star.online ? 1 : 0.52) * retAlpha * dimFactor
      drawAgentPlanetIcon(ctx, mProvider, mp.x, mp.y, mRad * 2.1, star.online ? mIconColor : grayscaleColor(mIconColor), false, !star.online)

      ctx.restore()
    }
  }

  for (const drawParticles of particleEffects) drawParticles()

  // 5. 抛物线变速拖尾子弹（含离线呼吸悬停与二次点火蓄力）
  for (const b of bullets) {
    if (b.trail.length < 1) continue
    ctx.save()
    ctx.lineCap = 'round'
    for (let j = 1; j < b.trail.length; j++) {
      const frac = j / b.trail.length
      ctx.beginPath()
      ctx.moveTo(b.trail[j - 1].x, b.trail[j - 1].y)
      ctx.lineTo(b.trail[j].x, b.trail[j].y)
      ctx.strokeStyle = b.color
      ctx.globalAlpha = frac * frac * (b.kind === 'reply' ? 0.65 : 0.9)
      ctx.lineWidth = (b.kind === 'reply' ? 1.8 : 2.7) * frac
      ctx.stroke()
    }
    const head = b.trail[b.trail.length - 1]
    const headScale = b.reigniteT > 0 ? 1 + (1 - b.reigniteT / 0.12) * 0.55 : 1
    ctx.globalAlpha = 1
    ctx.beginPath()
    ctx.arc(head.x, head.y, (b.kind === 'reply' ? 1.8 : 2.5) * headScale, 0, Math.PI * 2)
    ctx.fillStyle = b.color
    ctx.fill()
    ctx.beginPath()
    ctx.arc(head.x, head.y, 0.95 * headScale, 0, Math.PI * 2)
    ctx.fillStyle = palette.bg
    ctx.fill()

    if (b.stalled) {
      const pw = (clock * 1.15) % 1
      ctx.beginPath()
      ctx.arc(head.x, head.y, 3 + pw * 7.5, 0, Math.PI * 2)
      ctx.strokeStyle = palette.warn
      ctx.globalAlpha = (1 - pw) * 0.65
      ctx.lineWidth = 1
      ctx.stroke()
    }
    ctx.restore()
  }

  // 6. 微粒特效层（命中散射光尘 / 新行星向心吸积光点 / 出膛星芒）
  for (const sp of sparks) {
    const ratio = Math.max(0, sp.life / sp.maxLife)
    ctx.save()
    ctx.fillStyle = sp.color
    ctx.globalAlpha = sp.kind === 'accrete' ? Math.sin(ratio * Math.PI) * 0.85 : ratio * 0.85
    ctx.beginPath()
    ctx.arc(sp.x, sp.y, sp.size * (0.4 + 0.6 * ratio), 0, Math.PI * 2)
    ctx.fill()
    ctx.restore()
  }

  // 7. 微型冲击环
  for (const rp of ripples) {
    ctx.save()
    ctx.beginPath()
    ctx.arc(rp.x, rp.y, rp.r, 0, Math.PI * 2)
    ctx.strokeStyle = rp.color
    ctx.globalAlpha = Math.max(0, rp.alpha)
    ctx.lineWidth = 1.2
    ctx.stroke()
    ctx.restore()
  }

  selectionEffect?.()
  ctx.restore()
}
