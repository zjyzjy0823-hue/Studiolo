/**
 * Procedural volumetric nebula / historical debris arc renderer (Canvas 2D).
 *
 * Seven-layer structure:
 *   1. Outer atmospheric halo (wide feathered decay)
 *   2. Sculpted main dust body (multi-scale domain-warped fbm + tidal rifts)
 *   3. Keplerian shear filaments (elongated anisotropic ridge streams)
 *   4. Inner dark dust absorption rim (Bok shadow wall)
 *   5. Star-lit illuminated inner edge (grazing rim highlight)
 *   6. Bright stardust knots + live drifting dust grains & glimmering embers
 *   7. High-legibility count marker that unfolds into an interactive pill on hover
 *
 * Dedicated dark-space (luminous screen/lighter) and light-canvas (mineral indigo
 * & burnished gold) color palettes keep both themes vivid and crisp.
 */
import { FONT_SCALE_OPTIONS } from '../../composables/useFontScale'

export interface ArcGeometry {
  cx: number
  cy: number
  radius: number
  width: number
  startAngle: number
  endAngle: number
  count: number
  hover: number
}

export interface ArcViewportBounds {
  left: number
  top: number
  right: number
  bottom: number
}

export interface ArcPillRect {
  cx: number
  cy: number
  width: number
  height: number
}

const TAU = Math.PI * 2
const TEXTURE_SCALE = 0.78
const LABEL_DPR = 2
const RADIAL_INNER_PAD = 1.32
const RADIAL_OUTER_PAD = 1.62
const ANGULAR_PAD = 1.18

const THEME_CONFIG = {
  dark: {
    baseAlpha: [0.92, 1.0] as const,
    flowAlpha: [0.96, 1.0] as const,
    bloomAlpha: [0.20, 0.40] as const,
    rimAlpha: [0.94, 1.16] as const,
    dustAlpha: [0.88, 1.08] as const,
    emberAlpha: [0.94, 1.24] as const,
    shadow: [5, 8, 15] as const,
    dustPalette: [
      [178, 212, 246],
      [208, 228, 250],
      [148, 190, 232],
      [234, 210, 180],
      [198, 206, 238],
    ],
    emberPalette: [
      [242, 248, 255],
      [182, 220, 255],
      [252, 214, 166],
      [236, 198, 214],
    ],
    emberCore: '250 253 255',
    hoverRimOuter: 'rgba(186, 222, 255, 0.34)',
    hoverRimInner: 'rgba(252, 236, 206, 0.74)',
  },
  light: {
    baseAlpha: [0.78, 0.94] as const,
    flowAlpha: [0.86, 0.98] as const,
    bloomAlpha: [0, 0] as const,
    rimAlpha: [0.90, 1.08] as const,
    dustAlpha: [0.68, 0.88] as const,
    emberAlpha: [0.82, 1.06] as const,
    shadow: [26, 42, 68] as const,
    dustPalette: [
      [42, 74, 118],
      [68, 98, 140],
      [34, 62, 104],
      [168, 114, 52],
      [88, 106, 148],
    ],
    emberPalette: [
      [204, 134, 44],
      [46, 98, 168],
      [182, 106, 56],
      [76, 86, 142],
    ],
    emberCore: '255 246 226',
    hoverRimOuter: 'rgba(206, 142, 54, 0.34)',
    hoverRimInner: 'rgba(188, 118, 36, 0.72)',
  },
} as const

function mulberry32(seed: number) {
  let a = seed >>> 0
  return function () {
    a |= 0
    a = (a + 0x6d2b79f5) | 0
    let t = Math.imul(a ^ (a >>> 15), 1 | a)
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296
  }
}

function createSimplex2D(seed: number) {
  const rand = mulberry32(seed)
  const p = new Uint8Array(256)
  for (let i = 0; i < 256; i++) p[i] = i
  for (let i = 255; i > 0; i--) {
    const j = (rand() * (i + 1)) | 0
    const tmp = p[i]
    p[i] = p[j]
    p[j] = tmp
  }
  const perm = new Uint8Array(512)
  const permMod12 = new Uint8Array(512)
  for (let i = 0; i < 512; i++) {
    perm[i] = p[i & 255]
    permMod12[i] = perm[i] % 12
  }

  const grad3 = [
    [1, 1], [-1, 1], [1, -1], [-1, -1],
    [1, 0], [-1, 0], [1, 0], [-1, 0],
    [0, 1], [0, -1], [0, 1], [0, -1],
  ]
  const F2 = 0.5 * (Math.sqrt(3) - 1)
  const G2 = (3 - Math.sqrt(3)) / 6

  return function noise2D(xin: number, yin: number) {
    let n0 = 0
    let n1 = 0
    let n2 = 0
    const s = (xin + yin) * F2
    const i = Math.floor(xin + s)
    const j = Math.floor(yin + s)
    const t = (i + j) * G2
    const x0 = xin - (i - t)
    const y0 = yin - (j - t)

    const i1 = x0 > y0 ? 1 : 0
    const j1 = x0 > y0 ? 0 : 1

    const x1 = x0 - i1 + G2
    const y1 = y0 - j1 + G2
    const x2 = x0 - 1 + 2 * G2
    const y2 = y0 - 1 + 2 * G2

    const ii = i & 255
    const jj = j & 255

    let t0 = 0.5 - x0 * x0 - y0 * y0
    if (t0 >= 0) {
      const gi0 = permMod12[ii + perm[jj]]
      t0 *= t0
      n0 = t0 * t0 * (grad3[gi0][0] * x0 + grad3[gi0][1] * y0)
    }

    let t1 = 0.5 - x1 * x1 - y1 * y1
    if (t1 >= 0) {
      const gi1 = permMod12[ii + i1 + perm[jj + j1]]
      t1 *= t1
      n1 = t1 * t1 * (grad3[gi1][0] * x1 + grad3[gi1][1] * y1)
    }

    let t2 = 0.5 - x2 * x2 - y2 * y2
    if (t2 >= 0) {
      const gi2 = permMod12[ii + 1 + perm[jj + 1]]
      t2 *= t2
      n2 = t2 * t2 * (grad3[gi2][0] * x2 + grad3[gi2][1] * y2)
    }

    return 70 * (n0 + n1 + n2)
  }
}

const noise = createSimplex2D(20261201)

function clamp(v: number, lo: number, hi: number) {
  return v < lo ? lo : v > hi ? hi : v
}

function smoothstep(edge0: number, edge1: number, x: number) {
  const t = clamp((x - edge0) / (edge1 - edge0), 0, 1)
  return t * t * (3 - 2 * t)
}

function lerp(a: number, b: number, t: number) {
  return a + (b - a) * t
}

