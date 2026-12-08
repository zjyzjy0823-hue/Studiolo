<script setup lang="ts">
import { computed, ref } from 'vue'
import OpusIcon from '../ui/OpusIcon.vue'
import type { OpusIconName } from '../chat/providerMeta'

export type CanvasNodeRole = 'source' | 'agent' | 'planner' | 'draft' | 'merge'
export type CanvasNodeStatus = 'done' | 'running' | 'accepted' | 'worktree_ready' | 'failed' | 'unknown' | 'draft'

export interface CanvasNode {
  id: string
  role: CanvasNodeRole
  label: string
  shortLabel: string
  subtitle?: string
  provider?: string
  status: CanvasNodeStatus
  x: number
  y: number
  from: string[]
}

const props = defineProps<{
  nodes: CanvasNode[]
  selectedId: string
}>()

const emit = defineEmits<{
  select: [nodeId: string]
}>()

const zoom = ref(1)
const panX = ref(0)
const panY = ref(0)
const dragging = ref(false)
let dragStartX = 0
let dragStartY = 0
let dragBaseX = 0
let dragBaseY = 0

const boardMetrics = computed(() => {
  if (!props.nodes.length) return { width: 640, height: 240, offsetX: 0, offsetY: 0 }
  let minX = Infinity
  let maxX = -Infinity
  let minY = Infinity
  let maxY = -Infinity
  for (const n of props.nodes) {
    const hw = halfWidth(n)
    minX = Math.min(minX, n.x - hw)
    maxX = Math.max(maxX, n.x + hw + 20)
    minY = Math.min(minY, n.y - 34)
    maxY = Math.max(maxY, n.y + 52)
  }
  const padX = 56
  const padY = 28
  const width = Math.max(460, Math.ceil(maxX - minX + padX * 2))
  const height = Math.max(220, Math.ceil(maxY - minY + padY * 2))
  return {
    width,
    height,
    offsetX: padX - minX,
    offsetY: padY - minY,
  }
})

const positionedNodes = computed(() =>
  props.nodes.map(n => ({
    ...n,
    px: n.x + boardMetrics.value.offsetX,
    py: n.y + boardMetrics.value.offsetY,
  })),
)

function halfWidth(node: CanvasNode) {
  if (node.role === 'source') return 73
  if (node.role === 'merge') return 25
  if (node.role === 'agent') return 26
  return 23
}

const edges = computed(() => {
  const byId = new Map(positionedNodes.value.map(n => [n.id, n]))
  const list: {
    key: string
    d: string
    active: boolean
    running: boolean
    draft: boolean
  }[] = []
  for (const target of positionedNodes.value) {
    for (const srcId of target.from) {
      const src = byId.get(srcId)
      if (!src) continue
      const x1 = src.px + halfWidth(src)
      const y1 = src.py
      const x2 = target.px - halfWidth(target)
      const y2 = target.py
      const dx = Math.max(42, (x2 - x1) * 0.48)
      const d = `M ${x1} ${y1} C ${x1 + dx} ${y1}, ${x2 - dx} ${y2}, ${x2} ${y2}`
      const active = target.id === props.selectedId || src.id === props.selectedId
      const running = target.status === 'running' || target.status === 'accepted' || target.status === 'worktree_ready'
      const draft = target.status === 'draft'
      list.push({ key: `${src.id}->${target.id}`, d, active, running, draft })
    }
  }
  return list
})

function providerIconName(provider?: string): OpusIconName {
  switch ((provider || '').toLowerCase()) {
    case 'opencode': return 'opencode'
    case 'codex': return 'codex'
    case 'antigravity': return 'antigravity'
    case 'openclaw': return 'claw'
    case 'dsh':
    case 'claude': return 'claude'
    case 'hermes': return 'hermes'
    default: return 'sparkle'
  }
}

function isHermes(provider?: string) {
  return (provider || '').toLowerCase() === 'hermes'
}

function isOpencode(provider?: string) {
  return (provider || '').toLowerCase() === 'opencode'
}

function ringKind(status: CanvasNodeStatus): 'ok' | 'run' | 'warn' | 'fail' | 'draft' {
  if (status === 'done') return 'ok'
  if (status === 'running' || status === 'accepted' || status === 'worktree_ready') return 'run'
  if (status === 'failed') return 'fail'
  if (status === 'unknown') return 'warn'
  return 'draft'
}

function onPointerDown(e: PointerEvent) {
  if ((e.target as Element | null)?.closest('.dag-node, .zoom-hud')) return
  dragging.value = true
  dragStartX = e.clientX
  dragStartY = e.clientY
  dragBaseX = panX.value
  dragBaseY = panY.value
  ;(e.currentTarget as HTMLElement).setPointerCapture(e.pointerId)
}

