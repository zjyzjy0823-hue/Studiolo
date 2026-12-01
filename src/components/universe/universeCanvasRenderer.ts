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
  PROVIDER_COLORS,
  getMoonPosition,
  getPlanetPosition,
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

export function readStudioloPalette(): UniversePalette {
  const cs = getComputedStyle(document.documentElement)
  const get = (name: string, fallback: string) => cs.getPropertyValue(name).trim() || fallback
  return {
    bg: get('--bg', '#fdfdfe'),
    surface: get('--surface', '#ffffff'),
    line: get('--line', 'rgba(15, 23, 42, 0.09)'),
    lineStrong: get('--line-strong', 'rgba(15, 23, 42, 0.16)'),
    text: get('--text', '#121317'),
    textMuted: get('--text-3', '#7c8490'),
    accent: get('--accent', '#121317'),
    ok: get('--ok', '#16803c'),
    warn: get('--warn', '#d97706'),
    danger: get('--danger', '#dc2626'),
    moonBlue: '#3b82f6',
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
): void {
  // Hermes 使用线上圆形微头像，不加外描边；闲置时轻度降饱和拉开与运行态反差
  if (provider === 'hermes' && hermesAvatar.complete && hermesAvatar.naturalWidth > 0) {
    const r = size * 0.5
    ctx.save()
    if (muted) {
      ctx.filter = 'grayscale(0.82) brightness(1.06)'
    }
    ctx.beginPath()
    ctx.arc(x, y, r, 0, Math.PI * 2)
    ctx.clip()
    ctx.drawImage(hermesAvatar, x - r, y - r, size, size)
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

/** 绘制运行态底层渐变呼吸柔光晕 */
function drawRunningGlow(
  ctx: CanvasRenderingContext2D,
  x: number,
  y: number,
  baseR: number,
  color: string,
  pulse: number,
  alphaScale = 1,
): void {
  const outerR = baseR * (2.0 + pulse * 0.32)
  ctx.save()
  const grad = ctx.createRadialGradient(x, y, baseR * 0.25, x, y, outerR)
  grad.addColorStop(0, color)
  grad.addColorStop(0.5, color)
  grad.addColorStop(1, 'rgba(0,0,0,0)')
  ctx.globalAlpha = (0.19 + pulse * 0.14) * alphaScale
  ctx.fillStyle = grad
  ctx.beginPath()
  ctx.arc(x, y, outerR, 0, Math.PI * 2)
  ctx.fill()
  ctx.restore()
}

/** 绘制选中体底层的柔光晕（无硬边，衬托头像与星体立体悬浮感） */
function drawSelectionAura(
  ctx: CanvasRenderingContext2D,
  x: number,
  y: number,
  innerR: number,
  color: string,
  clock: number,
  lockT: number,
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
  ctx.globalAlpha = 0.16 * eased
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
  ctx.globalAlpha = 0.16 * eased
  ctx.lineWidth = 0.7 / zoomNorm
  ctx.stroke()

  // 2. 四段式圆角弧形取景卡口
  const arcSpan = compact ? 0.58 : 0.52
  ctx.globalAlpha = 0.88 * eased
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
    ctx.globalAlpha = 0.72 * eased
    for (let i = 0; i < 2; i++) {
      const a = rot + Math.PI / 4 + i * Math.PI
      ctx.beginPath()
      ctx.arc(x + Math.cos(a) * tickDist, y + Math.sin(a) * tickDist, dotR, 0, Math.PI * 2)
      ctx.fill()
    }
  }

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

  const lodFar = cam.zoom < 0.72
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
      ctx.strokeStyle = star.online ? palette.textMuted : palette.danger
      ctx.globalAlpha = star.online ? 0.24 : 0.28
      ctx.lineWidth = 1.05 / zoomNorm
      ctx.stroke()
    }
    ctx.setLineDash([])
    ctx.restore()
  }

  // 2. 宿主机恒星与 Agent 专属轨道（带换轨光扫与上线冷启动波）
  for (const star of stars) {
    const isSelStar = selection.type === 'star' && selection.id === star.id
    const dimFactor = focusStarId && focusStarId !== star.id ? 0.8 : 1
    ctx.save()
    ctx.globalAlpha = (star.online ? 1 : 0.42) * dimFactor

    // 上线冷启动由内向外点亮波
    if (star.bootWave > 0 && star.bootWave < 1) {
      const bwR = star.coreR + star.bootWave * 145
      ctx.beginPath()
      ctx.arc(star.x, star.y, bwR, 0, Math.PI * 2)
      ctx.strokeStyle = palette.ok
      ctx.globalAlpha = (1 - star.bootWave) * 0.55
      ctx.lineWidth = 1.6
      ctx.stroke()
      ctx.globalAlpha = (star.online ? 1 : 0.42) * dimFactor
    }

    for (const orb of star.agentOrbits) {
      const isSelOrbit = selectedPlanet?.starId === star.id && selectedPlanet?.provider === orb.provider
      const isHovOrbit = hoveredPlanet?.starId === star.id && hoveredPlanet?.provider === orb.provider
      const highlight = isSelOrbit || isHovOrbit || isSelStar

      ctx.beginPath()
      ctx.arc(star.x, star.y, orb.r, 0, Math.PI * 2)
      ctx.strokeStyle = (isSelOrbit || isHovOrbit) ? orb.colorHex : palette.lineStrong
      ctx.globalAlpha = star.online ? (highlight ? 0.68 : 0.56) * dimFactor : 0.3
      ctx.lineWidth = ((isSelOrbit || isHovOrbit) ? 1.35 : 0.82) / Math.max(0.8, cam.zoom)
      ctx.stroke()

      // 换轨晋升扫描高亮光弧
      if (orb.sweep > 0 && orb.sweep < 1) {
        const startA = orb.phase + orb.sweep * Math.PI * 2
        const arcLen = Math.PI * 0.65 * (1 - orb.sweep * 0.4)
        ctx.beginPath()
        ctx.arc(star.x, star.y, orb.r, startA - arcLen, startA)
        ctx.strokeStyle = orb.colorHex
        ctx.globalAlpha = Math.sin(orb.sweep * Math.PI) * 0.85
        ctx.lineWidth = 2.0 / Math.max(0.8, cam.zoom)
        ctx.lineCap = 'round'
        ctx.stroke()
      }
    }

    // 恒星圆球主体（悬停磁性微放大 + 选中精密光学准星）
    const sRad = star.coreR * star.hoverScale
    if (isSelStar) {
      const selCol = star.online ? palette.text : palette.danger
      drawSelectionAura(ctx, star.x, star.y, sRad, selCol, clock, selectionAnim)
    }
    ctx.globalAlpha = (star.online ? 1 : 0.55) * dimFactor
    ctx.beginPath()
    ctx.arc(star.x, star.y, sRad, 0, Math.PI * 2)
    ctx.fillStyle = star.online ? palette.text : palette.surface
    ctx.fill()
    ctx.lineWidth = 1.4
    ctx.strokeStyle = star.online ? palette.lineStrong : palette.danger
    if (!star.online) ctx.setLineDash([2.5, 2.5])
    ctx.stroke()
    ctx.setLineDash([])

    drawPlatformVectorIcon(ctx, star.icon, star.x, star.y, sRad * 0.92, star.online ? palette.bg : palette.textMuted)

    if (isSelStar) {
      drawSelectionReticle(
        ctx,
        star.x,
        star.y,
        sRad + 5.4,
        star.online ? palette.text : palette.danger,
        clock,
        selectionAnim,
        cam.zoom,
      )
    }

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
      drawSelectionAura(ctx, kx, ky, kRad, coreAccent, clock, selectionAnim)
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

    if (isSelCore) {
      drawSelectionReticle(ctx, kx, ky, kRad + 6.4, coreAccent, clock, selectionAnim, cam.zoom)
    }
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
      drawSelectionAura(ctx, cx, cy, cRad, palette.accent, clock, selectionAnim)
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
    if (isSelClient) {
      drawSelectionReticle(ctx, cx, cy, cRad + 5.2, palette.accent, clock, selectionAnim, cam.zoom)
    }
    ctx.restore()
  }

  // 4. 运行中行星轨道渐变弧形尾迹 + 行星本体 + 双蓝轨圆规卫星
  for (const planet of planets) {
    const star = stars.find(s => s.id === planet.starId)
    if (!star) continue
    const orb = star.agentOrbits.find(o => o.provider === planet.provider)
    const pp = getPlanetPosition(stars, planet)
    const isSel = selection.type === 'planet' && selection.id === planet.id
    const dimFactor = focusStarId && focusStarId !== star.id ? 0.84 : 1

    const birthScale = planet.birth < 1
      ? (Math.sin(planet.birth * Math.PI * 0.72) / Math.sin(Math.PI * 0.72)) * 1.1
      : 1
    // 命中弹性鼓胀（1 -> 1.22 -> 1）
    const hitScale = planet.hitPop > 0 ? 1 + Math.sin(planet.hitPop * Math.PI) * 0.22 : 1
    const rad = planet.radius * birthScale * hitScale * planet.hoverScale

    const iconColor = planet.status === 'gate'
      ? palette.warn
      : planet.status === 'running'
        ? (orb?.colorHex || palette.text)
        : palette.textMuted

    const isRunning = star.online && planet.status === 'running'
    const isIdle = !star.online || planet.status === 'idle'

    // 4a. 运行中行星：恒星径向供能脉冲微光粒
    if (isRunning && orb && planet.birth >= 0.95) {
      const zoomNorm = Math.max(0.8, cam.zoom)
      const feedCycle = ((clock * 0.48) + ((planet.angle % (Math.PI * 2)) + Math.PI * 2) * 0.159) % 1
      if (feedCycle < 0.48) {
        const k = feedCycle / 0.48
        const rStart = star.coreR + 2.5
        const rEnd = Math.max(rStart + 6, orb.r - rad - 3.5)
        const rHead = rStart + (rEnd - rStart) * k
        const rTail = Math.max(rStart, rHead - 8.5)
        const cosA = Math.cos(planet.angle)
        const sinA = Math.sin(planet.angle)
        const pulseAlpha = Math.sin(k * Math.PI) * 0.62 * dimFactor

        ctx.save()
        ctx.lineCap = 'round'
        ctx.beginPath()
        ctx.moveTo(star.x + cosA * rTail, star.y + sinA * rTail)
        ctx.lineTo(star.x + cosA * rHead, star.y + sinA * rHead)
        ctx.strokeStyle = iconColor
        ctx.globalAlpha = pulseAlpha * 0.72
        ctx.lineWidth = 1.25 / zoomNorm
        ctx.stroke()

        ctx.beginPath()
        ctx.arc(star.x + cosA * rHead, star.y + sinA * rHead, 1.35 / zoomNorm, 0, Math.PI * 2)
        ctx.fillStyle = iconColor
        ctx.globalAlpha = pulseAlpha
        ctx.fill()
        ctx.restore()
      }
    }

    // 4b. 卫星蓝轨（圆规描边展开）+ 数据微粒回传 + Agent 头像卫星本体
    if (!lodFar && planet.moons.length > 0) {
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
        const mAccent = PROVIDER_COLORS[mProvider]?.hex || palette.moonBlue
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
          }
        }

        ctx.save()
        ctx.globalAlpha = retAlpha * dimFactor

        if (mSel) {
          drawSelectionAura(ctx, mp.x, mp.y, mRad, mAccent, clock, selectionAnim)
        } else if (mActive) {
          const mPulse = 0.5 + 0.5 * Math.sin(clock * 3.5 + moon.angle)
          drawRunningGlow(ctx, mp.x, mp.y, mRad, mAccent, mPulse, retAlpha * dimFactor)
        }

        // 纯净背景遮罩圆，避免蓝色子轨道线穿过 Agent 头像（无外描边）
        ctx.beginPath()
        ctx.arc(mp.x, mp.y, mRad + 0.55, 0, Math.PI * 2)
        ctx.fillStyle = palette.bg
        ctx.fill()

        // 闲置卫星柔和降饱和与半透明，拉开与运行态差距
        ctx.globalAlpha = (mWork && star.online ? 1 : 0.52) * retAlpha * dimFactor
        drawAgentPlanetIcon(ctx, mProvider, mp.x, mp.y, mRad * 2.1, mIconColor, !mWork || !star.online)

        if (mSel) {
          drawSelectionReticle(ctx, mp.x, mp.y, mRad + 3.1, mAccent, clock, selectionAnim, cam.zoom, true)
        }
        ctx.restore()
      }
    }

    // 4c. 行星状态环 + 选中柔光晕/光学准星 + 运行中呼吸晕 + 原生 Agent 图标本体
    ctx.save()
    const planetBaseAlpha = (!star.online ? 0.38 : isIdle ? 0.56 : 1) * dimFactor
    ctx.globalAlpha = planetBaseAlpha

    if (isSel) {
      drawSelectionAura(ctx, pp.x, pp.y, rad, iconColor, clock, selectionAnim)
    }

    if (planet.status === 'gate' && planet.gate?.state === 'open') {
      const wave = (clock * 0.78) % 1
      ctx.beginPath()
      ctx.arc(pp.x, pp.y, rad + 1.5 + wave * 9.5, 0, Math.PI * 2)
      ctx.strokeStyle = palette.warn
      ctx.globalAlpha = (1 - wave) * 0.68 * dimFactor
      ctx.lineWidth = 1.1
      ctx.stroke()
      ctx.globalAlpha = planetBaseAlpha
    } else if (isRunning) {
      // 运行中行星渐变呼吸光晕（0.19 <-> 0.33）
      const pulse = 0.5 + 0.5 * Math.sin(clock * 3.2 + planet.angle)
      drawRunningGlow(ctx, pp.x, pp.y, rad, iconColor, pulse, dimFactor)
      ctx.globalAlpha = planetBaseAlpha
    }

    // 闲置行星略微收敛尺寸，进一步强化运行中行星的主角感
    const drawRad = isIdle ? rad * 0.93 : rad
    ctx.beginPath()
    ctx.arc(pp.x, pp.y, drawRad + 0.8, 0, Math.PI * 2)
    ctx.fillStyle = palette.bg
    ctx.fill()

    drawAgentPlanetIcon(ctx, planet.provider, pp.x, pp.y, drawRad * 2.15, iconColor, isIdle)

    if (isSel) {
      drawSelectionReticle(ctx, pp.x, pp.y, rad + 4.8, iconColor, clock, selectionAnim, cam.zoom)
    }
    ctx.restore()
  }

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

  ctx.restore()
}