function fbm(x: number, y: number, octaves: number) {
  let sum = 0
  let amp = 0.52
  let freq = 1
  let norm = 0
  for (let i = 0; i < octaves; i++) {
    sum += amp * noise(x * freq, y * freq)
    norm += amp
    const nx = x * 0.8 - y * 0.6
    const ny = x * 0.6 + y * 0.8
    x = nx
    y = ny
    freq *= 2.04
    amp *= 0.5
  }
  return sum / norm
}

function softRidge(x: number, y: number, octaves: number) {
  let sum = 0
  let amp = 0.56
  let freq = 1
  let norm = 0
  for (let i = 0; i < octaves; i++) {
    const n = 1 - Math.abs(noise(x * freq, y * freq))
    sum += Math.pow(n, 1.55) * amp
    norm += amp
    const nx = x * 0.8 - y * 0.6
    const ny = x * 0.6 + y * 0.8
    x = nx
    y = ny
    freq *= 2.02
    amp *= 0.46
  }
  return sum / norm
}

const profiles = [
  {
    density: 0.98,
    widthScale: 0.94,
    filamentBoost: 1.08,
    darkRimStrength: 0.86,
    innerRimStrength: 0.96,
    rifts: [
      { u: -0.34, width: 0.14, depth: 0.78, tilt: 0.24 },
      { u: 0.27, width: 0.13, depth: 0.74, tilt: -0.22 },
    ],
    knots: [
      { u: -0.56, rn: -0.04, sx: 0.13, sr: 0.36, amp: 0.88, warm: 0.28 },
      { u: -0.05, rn: 0.04, sx: 0.16, sr: 0.42, amp: 1.10, warm: 0.72 },
      { u: 0.51, rn: -0.06, sx: 0.14, sr: 0.34, amp: 0.86, warm: 0.48 },
    ],
    dustCount: 220,
    emberCount: 44,
    seed: 31020,
  },
  {
    density: 1.24,
    widthScale: 1.05,
    filamentBoost: 1.24,
    darkRimStrength: 0.94,
    innerRimStrength: 1.06,
    rifts: [
      { u: -0.46, width: 0.095, depth: 0.62, tilt: 0.22 },
      { u: -0.07, width: 0.082, depth: 0.54, tilt: -0.18 },
      { u: 0.38, width: 0.105, depth: 0.64, tilt: 0.20 },
    ],
    knots: [
      { u: -0.68, rn: -0.02, sx: 0.11, sr: 0.34, amp: 0.92, warm: 0.32 },
      { u: -0.26, rn: 0.05, sx: 0.13, sr: 0.40, amp: 1.14, warm: 0.76 },
      { u: 0.12, rn: -0.05, sx: 0.12, sr: 0.38, amp: 1.06, warm: 0.54 },
      { u: 0.58, rn: 0.04, sx: 0.13, sr: 0.36, amp: 0.98, warm: 0.68 },
    ],
    dustCount: 380,
    emberCount: 74,
    seed: 31120,
  },
  {
    density: 1.50,
    widthScale: 1.16,
    filamentBoost: 1.38,
    darkRimStrength: 1.00,
    innerRimStrength: 1.14,
    rifts: [
      { u: -0.62, width: 0.070, depth: 0.54, tilt: 0.18 },
      { u: -0.24, width: 0.068, depth: 0.48, tilt: -0.20 },
      { u: 0.16, width: 0.065, depth: 0.46, tilt: 0.16 },
      { u: 0.56, width: 0.078, depth: 0.56, tilt: -0.18 },
    ],
    knots: [
      { u: -0.78, rn: 0.02, sx: 0.09, sr: 0.36, amp: 0.98, warm: 0.36 },
      { u: -0.44, rn: -0.05, sx: 0.10, sr: 0.40, amp: 1.18, warm: 0.78 },
      { u: -0.06, rn: 0.06, sx: 0.11, sr: 0.42, amp: 1.22, warm: 0.60 },
      { u: 0.32, rn: -0.04, sx: 0.10, sr: 0.38, amp: 1.12, warm: 0.76 },
      { u: 0.71, rn: 0.03, sx: 0.10, sr: 0.34, amp: 0.96, warm: 0.44 },
    ],
    dustCount: 540,
    emberCount: 108,
    seed: 31500,
  },
]

type ArcProfile = (typeof profiles)[number] & { halfSpan: number }

interface TextureGeometry {
  texW: number
  texH: number
  ox: number
  oy: number
  rMid: number
  rHalfWidth: number
}

interface DustParticle {
  u: number
  dr: number
  size: number
  alpha: number
  colorIdx: number
  speed: number
  phase: number
  twinkle: number
}

interface EmberParticle {
  u: number
  dr: number
  r: number
  glow: number
  alpha: number
  colorIdx: number
  speed: number
  phase: number
  twinkle: number
}

interface ArcParticles {
  dust: DustParticle[]
  embers: EmberParticle[]
}