function onPointerMove(e: PointerEvent) {
  if (!dragging.value) return
  panX.value = dragBaseX + (e.clientX - dragStartX)
  panY.value = dragBaseY + (e.clientY - dragStartY)
}

function onPointerUp() {
  dragging.value = false
}

function onWheel(e: WheelEvent) {
  e.preventDefault()
  const delta = e.deltaY < 0 ? 0.08 : -0.08
  zoom.value = Math.min(1.65, Math.max(0.55, Number((zoom.value + delta).toFixed(2))))
}

function zoomStep(delta: number) {
  zoom.value = Math.min(1.65, Math.max(0.55, Number((zoom.value + delta).toFixed(2))))
}

function resetView() {
  zoom.value = 1
  panX.value = 0
  panY.value = 0
}
</script>

<template>
  <section
    class="canvas-stage"
    :class="{ 'is-dragging': dragging }"
    aria-label="多 Agent 行动画布"
    @pointerdown="onPointerDown"
    @pointermove="onPointerMove"
    @pointerup="onPointerUp"
    @pointercancel="onPointerUp"
    @wheel="onWheel"
  >
    <div
      class="canvas-viewport"
      :style="{ transform: `translate(${panX}px, ${panY}px) scale(${zoom})` }"
    >
      <div
        class="dag-board"
        :style="{ width: `${boardMetrics.width}px`, height: `${boardMetrics.height}px` }"
      >
        <svg class="dag-edges" :viewBox="`0 0 ${boardMetrics.width} ${boardMetrics.height}`" fill="none" aria-hidden="true">
          <g v-for="edge in edges" :key="edge.key">
            <path
              :d="edge.d"
              class="edge-base"
              :class="{
                'is-active': edge.active,
                'is-draft': edge.draft,
                'is-running': edge.running,
              }"
            />
            <path
              v-if="edge.running"
              :d="edge.d"
              class="edge-flow"
            />
          </g>
        </svg>

        <template v-for="node in positionedNodes" :key="node.id">
          <!-- 类型 1：来源 / 基线矩形双色卡（CARTO 风格左色条 + 白底） -->
          <button
            v-if="node.role === 'source'"
            type="button"
            class="dag-node kind-source"
            :class="{ 'is-selected': node.id === selectedId }"
            :style="{ left: `${node.px}px`, top: `${node.py}px` }"
            :aria-label="node.label"
            :data-graph-node="node.id.startsWith('graph:') ? node.id.slice(6) : undefined"
            :aria-pressed="node.id === selectedId"
            @click="emit('select', node.id)"
          >
            <span class="src-stripe" aria-hidden="true">
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
                <circle cx="12" cy="12" r="4" /><path d="M12 3v5M12 16v5" />
              </svg>
            </span>
            <span class="src-copy">
              <b>{{ node.shortLabel }}</b>
              <span v-if="node.subtitle">{{ node.subtitle }}</span>
            </span>
          </button>

          <!-- 类型 2：Agent 执行节点（圆形真实 Agent 头像 + 外置微状态环 + 下方短标签） -->
          <button
            v-else-if="node.role === 'agent'"
            type="button"
            class="dag-node kind-avatar"
            :class="[`st-${node.status}`, { 'is-selected': node.id === selectedId }]"
            :style="{ left: `${node.px}px`, top: `${node.py}px` }"
            :aria-label="node.label"
            :data-graph-node="node.id.startsWith('graph:') ? node.id.slice(6) : undefined"
            :aria-pressed="node.id === selectedId"
            @click="emit('select', node.id)"
          >
            <span class="av-wrap">
              <span
                class="av-circle"
                :class="{
                  'av-hermes': isHermes(node.provider),
                  'av-opencode': isOpencode(node.provider),
                }"
              >
                <img v-if="isHermes(node.provider)" src="/hermes-agent.png" alt="Hermes" class="av-img" />
                <OpusIcon v-else :name="providerIconName(node.provider)" class="av-icon" />
              </span>

              <span class="tile-status-ring" :class="ringKind(node.status)" aria-hidden="true">
                <svg v-if="ringKind(node.status) === 'ok'" viewBox="0 0 16 16" fill="none">
                  <circle cx="8" cy="8" r="6.4" stroke="currentColor" stroke-width="1.5" />
                  <path d="M5.2 8.2 7.1 10.1 10.9 6.1" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" />
                </svg>
                <svg v-else-if="ringKind(node.status) === 'run'" viewBox="0 0 16 16" fill="none">
                  <circle cx="8" cy="8" r="6.2" stroke="currentColor" stroke-opacity="0.24" stroke-width="1.7" />
                  <path d="M8 1.8A6.2 6.2 0 0 1 14.2 8" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" />
                </svg>
                <svg v-else-if="ringKind(node.status) === 'fail'" viewBox="0 0 16 16" fill="none">
                  <circle cx="8" cy="8" r="6.4" stroke="currentColor" stroke-width="1.5" />
                  <path d="M5.7 5.7 10.3 10.3M10.3 5.7 5.7 10.3" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" />
                </svg>
                <svg v-else-if="ringKind(node.status) === 'warn'" viewBox="0 0 16 16" fill="none">
                  <circle cx="8" cy="8" r="6.4" stroke="currentColor" stroke-width="1.5" />
                  <path d="M8 5v3.4M8 10.8h.01" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" />
                </svg>
                <svg v-else viewBox="0 0 16 16" fill="none">
                  <circle cx="8" cy="8" r="6.1" stroke="currentColor" stroke-width="1.35" stroke-dasharray="2.4 2.4" />
                </svg>
              </span>
            </span>

            <span class="tile-label">{{ node.shortLabel }}</span>
          </button>

          <!-- 类型 3：结构节点（Planner / Draft / Merge 精致方形图标砖） -->
          <button
            v-else
            type="button"
            class="dag-node kind-tile"
            :class="[`role-${node.role}`, `st-${node.status}`, { 'is-selected': node.id === selectedId }]"
            :style="{ left: `${node.px}px`, top: `${node.py}px` }"
            :aria-label="node.label"
            :data-graph-node="node.id.startsWith('graph:') ? node.id.slice(6) : undefined"
            :aria-pressed="node.id === selectedId"
            @click="emit('select', node.id)"
          >
            <span class="tile-box">
              <span v-if="node.role === 'planner'" class="tile-glyph glyph-hermes">
                <img src="/hermes-agent.png" alt="Hermes" class="tile-hermes-img" />
              </span>
              <span v-else-if="node.role === 'draft'" class="tile-glyph glyph-draft">
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round">
                  <path d="M12 5v14M5 12h14" />
                </svg>
              </span>
              <span v-else class="tile-glyph glyph-merge">
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
                  <circle cx="6" cy="6" r="2.5" /><circle cx="6" cy="18" r="2.5" /><circle cx="18" cy="12" r="2.5" />
                  <path d="M8.5 6h2.2a3.3 3.3 0 0 1 3.3 3.3V12m-5.5 6h2.2a3.3 3.3 0 0 0 3.3-3.3V12h1.5" />
                </svg>
              </span>

              <span class="tile-status-ring" :class="ringKind(node.status)" aria-hidden="true">
                <svg v-if="ringKind(node.status) === 'ok'" viewBox="0 0 16 16" fill="none">
                  <circle cx="8" cy="8" r="6.4" stroke="currentColor" stroke-width="1.5" />
                  <path d="M5.2 8.2 7.1 10.1 10.9 6.1" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" />
                </svg>
                <svg v-else-if="ringKind(node.status) === 'run'" viewBox="0 0 16 16" fill="none">
                  <circle cx="8" cy="8" r="6.2" stroke="currentColor" stroke-opacity="0.24" stroke-width="1.7" />
                  <path d="M8 1.8A6.2 6.2 0 0 1 14.2 8" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" />
                </svg>
                <svg v-else viewBox="0 0 16 16" fill="none">
                  <circle cx="8" cy="8" r="6.1" stroke="currentColor" stroke-width="1.35" stroke-dasharray="2.4 2.4" />
                </svg>
              </span>
            </span>
            <span class="tile-label">{{ node.shortLabel }}</span>
          </button>
        </template>
      </div>
    </div>

    <!-- 右下角缩放浮控条 -->
    <div class="zoom-hud" role="group" aria-label="画布缩放">
      <button type="button" aria-label="缩小" @click="zoomStep(-0.12)">−</button>
      <button type="button" class="num" aria-label="重置缩放" @click="resetView">{{ Math.round(zoom * 100) }}%</button>
      <button type="button" aria-label="放大" @click="zoomStep(0.12)">+</button>
    </div>
  </section>