function evaluateArcSample(dTheta: number, dr: number, profile: ArcProfile) {
  const halfSpan = profile.halfSpan
  const u = dTheta / halfSpan // [-1, 1] inside nominal span
  if (Math.abs(u) > ANGULAR_PAD || dr < -RADIAL_INNER_PAD || dr > RADIAL_OUTER_PAD) return null

  // Low-frequency organic thickness & centerline undulation along the arc
  const thickNoise = 0.5 + 0.5 * fbm(dTheta * 2.3 + 1.9, 2.7, 3)
  const thickWave = 0.14 * Math.sin(dTheta * 5.6 + 0.9) + 0.09 * Math.cos(dTheta * 9.2 - 1.1)
  const localWidth = clamp((0.68 + 0.44 * thickNoise + thickWave) * profile.widthScale, 0.46, 1.48)

  // Centerline gentle radial meander
  const centerShift = 0.11 * fbm(dTheta * 2.1 - 3.4, 5.2, 2)
  const rn = (dr - centerShift) / localWidth

  // Asymmetric wispy tip feathering (trailing +u tail slightly longer & more fragmented)
  const tipWarp = 0.14 * fbm(dr * 2.4 + 3.1, u * 1.9 - 1.2, 2)
  const effAbsU = Math.abs(u) + (u > 0 ? -0.03 : 0.01) + tipWarp
  const angEnv = smoothstep(1.06, 0.44, effAbsU)
  if (angEnv <= 0.002) return null

  // Asymmetric radial envelope: sharper inner edge, wide feathered outer glow
  const innerCut = smoothstep(-0.92, -0.22, rn)
  const outerCore = smoothstep(1.18, 0.05, rn)
  const outerHalo = smoothstep(1.56, -0.08, rn)
  const innerHalo = smoothstep(-1.14, -0.30, rn)
  if (outerHalo * innerHalo <= 0.002) return null

  // Natural tidal rifts / breaks (never a uniform ribbon)
  let riftFactor = 1.0
  for (let i = 0; i < profile.rifts.length; i++) {
    const rf = profile.rifts[i]
    const du = (u - rf.u) + rn * rf.tilt * 0.24
    const g = Math.exp(-(du * du) / (2 * rf.width * rf.width))
    riftFactor *= 1 - rf.depth * g
  }
  const microPinch = 0.78 + 0.22 * (0.5 + 0.5 * fbm(dTheta * 5.2 + 8.3, rn * 1.4 - 2.1, 2))
  const beltMask = angEnv * innerCut * outerCore * riftFactor * microPinch

  // 2-stage domain warping stretched along orbital shear direction (theta)
  const st = dTheta * 3.2
  const sr = rn * 1.95
  const qx = fbm(st * 0.92 + 2.3, sr * 0.92 + 6.7, 3)
  const qy = fbm(st * 0.92 + 7.9, sr * 0.92 - 1.4, 3)

  const wx = fbm(st * 1.32 + 0.88 * qx - 3.1, sr * 1.32 + 0.88 * qy + 2.8, 3)
  const wy = fbm(st * 1.32 + 0.88 * qx + 4.4, sr * 1.32 + 0.88 * qy - 5.2, 3)

  const sx = st + 0.44 * wx
  const sy = sr + 0.26 * wy

  // Multi-scale cosmic cloud density + powdery dust grain
  const billowLarge = 0.5 + 0.5 * fbm(sx * 1.18 + 0.6, sy * 1.26 - 0.8, 4)
  const billowMid = 0.5 + 0.5 * fbm(sx * 2.45 - 4.1, sy * 2.55 + 3.2, 3)
  const dustGrain = 0.5 + 0.5 * fbm(sx * 5.6 + 1.9, sy * 6.0 - 2.3, 2)

  // Anisotropic Keplerian shear ridges (elongated along arc)
  const shearRidge = softRidge(sx * 1.42 + 0.28 * wx, sy * 2.55 + 0.24 * wy, 3)

  /* ---- Component 1: Outer Atmospheric Halo (soft wide outer decay) ---- */
  const haloEnv = angEnv * innerHalo * outerHalo * (0.30 + 0.70 * riftFactor)
  const haloCloud = clamp(billowLarge * 0.64 + billowMid * 0.28 + dustGrain * 0.08, 0, 1)
  const haloVal = clamp(Math.pow(haloCloud, 1.05) * haloEnv * (0.56 + 0.30 * profile.density), 0, 1)

  /* ---- Component 2: Sculpted Main Dust Body ---- */
  const bodyCloud = clamp(billowLarge * 0.52 + billowMid * 0.36 + dustGrain * 0.16 - 0.06, 0, 1)
  const bodyVal = clamp(Math.pow(bodyCloud, 1.12) * beltMask * (0.74 + 0.34 * profile.density), 0, 1)

  /* ---- Component 3: Luminous Shear Filaments ---- */
  const filRidge = Math.pow(clamp(shearRidge * (0.60 + 0.52 * billowMid) - 0.24, 0, 1), 1.75)
  const filVal = clamp(filRidge * angEnv * innerCut * outerHalo * (0.38 + 0.62 * riftFactor) * 1.78 * profile.filamentBoost, 0, 1)

  /* ---- Component 4: Inner Dark Dust Absorption Rim (Bok shadow wall) ---- */
  const innerWallPos = -0.44 + 0.13 * qy - 0.07 * wy
  const darkDist = Math.abs(rn - innerWallPos)
  const darkBand = Math.exp(-(darkDist * darkDist) / (2 * 0.145 * 0.145))
  const darkTex = clamp(0.45 + 0.55 * fbm(sx * 2.2 + 5.3, sy * 2.4 - 3.7, 3), 0, 1)
  const midPocket = smoothstep(0.56, 0.84, 1 - billowMid) * smoothstep(0.55, 0.05, Math.abs(rn + 0.08)) * 0.42
  const darkVal = clamp(
    (darkBand * darkTex * 1.10 + midPocket) *
    angEnv * (0.35 + 0.65 * riftFactor) * profile.darkRimStrength,
    0, 0.92,
  )

  /* ---- Component 5: Illuminated Inner Edge (Grazing Starlight Rim) ---- */
  const rimPos = innerWallPos - 0.105
  const rimDist = Math.abs(rn - rimPos)
  const rimSharp = Math.exp(-(rimDist * rimDist) / (2 * 0.056 * 0.056))
  const rimSoft = Math.exp(-(rimDist * rimDist) / (2 * 0.145 * 0.145)) * 0.42
  const rimBreak = clamp(0.36 + 0.84 * shearRidge * (0.5 + 0.5 * billowMid), 0, 1)
  const innerRimVal = clamp(
    (rimSharp + rimSoft) * rimBreak * angEnv * (0.10 + 0.90 * riftFactor) * profile.innerRimStrength,
    0, 1,
  )

  /* ---- Component 6: Bright Stardust Knots ---- */
  let knotVal = 0
  let knotWarm = 0
  for (let i = 0; i < profile.knots.length; i++) {
    const k = profile.knots[i]
    const ku = (u - k.u + 0.03 * qx) / k.sx
    const kr = (rn - k.rn + 0.09 * qy) / k.sr
    const kv = Math.exp(-(ku * ku + kr * kr) * 0.82) * k.amp
    if (kv > 0.005) {
      knotVal += kv
      knotWarm += kv * k.warm
    }
  }
  const knotCloud = clamp(
    knotVal * (0.48 + 0.70 * billowMid + 0.25 * dustGrain) * angEnv * (0.44 + 0.56 * riftFactor),
    0, 1.40,
  )
  const warmMix = knotVal > 0.001 ? clamp(knotWarm / knotVal, 0, 1) : 0.35

  // Subtle cool-to-plum hue shift along arc
  const hueShift = clamp(0.5 + 0.45 * Math.sin(dTheta * 1.9 + 0.6) + 0.25 * qx, 0, 1)

  return {
    haloVal,
    bodyVal,
    filVal,
    darkVal,
    innerRimVal,
    knotCloud,
    warmMix,
    hueShift,
    dustGrain,
  }
}

function createCanvas(w: number, h: number): HTMLCanvasElement {
  const canvas = document.createElement('canvas')
  canvas.width = w
  canvas.height = h
  return canvas
}

function bakeArcTextures(profile: ArcProfile, cfg: TextureGeometry, light: boolean) {
  const { texW, texH, ox, oy, rMid, rHalfWidth } = cfg

  const baseC = createCanvas(texW, texH)
  const flowC = createCanvas(texW, texH)
  const rimC = createCanvas(texW, texH)

  const baseCtx = baseC.getContext('2d')
  const flowCtx = flowC.getContext('2d')
  const rimCtx = rimC.getContext('2d')
  if (!baseCtx || !flowCtx || !rimCtx) return

  const baseImg = baseCtx.createImageData(texW, texH)
  const flowImg = flowCtx.createImageData(texW, texH)
  const rimImg = rimCtx.createImageData(texW, texH)

  const bd = baseImg.data
  const fd = flowImg.data
  const rd = rimImg.data

  const rMin = rMid - rHalfWidth * RADIAL_INNER_PAD
  const rMax = rMid + rHalfWidth * RADIAL_OUTER_PAD
  const rMin2 = rMin * rMin
  const rMax2 = rMax * rMax
  const maxDTheta = profile.halfSpan * ANGULAR_PAD
  const shadow = light ? THEME_CONFIG.light.shadow : THEME_CONFIG.dark.shadow

  for (let py = 0; py < texH; py++) {
    const dy = py - oy
    for (let px = 0; px < texW; px++) {
      const dx = px - ox
      const r2 = dx * dx + dy * dy
      if (r2 < rMin2 || r2 > rMax2) continue

      const dTheta = Math.atan2(dy, dx)
      if (Math.abs(dTheta) > maxDTheta) continue

      const r = Math.sqrt(r2)
      const dr = (r - rMid) / rHalfWidth
      const sample = evaluateArcSample(dTheta, dr, profile)
      if (!sample) continue

      const idx = (py * texW + px) * 4
      const {
        haloVal,
        bodyVal,
        filVal,
        darkVal,
        innerRimVal,
        knotCloud,
        warmMix,
        hueShift,
        dustGrain,
      } = sample

      // ---- Base Layer: Outer Halo + Sculpted Body + Inner Dark Dust Absorption Wall ----
      const hR = light
        ? 132 + hueShift * 18 - haloVal * 10
        : 34 + hueShift * 44 + haloVal * 28
      const hG = light
        ? 158 + (1 - hueShift) * 14 - haloVal * 10
        : 58 + (1 - hueShift) * 34 + haloVal * 34
      const hB = light
        ? 198 + (1 - hueShift) * 16 - haloVal * 8
        : 104 + (1 - hueShift) * 38 + hueShift * 22 + haloVal * 44

      const bR = light
        ? 62 + hueShift * 26 - bodyVal * 18 + dustGrain * 14
        : 76 + bodyVal * 72 + hueShift * 34 + dustGrain * 18
      const bG = light
        ? 94 + (1 - hueShift) * 16 - bodyVal * 16 + dustGrain * 14
        : 118 + bodyVal * 82 + (1 - hueShift) * 26 + dustGrain * 18
      const bB = light
        ? 144 + (1 - hueShift) * 14 - bodyVal * 12 + dustGrain * 14
        : 164 + bodyVal * 78 + dustGrain * 18

      const cloudA = light
        ? clamp(haloVal * 0.58 + bodyVal * 0.80, 0, 0.90)
        : clamp(haloVal * 0.78 + bodyVal * 0.88, 0, 0.96)

      if (cloudA > 0.002 || darkVal > 0.005) {
        const mixB = clamp(bodyVal / (bodyVal + haloVal * 0.68 + 0.001), 0, 1)
        let outR = lerp(hR, bR, mixB)
        let outG = lerp(hG, bG, mixB)
        let outB = lerp(hB, bB, mixB)

        // Carve the dark dust absorption wall along the inner flank
        const occ = clamp(darkVal * (light ? 0.82 : 0.92), 0, 0.93)
        outR = lerp(outR, shadow[0], occ)
        outG = lerp(outG, shadow[1], occ)
        outB = lerp(outB, shadow[2], occ)

        const finalA = clamp(Math.max(cloudA, darkVal * (light ? 0.74 : 0.82)), 0, 0.96)
        bd[idx] = clamp(outR, 0, 255)
        bd[idx + 1] = clamp(outG, 0, 255)
        bd[idx + 2] = clamp(outB, 0, 255)
        bd[idx + 3] = Math.round(finalA * 255)
      }

      // ---- Flow Layer: Shear Filaments + Warm/Cool Stardust Knots ----
      const fA = light
        ? clamp(filVal * 0.56 + knotCloud * 0.68, 0, 0.88)
        : clamp(filVal * 0.66 + knotCloud * 0.74, 0, 0.95)
      if (fA > 0.004) {
        const kShare = clamp(knotCloud / (knotCloud + filVal + 0.001), 0, 1)
        const filR = light ? 46 + hueShift * 34 : 132 + hueShift * 48 + filVal * 40
        const filG = light ? 84 + (1 - hueShift) * 20 : 178 + (1 - hueShift) * 28 + filVal * 36
        const filB = light ? 148 + filVal * 26 : 222 + filVal * 32

        const knR = light
          ? lerp(58, 204, warmMix) + knotCloud * 10
          : lerp(164, 246, warmMix) + knotCloud * 20
        const knG = light
          ? lerp(108, 134, warmMix) + knotCloud * 8
          : lerp(206, 202, warmMix) + knotCloud * 18
        const knB = light
          ? lerp(174, 52, warmMix)
          : lerp(248, 152, warmMix) + knotCloud * 14

        const flowOcc = 1 - darkVal * (light ? 0.34 : 0.42)
        fd[idx] = clamp(lerp(filR, knR, kShare), 0, 255)
        fd[idx + 1] = clamp(lerp(filG, knG, kShare), 0, 255)
        fd[idx + 2] = clamp(lerp(filB, knB, kShare), 0, 255)
        fd[idx + 3] = Math.round(clamp(fA * flowOcc, 0, 0.95) * 255)
      }

      // ---- Inner Rim Layer: Star-Lit Illuminated Inner Edge ----
      if (innerRimVal > 0.006) {
        const rimWarm = clamp(0.46 + 0.34 * Math.cos(dTheta * 2.6) + 0.20 * warmMix, 0, 1)
        const rR = light ? lerp(188, 224, rimWarm) : lerp(174, 250, rimWarm)
        const rG = light ? lerp(128, 162, rimWarm) : lerp(214, 222, rimWarm)
        const rB = light ? lerp(52, 68, rimWarm) : lerp(250, 178, rimWarm)
        rd[idx] = clamp(rR, 0, 255)
        rd[idx + 1] = clamp(rG, 0, 255)
        rd[idx + 2] = clamp(rB, 0, 255)
        rd[idx + 3] = Math.round(clamp(innerRimVal * (light ? 0.88 : 0.90), 0, 0.95) * 255)
      }
    }
  }

  baseCtx.putImageData(baseImg, 0, 0)
  flowCtx.putImageData(flowImg, 0, 0)
  rimCtx.putImageData(rimImg, 0, 0)

  return { baseC, flowC, rimC }
}