</template>

<style scoped>
.canvas-stage {
  position: relative;
  overflow: hidden;
  border-bottom: 1px solid var(--line-strong);
  background-color: var(--surface-2);
  background-image: radial-gradient(color-mix(in srgb, var(--text) 13%, transparent) 1px, transparent 1px);
  background-size: 22px 22px;
  cursor: grab;
  user-select: none;
  min-height: 0;
}
.canvas-stage.is-dragging { cursor: grabbing; }

.canvas-viewport {
  position: absolute;
  inset: 0;
  display: grid;
  place-items: center;
  transform-origin: center center;
  transition: transform 90ms linear;
}
.canvas-stage.is-dragging .canvas-viewport { transition: none; }

.dag-board { position: relative; flex: none; }
.dag-edges { position: absolute; inset: 0; width: 100%; height: 100%; pointer-events: none; overflow: visible; }

.edge-base {
  stroke: color-mix(in srgb, var(--text) 28%, transparent);
  stroke-width: 1.5;
  transition: stroke 160ms, stroke-width 160ms;
}
.edge-base.is-draft {
  stroke: color-mix(in srgb, var(--text) 22%, transparent);
  stroke-dasharray: 4 4;
}
.edge-base.is-active {
  stroke: var(--accent);
  stroke-width: 2;
}
.edge-flow {
  stroke: var(--accent);
  stroke-width: 2;
  stroke-dasharray: 5 7;
  animation: dashFlow 1.5s linear infinite;
}
@keyframes dashFlow { to { stroke-dashoffset: -24; } }
@keyframes spinSlow { to { rotate: 360deg; } }