function buildArcParticles(tier: number): ArcParticles {
  const profile = profiles[tier]
  const rand = mulberry32(profile.seed)
  const dust: DustParticle[] = []
  const embers: EmberParticle[] = []

  // Rejection-sampled fine cosmic dust grains weighted by belt structure
  let guard = 0
  while (dust.length < profile.dustCount && guard < profile.dustCount * 12) {
    guard++
    const u = (rand() * 2 - 1) * 1.04
    const rn = (rand() + rand() - 1) * 1.08 + 0.08
    const env = smoothstep(1.06, 0.42, Math.abs(u)) * smoothstep(-0.88, -0.25, rn) * smoothstep(1.22, 0.05, rn)

    let rift = 1
    for (let i = 0; i < profile.rifts.length; i++) {
      const rf = profile.rifts[i]
      const du = (u - rf.u) + rn * rf.tilt * 0.24
      rift *= 1 - rf.depth * 0.72 * Math.exp(-(du * du) / (2 * rf.width * rf.width))
    }
    if (rand() > env * rift * 1.15) continue

    const kepler = 1.0 - rn * 0.22
    dust.push({
      u,
      dr: rn * profile.widthScale,
      size: 0.65 + rand() * 0.95,
      alpha: 0.24 + rand() * 0.50,
      colorIdx: (rand() * 5) | 0,
      speed: (0.0042 + rand() * 0.0048) * kepler,
      phase: rand() * TAU,
      twinkle: 0.40 + rand() * 0.80,
    })
  }

  // Luminous stardust embers clustered preferentially in knots + along illuminated inner edge
  for (let i = 0; i < profile.emberCount; i++) {
    let u: number
    let rn: number
    let isKnot = false
    if (i < profile.emberCount * 0.62) {
      const k = profile.knots[i % profile.knots.length]
      u = k.u + (rand() + rand() - 1) * k.sx * 1.35
      rn = k.rn + (rand() + rand() - 1) * k.sr * 0.95
      isKnot = true
    } else if (i < profile.emberCount * 0.84) {
      u = (rand() * 2 - 1) * 0.82
      rn = -0.52 + (rand() - 0.5) * 0.16
    } else {
      u = (rand() * 2 - 1) * 0.92
      rn = 0.25 + rand() * 0.72
    }

    const isHero = isKnot && rand() < 0.28
    const kepler = 1.0 - rn * 0.24
    embers.push({
      u: clamp(u, -0.98, 0.98),
      dr: rn * profile.widthScale,
      r: isHero ? 1.35 + rand() * 0.55 : 0.75 + rand() * 0.55,
      glow: isHero ? 6.2 + rand() * 3.2 : 2.8 + rand() * 2.2,
      alpha: isHero ? 0.76 + rand() * 0.20 : 0.42 + rand() * 0.34,
      colorIdx: (rand() * 4) | 0,
      speed: (0.0052 + rand() * 0.0046) * kepler,
      phase: rand() * TAU,
      twinkle: 0.50 + rand() * 0.95,
    })
  }

  return { dust, embers }
}

const particlesCache = new Map<number, ArcParticles>()
function particlesFor(tier: number): ArcParticles {
  let entry = particlesCache.get(tier)
  if (!entry) {
    entry = buildArcParticles(tier)
    particlesCache.set(tier, entry)
  }
  return entry
}

// Pre-baked tiny radial glow sprites so drawing 40–110 embers allocates zero gradients per frame.
const EMBER_SPRITE_SIZE = 32
const emberSpriteCache = new Map<string, HTMLCanvasElement[]>()
function emberSpritesFor(light: boolean): HTMLCanvasElement[] {
  const key = light ? 'light' : 'dark'
  const existing = emberSpriteCache.get(key)
  if (existing) return existing
  const palette = light ? THEME_CONFIG.light.emberPalette : THEME_CONFIG.dark.emberPalette
  const sprites = palette.map(([r, g, b]) => {
    const c = createCanvas(EMBER_SPRITE_SIZE, EMBER_SPRITE_SIZE)
    const cctx = c.getContext('2d')
    if (cctx) {
      const half = EMBER_SPRITE_SIZE / 2
      const grad = cctx.createRadialGradient(half, half, 0, half, half, half)
      grad.addColorStop(0, `rgb(${r} ${g} ${b} / 0.92)`)
      grad.addColorStop(0.32, `rgb(${r} ${g} ${b} / 0.34)`)
      grad.addColorStop(1, `rgb(${r} ${g} ${b} / 0)`)
      cctx.fillStyle = grad
      cctx.fillRect(0, 0, EMBER_SPRITE_SIZE, EMBER_SPRITE_SIZE)
    }
    return c
  })
  emberSpriteCache.set(key, sprites)
  return sprites
}

function drawLiveParticles(
  ctx: CanvasRenderingContext2D,
  particles: ArcParticles,
  g: ArcGeometry,
  halfSpan: number,
  time: number,
  light: boolean,
) {
  const theme = light ? THEME_CONFIG.light : THEME_CONFIG.dark
  const rMid = g.radius
  const rHalfWidth = g.width / 2
  const dustGain = lerp(theme.dustAlpha[0], theme.dustAlpha[1], g.hover)
  const emberGain = lerp(theme.emberAlpha[0], theme.emberAlpha[1], g.hover)
  const glowBoost = 1 + 0.26 * g.hover

  // Fine drifting cosmic dust grains
  ctx.save()
  ctx.globalCompositeOperation = light ? 'source-over' : 'screen'
  for (let i = 0; i < particles.dust.length; i++) {
    const p = particles.dust[i]
    let u = p.u + time * p.speed
    u = ((((u + 1.04) % 2.08) + 2.08) % 2.08) - 1.04
    const endFade = smoothstep(1.04, 0.60, Math.abs(u))
    if (endFade <= 0.02) continue

    const ang = u * halfSpan
    const rad = rMid + p.dr * rHalfWidth
    const tw = 0.76 + 0.24 * Math.sin(time * p.twinkle + p.phase)
    const a = p.alpha * tw * endFade * dustGain
    if (a < 0.02) continue

    const [r, gr, b] = theme.dustPalette[p.colorIdx]
    ctx.fillStyle = `rgb(${r} ${gr} ${b} / ${a.toFixed(3)})`
    ctx.beginPath()
    ctx.arc(Math.cos(ang) * rad, Math.sin(ang) * rad, p.size, 0, TAU)
    ctx.fill()
  }
  ctx.restore()

  // Glimmering stardust embers with pre-baked soft haloes
  const sprites = emberSpritesFor(light)
  ctx.save()
  ctx.globalCompositeOperation = light ? 'source-over' : 'lighter'
  for (let i = 0; i < particles.embers.length; i++) {
    const e = particles.embers[i]
    let u = e.u + time * e.speed
    u = ((((u + 1.0) % 2.0) + 2.0) % 2.0) - 1.0
    const endFade = smoothstep(1.0, 0.56, Math.abs(u))
    if (endFade <= 0.02) continue

    const ang = u * halfSpan
    const rad = rMid + e.dr * rHalfWidth
    const px = Math.cos(ang) * rad
    const py = Math.sin(ang) * rad
    const tw = 0.70 + 0.30 * Math.sin(time * e.twinkle + e.phase)
    const a = Math.min(1, e.alpha * tw * endFade * emberGain)
    if (a < 0.02) continue

    const glowR = e.glow * glowBoost
    ctx.globalAlpha = a * (light ? 0.78 : 0.90)
    ctx.drawImage(sprites[e.colorIdx], px - glowR, py - glowR, glowR * 2, glowR * 2)

    ctx.globalAlpha = Math.min(1, a * (light ? 0.92 : 1.05))
    ctx.fillStyle = light
      ? `rgb(${theme.emberPalette[e.colorIdx].join(' ')})`
      : `rgb(${theme.emberCore})`
    ctx.beginPath()
    ctx.arc(px, py, e.r, 0, TAU)
    ctx.fill()
  }
  ctx.restore()
}

function drawHoverRimContour(
  ctx: CanvasRenderingContext2D,
  g: ArcGeometry,
  halfSpan: number,
  light: boolean,
) {
  if (g.hover <= 0.01) return
  const theme = light ? THEME_CONFIG.light : THEME_CONFIG.dark
  const rimR = g.radius - g.width * 0.25
  const arcHalf = halfSpan * 0.88
  const tipY = Math.sin(Math.min(arcHalf, Math.PI / 2)) * rimR

  ctx.save()
  ctx.globalCompositeOperation = light ? 'source-over' : 'screen'
  ctx.lineCap = 'round'

  const outerGrad = ctx.createLinearGradient(0, -tipY, 0, tipY)
  outerGrad.addColorStop(0, 'rgba(0, 0, 0, 0)')
  outerGrad.addColorStop(0.22, theme.hoverRimOuter)
  outerGrad.addColorStop(0.5, theme.hoverRimOuter)
  outerGrad.addColorStop(0.78, theme.hoverRimOuter)
  outerGrad.addColorStop(1, 'rgba(0, 0, 0, 0)')

  ctx.globalAlpha = g.hover * 0.85
  ctx.strokeStyle = outerGrad
  ctx.lineWidth = 7
  ctx.beginPath()
  ctx.arc(0, 0, rimR, -arcHalf, arcHalf)
  ctx.stroke()

  const innerGrad = ctx.createLinearGradient(0, -tipY, 0, tipY)
  innerGrad.addColorStop(0, 'rgba(0, 0, 0, 0)')
  innerGrad.addColorStop(0.20, theme.hoverRimInner)
  innerGrad.addColorStop(0.5, theme.hoverRimInner)
  innerGrad.addColorStop(0.80, theme.hoverRimInner)
  innerGrad.addColorStop(1, 'rgba(0, 0, 0, 0)')

  ctx.globalAlpha = g.hover * 0.90
  ctx.strokeStyle = innerGrad
  ctx.lineWidth = 1.6
  ctx.beginPath()
  ctx.arc(0, 0, rimR, -arcHalf, arcHalf)
  ctx.stroke()
  ctx.restore()
}

function arcSpan(g: ArcGeometry): number {
  const span = g.endAngle - g.startAngle
  return span >= TAU ? TAU : ((span % TAU) + TAU) % TAU
}

function textureGeometry(radius: number, width: number, halfSpan: number): TextureGeometry {
  const rMid = radius * TEXTURE_SCALE
  const rHalfWidth = width * TEXTURE_SCALE / 2
  const rMax = rMid + rHalfWidth * RADIAL_OUTER_PAD
  const rMin = Math.max(0, rMid - rHalfWidth * RADIAL_INNER_PAD)
  const extent = Math.min(Math.PI, halfSpan * ANGULAR_PAD)
  const cos = Math.cos(extent)
  const left = Math.floor(cos * (cos < 0 ? rMax : rMin)) - 6
  const halfHeight = Math.ceil(rMax * Math.sin(Math.min(extent, Math.PI / 2))) + 6
  return {
    texW: Math.ceil(rMax) - left + 6,
    texH: halfHeight * 2,
    ox: -left,
    oy: halfHeight,
    rMid,
    rHalfWidth,
  }
}

const textureCache = new WeakMap<CanvasRenderingContext2D, {
  tier: number
  radius: number
  width: number
  span: number
  light: boolean
  cfg: TextureGeometry
  layers: ReturnType<typeof bakeArcTextures>
}>()

function texturesFor(ctx: CanvasRenderingContext2D, g: ArcGeometry, span: number, light: boolean) {
  const tier = g.count < 50 ? 0 : g.count < 200 ? 1 : 2
  const cached = textureCache.get(ctx)
  if (
    cached
    && cached.tier === tier
    && cached.radius === g.radius
    && cached.width === g.width
    && cached.light === light
    && Math.abs(cached.span - span) < 1e-9
  ) {
    return cached
  }

  const cfg = textureGeometry(g.radius, g.width, span / 2)
  const layers = bakeArcTextures({ ...profiles[tier], halfSpan: span / 2 }, cfg, light)
  const next = { tier, radius: g.radius, width: g.width, span, light, cfg, layers }
  textureCache.set(ctx, next)
  return next
}

function traceRoundedRect(
  ctx: CanvasRenderingContext2D,
  x: number,
  y: number,
  w: number,
  h: number,
  r: number,
) {
  const rad = Math.min(r, w / 2, h / 2)
  ctx.beginPath()
  ctx.moveTo(x + rad, y)
  ctx.lineTo(x + w - rad, y)
  ctx.arcTo(x + w, y, x + w, y + rad, rad)
  ctx.lineTo(x + w, y + h - rad)
  ctx.arcTo(x + w, y + h, x + w - rad, y + h, rad)
  ctx.lineTo(x + rad, y + h)
  ctx.arcTo(x, y + h, x, y + h - rad, rad)
  ctx.lineTo(x, y + rad)
  ctx.arcTo(x, y, x + rad, y, rad)
  ctx.closePath()
}

const labelCache = new WeakMap<CanvasRenderingContext2D, {
  count: number
  fontScaleId: string | undefined
  light: boolean
  countLabel: HTMLCanvasElement
  countW: number
  countH: number
  historyLabel: HTMLCanvasElement
  historyW: number
  historyH: number
  pillInnerW: number
  pillInnerH: number
}>()

const pillRectCache = new WeakMap<CanvasRenderingContext2D, ArcPillRect>()