.dag-node {
  position: absolute;
  transform: translate(-50%, -50%);
  cursor: pointer;
  background: none;
  border: 0;
  padding: 0;
  transition: transform 180ms var(--ease-spring);
}
.dag-node:hover { transform: translate(-50%, calc(-50% - 2px)); }
.dag-node:active { transform: translate(-50%, -50%) scale(.97); }

/* 类型 1：来源矩形双色卡 */
.dag-node.kind-source {
  width: 146px;
  height: 44px;
  border-radius: 7px;
  background: var(--solid);
  border: 1px solid var(--line-strong);
  box-shadow: 0 2px 6px rgba(18, 20, 32, .06);
  display: grid;
  grid-template-columns: 36px minmax(0, 1fr);
  overflow: hidden;
  text-align: left;
  transition: transform 180ms var(--ease-spring), border-color 160ms, box-shadow 180ms;
}
.dag-node.kind-source:hover { border-color: var(--accent-line); box-shadow: 0 6px 16px -6px rgba(18, 20, 32, .16); }
.dag-node.kind-source.is-selected {
  border-color: var(--accent);
  box-shadow: 0 0 0 3px var(--accent-soft), 0 6px 16px -6px var(--accent-line);
}
.src-stripe {
  background: #1b4db1;
  color: #fff;
  display: grid;
  place-items: center;
}
:global([data-mode="dark"]) .src-stripe { background: #325ec8; }
.src-stripe svg { width: 17px; height: 17px; }
.src-copy {
  padding: 0 9px;
  display: flex;
  flex-direction: column;
  justify-content: center;
  gap: 1px;
  min-width: 0;
}
.src-copy b {
  font-size: calc(12px * var(--fs));
  font-weight: 650;
  color: var(--text);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.src-copy span {
  font-size: calc(10px * var(--fs));
  color: var(--text-3);
  font-family: var(--font-mono);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

/* 类型 2：圆形真实 Agent 头像节点 */
.dag-node.kind-avatar {
  display: flex;
  flex-direction: column;
  align-items: center;
}
.av-wrap {
  position: relative;
  width: 50px;
  height: 50px;
  display: block;
}
.av-circle {
  width: 50px;
  height: 50px;
  border-radius: 50%;
  background: var(--solid);
  border: 2px solid var(--solid);
  box-shadow: 0 0 0 1px var(--line-strong), 0 4px 12px -4px rgba(18, 20, 32, .14);
  display: grid;
  place-items: center;
  overflow: hidden;
  transition: box-shadow 180ms, border-color 180ms;
}
.av-circle.av-opencode {
  background: #141416;
  color: #f3f4f8;
}
.av-circle.av-hermes {
  background: var(--solid);
}
.av-img {
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
}
.av-icon {
  width: 24px;
  height: 24px;
}
.dag-node.kind-avatar:hover .av-circle {
  box-shadow: 0 0 0 1.5px var(--accent-line), 0 8px 18px -6px rgba(18, 20, 32, .22);
}
.dag-node.kind-avatar.st-running .av-circle,
.dag-node.kind-avatar.st-accepted .av-circle,
.dag-node.kind-avatar.st-worktree_ready .av-circle {
  box-shadow: 0 0 0 2px var(--accent-line), 0 6px 16px -4px var(--accent-soft);
}
.dag-node.kind-avatar.st-failed .av-circle {
  box-shadow: 0 0 0 2px color-mix(in srgb, var(--danger) 55%, transparent);
}
.dag-node.kind-avatar.is-selected .av-circle {
  box-shadow: 0 0 0 2.5px var(--accent), 0 0 0 5.5px var(--accent-soft);
}
.dag-node.kind-avatar.is-selected .tile-label {
  color: var(--accent);
  font-weight: 650;
  background: var(--accent-soft);
}

/* 类型 3：方形结构节点（Planner / Draft / Merge） */
.dag-node.kind-tile {
  display: flex;
  flex-direction: column;
  align-items: center;
}
.tile-box {
  position: relative;
  width: 46px;
  height: 46px;
  border-radius: 9px;
  background: var(--solid);
  border: 1px solid var(--line-strong);
  box-shadow: 0 2px 7px rgba(18, 20, 32, .06);
  display: grid;
  place-items: center;
  transition: border-color 160ms, box-shadow 180ms, background-color 160ms;
}
.dag-node.role-merge .tile-box { width: 50px; height: 50px; border-radius: 10px; }
.dag-node.st-draft .tile-box {
  background: color-mix(in srgb, var(--surface-2) 78%, transparent);
  border: 1.4px dashed var(--line-strong);
  box-shadow: none;
}
.dag-node.kind-tile:hover .tile-box {
  border-color: color-mix(in srgb, var(--text) 28%, transparent);
  box-shadow: 0 6px 16px -5px rgba(18, 20, 32, .14);
}
.dag-node.kind-tile.is-selected .tile-box {
  border-color: var(--accent);
  border-style: solid;
  background: var(--solid);
  box-shadow: 0 0 0 3px var(--accent-soft), 0 8px 20px -8px var(--accent-line);
}
.dag-node.kind-tile.is-selected .tile-label {
  color: var(--accent);
  font-weight: 650;
  background: var(--accent-soft);
}

.tile-glyph {
  width: 30px;
  height: 30px;
  border-radius: 7px;
  display: grid;
  place-items: center;
  overflow: hidden;
}
.tile-glyph svg { width: 17px; height: 17px; }
.tile-hermes-img { width: 100%; height: 100%; object-fit: cover; display: block; }
.glyph-draft { color: var(--text-2); background: var(--surface-3); }
.glyph-merge { color: var(--accent); background: var(--accent-soft); }

/* 下方短标题 */
.tile-label {
  position: absolute;
  top: calc(100% + 7px);
  left: 50%;
  transform: translateX(-50%);
  font-size: calc(11px * var(--fs));
  font-weight: 560;
  color: var(--text-2);
  white-space: nowrap;
  max-width: 116px;
  overflow: hidden;
  text-overflow: ellipsis;
  padding: 1px 6px;
  border-radius: 4px;
  background: color-mix(in srgb, var(--surface-2) 86%, transparent);
}

/* 右下角外置微状态圆环 */
.tile-status-ring {
  position: absolute;
  right: -13px;
  bottom: -2px;
  width: 15px;
  height: 15px;
  border-radius: 50%;
  background: var(--solid);
  display: grid;
  place-items: center;
  box-shadow: 0 1px 3px rgba(0, 0, 0, .10);
}
.dag-node.kind-avatar .tile-status-ring { right: -4px; bottom: -1px; }
.tile-status-ring svg { width: 14px; height: 14px; }
.tile-status-ring.ok { color: var(--ok); }
.tile-status-ring.run { color: var(--accent); }
.tile-status-ring.run svg { animation: spinSlow 1.3s linear infinite; }
.tile-status-ring.warn { color: var(--warn); }
.tile-status-ring.fail { color: var(--danger); }
.tile-status-ring.draft { color: var(--text-3); background: transparent; box-shadow: none; }

/* 缩放浮控条 */
.zoom-hud {
  position: absolute;
  right: 14px;
  bottom: 12px;
  z-index: 15;
  display: inline-flex;
  align-items: center;
  gap: 2px;
  padding: 3px;
  border-radius: var(--r-sm);
  background: var(--solid);
  box-shadow: var(--shadow-1);
}
.zoom-hud button {
  height: 24px;
  min-width: 24px;
  padding: 0 6px;
  border-radius: 5px;
  font-size: calc(11.5px * var(--fs));
  font-weight: 600;
  color: var(--text-2);
  display: inline-grid;
  place-items: center;
  cursor: pointer;
}
.zoom-hud button:hover { background: var(--surface-3); color: var(--text); }
.num { font-variant-numeric: tabular-nums; }
</style>