function labelsFor(ctx: CanvasRenderingContext2D, count: number, light: boolean) {
  const fontScaleId = document.documentElement.dataset.fontSize
  const existing = labelCache.get(ctx)
  if (
    existing
    && existing.count === count
    && existing.fontScaleId === fontScaleId
    && existing.light === light
  ) {
    return existing
  }

  const scale = FONT_SCALE_OPTIONS.find(option => option.id === fontScaleId)?.factor ?? 1
  const countFont = `600 ${(0.95 * scale).toFixed(3)}rem system-ui, -apple-system, sans-serif`
  const pillFont = `500 ${(0.84 * scale).toFixed(3)}rem system-ui, -apple-system, sans-serif`

  const measureCanvas = createCanvas(1, 1)
  const measureCtx = measureCanvas.getContext('2d')
  if (!measureCtx) return

  // 1. Resting count badge (optical cushion, crisp high-legibility digits, 2x supersampled)
  const countStr = String(count)
  measureCtx.font = countFont
  const countTextW = measureCtx.measureText(countStr).width
  const countW = Math.max(Math.ceil(54 * scale), Math.ceil(countTextW + 30 * scale))
  const countH = Math.ceil(48 * scale)
  const countLabel = createCanvas(countW * LABEL_DPR, countH * LABEL_DPR)
  const countCtx = countLabel.getContext('2d')
  if (!countCtx) return

  countCtx.scale(LABEL_DPR, LABEL_DPR)
  const cx = countW / 2
  const cy = countH / 2
  const cushionR = Math.max(cx, cy)
  const cushion = countCtx.createRadialGradient(cx, cy, 0, cx, cy, cushionR)
  const cushionRgb = light ? '253 253 254' : '8 11 18'
  cushion.addColorStop(0, `rgb(${cushionRgb} / ${light ? 0.76 : 0.62})`)
  cushion.addColorStop(0.55, `rgb(${cushionRgb} / ${light ? 0.34 : 0.28})`)
  cushion.addColorStop(1, `rgb(${cushionRgb} / 0)`)
  countCtx.fillStyle = cushion
  countCtx.fillRect(0, 0, countW, countH)

  countCtx.font = countFont
  countCtx.textAlign = 'center'
  countCtx.textBaseline = 'middle'
  countCtx.shadowColor = light ? 'rgb(255 255 255 / 0.85)' : 'rgb(4 7 14 / 0.95)'
  countCtx.shadowBlur = light ? 4 : 7
  countCtx.fillStyle = light ? 'rgb(28 45 72 / 0.88)' : 'rgb(234 242 254 / 0.90)'
  countCtx.fillText(countStr, cx, cy)

  // 2. Hover interactive glass pill ("历史 · N →", 2x supersampled)
  const pillText = `历史 · ${countStr} →`
  measureCtx.font = pillFont
  const pillTextW = measureCtx.measureText(pillText).width
  const padX = Math.ceil(14 * scale)
  const pillInnerW = Math.ceil(pillTextW + padX * 2)
  const pillInnerH = Math.ceil(28 * scale)
  const shadowMargin = 10
  const historyW = pillInnerW + shadowMargin * 2
  const historyH = pillInnerH + shadowMargin * 2
  const historyLabel = createCanvas(historyW * LABEL_DPR, historyH * LABEL_DPR)
  const historyCtx = historyLabel.getContext('2d')
  if (!historyCtx) return

  historyCtx.scale(LABEL_DPR, LABEL_DPR)
  historyCtx.save()
  historyCtx.shadowColor = light ? 'rgb(22 38 68 / 0.16)' : 'rgb(2 5 12 / 0.68)'
  historyCtx.shadowBlur = light ? 10 : 12
  historyCtx.shadowOffsetY = 2
  traceRoundedRect(historyCtx, shadowMargin, shadowMargin, pillInnerW, pillInnerH, pillInnerH / 2)
  historyCtx.fillStyle = light ? 'rgb(255 255 255 / 0.92)' : 'rgb(12 18 30 / 0.86)'
  historyCtx.fill()
  historyCtx.restore()

  traceRoundedRect(historyCtx, shadowMargin + 0.5, shadowMargin + 0.5, pillInnerW - 1, pillInnerH - 1, (pillInnerH - 1) / 2)
  historyCtx.strokeStyle = light ? 'rgb(46 76 122 / 0.30)' : 'rgb(186 218 252 / 0.38)'
  historyCtx.lineWidth = 1
  historyCtx.stroke()

  historyCtx.font = pillFont
  historyCtx.textAlign = 'center'
  historyCtx.textBaseline = 'middle'
  historyCtx.fillStyle = light ? 'rgb(24 40 66 / 0.95)' : 'rgb(238 245 255 / 0.96)'
  historyCtx.fillText(pillText, historyW / 2, historyH / 2 + 0.5)

  const labels = {
    count,
    fontScaleId,
    light,
    countLabel,
    countW,
    countH,
    historyLabel,
    historyW,
    historyH,
    pillInnerW,
    pillInnerH,
  }
  labelCache.set(ctx, labels)
  return labels
}

const labelOffsets = [0, -0.17, 0.17, -0.32, 0.32, -0.43, 0.43]

export function computeArcPillPlacement(
  g: ArcGeometry,
  bounds: ArcViewportBounds,
  dims: {
    countW: number
    countH: number
    historyW: number
    historyH: number
    pillInnerW: number
    pillInnerH: number
  },
): { anchorX: number; anchorY: number; pill: ArcPillRect } | null {
  const span = arcSpan(g)
  if (g.count <= 0 || span <= 0) return null
  const labelRadius = g.radius + g.width * 0.02
  const padX = dims.countW / 2
  const padY = dims.countH / 2
  const centerAngle = g.startAngle + span / 2 - 0.03

  // Prefer the midpoint. When the camera crops it, find the next visible part of the band.
  let anchorX: number | null = null
  let anchorY: number | null = null
  for (const fraction of labelOffsets) {
    const angle = centerAngle + span * fraction
    const x = g.cx + Math.cos(angle) * labelRadius
    const y = g.cy + Math.sin(angle) * labelRadius
    if (x < bounds.left + padX || x > bounds.right - padX || y < bounds.top + padY || y > bounds.bottom - padY) continue
    anchorX = x
    anchorY = y
    break
  }
  if (anchorX === null || anchorY === null) return null

  const pillPadX = dims.historyW / 2
  const pillPadY = dims.historyH / 2
  const px = clamp(anchorX, bounds.left + pillPadX, bounds.right - pillPadX)
  const py = clamp(anchorY, bounds.top + pillPadY, bounds.bottom - pillPadY)
  return {
    anchorX,
    anchorY,
    pill: {
      cx: px,
      cy: py,
      width: dims.pillInnerW,
      height: dims.pillInnerH,
    },
  }
}

export function getDebrisArcPillRect(ctx: CanvasRenderingContext2D): ArcPillRect | null {
  return pillRectCache.get(ctx) ?? null
}

function drawArcLabels(ctx: CanvasRenderingContext2D, g: ArcGeometry, _span: number, light: boolean) {
  const labels = labelsFor(ctx, g.count, light)
  if (!labels) {
    pillRectCache.delete(ctx)
    return
  }
  const { countLabel, countW, countH, historyLabel, historyW, historyH } = labels
  const transform = ctx.getTransform()
  const bounds: ArcViewportBounds = {
    left: -transform.e / transform.a,
    top: -transform.f / transform.d,
    right: (ctx.canvas.width - transform.e) / transform.a,
    bottom: (ctx.canvas.height - transform.f) / transform.d,
  }
  const placement = computeArcPillPlacement(g, bounds, labels)
  if (!placement) {
    pillRectCache.delete(ctx)
    return
  }
  const { anchorX, anchorY, pill } = placement
  const padX = countW / 2
  const padY = countH / 2

  // Smooth cross-fade: resting numeric count unfolds into the interactive hover pill in place.
  const restAlpha = 1 - g.hover
  if (restAlpha > 0.01) {
    ctx.globalAlpha = restAlpha
    ctx.drawImage(countLabel, anchorX - padX, anchorY - padY, countW, countH)
  }

  if (g.hover > 0.01) {
    pillRectCache.set(ctx, pill)
    const pillPadX = historyW / 2
    const pillPadY = historyH / 2
    const scaleAnim = 0.94 + 0.06 * g.hover
    ctx.save()
    ctx.translate(pill.cx, pill.cy)
    ctx.scale(scaleAnim, scaleAnim)
    ctx.globalAlpha = g.hover
    ctx.drawImage(historyLabel, -pillPadX, -pillPadY, historyW, historyH)
    ctx.restore()
  } else {
    pillRectCache.delete(ctx)
  }
}

export function drawDebrisArc(ctx: CanvasRenderingContext2D, g: ArcGeometry, time: number): void {
  const span = arcSpan(g)
  if (g.count <= 0 || span <= 0) {
    pillRectCache.delete(ctx)
    return
  }
  const light = document.documentElement.dataset.mode === 'light'
  const { tier, cfg, layers } = texturesFor(ctx, g, span, light)
  if (!layers) return

  const theme = light ? THEME_CONFIG.light : THEME_CONFIG.dark
  const baseOpacity = lerp(theme.baseAlpha[0], theme.baseAlpha[1], g.hover)
  const flowOpacity = lerp(theme.flowAlpha[0], theme.flowAlpha[1], g.hover)
  const bloomOpacity = lerp(theme.bloomAlpha[0], theme.bloomAlpha[1], g.hover)
  const rimOpacity = lerp(theme.rimAlpha[0], theme.rimAlpha[1], g.hover)

  const halfSpan = span / 2
  const centerAngle = g.startAngle + halfSpan
  const slowDrift = Math.sin(time * 0.16) * 0.012
  const flowDrift = Math.sin(time * 0.22 + 0.8) * 0.018
  const rimBreath = 0.90 + 0.10 * Math.sin(time * 0.52 + 0.4)

  ctx.save()
  ctx.translate(g.cx, g.cy)
  ctx.rotate(centerAngle)

  // Baked volumetric nebula layers
  ctx.save()
  ctx.scale(1 / TEXTURE_SCALE, 1 / TEXTURE_SCALE)

  // Layer 1 + 2 + 4: Outer Halo + Sculpted Dust Body + Inner Dark Dust Absorption Wall
  ctx.save()
  ctx.rotate(slowDrift * 0.45)
  ctx.globalCompositeOperation = 'source-over'
  ctx.globalAlpha = baseOpacity
  ctx.drawImage(layers.baseC, -cfg.ox, -cfg.oy)
  ctx.restore()

  // Layer 3 + 6a: Shear Filaments + Stardust Knots
  ctx.save()
  ctx.rotate(flowDrift)
  ctx.globalCompositeOperation = light ? 'source-over' : 'screen'
  ctx.globalAlpha = flowOpacity
  ctx.drawImage(layers.flowC, -cfg.ox, -cfg.oy)
  ctx.restore()

  // Dark-mode luminous parallax bloom for glowing knots & filaments
  if (!light && bloomOpacity > 0.01) {
    ctx.save()
    ctx.rotate(-slowDrift * 0.65)
    ctx.globalCompositeOperation = 'lighter'
    ctx.globalAlpha = bloomOpacity
    ctx.drawImage(layers.flowC, -cfg.ox, -cfg.oy)
    ctx.restore()
  }

  // Layer 5: Star-Lit Illuminated Inner Edge
  ctx.save()
  ctx.rotate(slowDrift * 0.25)
  ctx.globalCompositeOperation = light ? 'source-over' : 'screen'
  ctx.globalAlpha = Math.min(1, rimOpacity * rimBreath)
  ctx.drawImage(layers.rimC, -cfg.ox, -cfg.oy)
  if (!light && g.hover > 0.01) {
    ctx.globalCompositeOperation = 'lighter'
    ctx.globalAlpha = g.hover * 0.36 * rimBreath
    ctx.drawImage(layers.rimC, -cfg.ox, -cfg.oy)
  }
  ctx.restore()

  ctx.restore()

  // Hover inner-edge contour shimmer
  drawHoverRimContour(ctx, g, halfSpan, light)

  // Layer 6b: Live crisp drifting dust grains & glimmering embers
  drawLiveParticles(ctx, particlesFor(tier), g, halfSpan, time, light)

  ctx.restore()

  // Layer 7: High-legibility count & hover interactive pill
  ctx.save()
  drawArcLabels(ctx, g, span, light)
  ctx.restore()
}

export function hitDebrisArcPill(x: number, y: number, pill?: ArcPillRect | null): boolean {
  if (!pill || pill.width <= 0 || pill.height <= 0) return false
  const halfW = pill.width / 2
  const halfH = pill.height / 2
  const dx = Math.abs(x - pill.cx)
  const dy = Math.abs(y - pill.cy)
  if (dx > halfW || dy > halfH) return false
  const r = Math.min(halfW, halfH)
  const innerX = halfW - r
  if (dx <= innerX) return true
  const cx = dx - innerX
  return cx * cx + dy * dy <= r * r
}

export function hitDebrisArc(x: number, y: number, g: ArcGeometry, pill?: ArcPillRect | null): boolean {
  if (g.count <= 0) return false
  if (pill && hitDebrisArcPill(x, y, pill)) return true
  const dx = x - g.cx
  const dy = y - g.cy
  if (Math.abs(Math.hypot(dx, dy) - g.radius) > g.width * 0.52 + 8) return false
  const angle = ((Math.atan2(dy, dx) - g.startAngle) % TAU + TAU) % TAU
  const span = arcSpan(g)
  return span > 0 && (angle <= span + 1e-9 || TAU - angle <= 1e-9)
}
