<script setup lang="ts">
import { computed, ref } from 'vue'
import type { AgentNode } from '../../types/fleet'
import type { DevCheckout, DevWorkspace, WorkspaceSession, WorkspaceSessionRead } from '../../services/devWorkspaces'
import { checkoutEvidence } from '../../services/devWorkspacePresentation'
import type { CanvasNode } from './DevWorkspaceAgentCanvas.vue'

const props = defineProps<{
  workspace: DevWorkspace
  selectedNode: CanvasNode | null
  selectedSession: WorkspaceSession | null
  sessionRead: WorkspaceSessionRead | null
  activeRunStatus?: {
    id: string
    model: string
    message: string
    code?: string
    accepted: boolean
    started: boolean
    receiptReady: boolean
    failed: boolean
    unknown: boolean
  } | null
  checkouts: DevCheckout[]
  checkoutLoading: boolean
  checkoutError: string
  nodes: AgentNode[]
}>()

const emit = defineEmits<{
  refreshCheckouts: []
  action: [message: string]
}>()

const copiedPath = ref(false)
let copyTimer: ReturnType<typeof setTimeout> | undefined

const matchedCheckout = computed<DevCheckout | null>(() => {
  if (props.selectedSession) {
    const byId = props.checkouts.find(
      c => c.id === props.selectedSession!.checkoutId || c.dispatchId === props.selectedSession!.dispatchId,
    )
    if (byId) return byId
  }
  return props.checkouts.find(c => c.isCurrent && c.workspaceGeneration === props.workspace.generation)
    ?? props.checkouts[0]
    ?? null
})

const evidence = computed(() =>
  matchedCheckout.value ? checkoutEvidence(matchedCheckout.value, props.workspace) : null,
)

const targetNodeInfo = computed(() => {
  const id = props.selectedSession?.nodeId ?? matchedCheckout.value?.nodeId ?? props.workspace.desiredNodeId
  const found = props.nodes.find(n => n.id === id)
  return {
    id,
    name: found?.name ?? '节点已移除或不可见',
    online: found?.status === 'online',
  }
})

// 严格区分：已接单 / 已执行 / 已收到回执，绝不混为一谈
const stageStates = computed(() => {
  const node = props.selectedNode
  if (!node || node.role === 'source' || node.role === 'draft' || node.role === 'planner') {
    return {
      accepted: { cls: '', sub: '尚未向 Core 提交派工' },
      executed: { cls: '', sub: '等待确认节点运行回执' },
      receipt: { cls: '', sub: matchedCheckout.value ? '工作区已有历史工作树回执' : '尚无实体工作树回执' },
    }
  }
  if (props.activeRunStatus) {
    const r = props.activeRunStatus
    return {
      accepted: { cls: r.accepted ? 'done' : '', sub: r.accepted ? 'Core 已登记本次派工' : '等待 Core 登记' },
      executed: {
        cls: r.failed ? 'fail' : r.unknown ? 'warn' : r.started ? (r.receiptReady ? 'done' : 'active') : '',
        sub: r.message,
      },
      receipt: {
        cls: r.receiptReady ? (r.failed ? 'fail' : 'done') : (matchedCheckout.value?.state === 'ready' ? 'active' : ''),
        sub: matchedCheckout.value ? (evidence.value?.label ?? '已收到工作树回执') : '尚未收到最终工作树回执',
      },
    }
  }
  const s = props.selectedSession
  const st = (s?.dispatchStatus || '').toLowerCase()
  const finished = ['succeeded', 'completed'].includes(st)
  const failed = ['failed', 'canceled', 'skipped', 'error'].includes(st)
  const running = ['running', 'started', 'dispatched'].includes(st)
  return {
    accepted: { cls: s ? 'done' : '', sub: s ? `尝试 #${s.attempt} · Core 已登记` : '未登记' },
    executed: {
      cls: finished ? 'done' : failed ? 'fail' : running ? 'active' : 'warn',
      sub: finished ? 'Core 已收到完成回报' : failed ? `状态：${s?.dispatchStatus}` : running ? '已派发至目标节点' : '状态待核对',
    },
    receipt: {
      cls: matchedCheckout.value?.state === 'ready' ? 'done' : matchedCheckout.value?.state === 'blocked' || matchedCheckout.value?.state === 'missing' ? 'fail' : '',
      sub: matchedCheckout.value ? (evidence.value?.label ?? '已收到工作树回执') : '未回报工作树目录',
    },
  }
})

const shaMatchesPin = computed(() => {
  if (!matchedCheckout.value?.baseSha || !props.workspace.desiredBaseSha) return null
  return matchedCheckout.value.baseSha.toLowerCase() === props.workspace.desiredBaseSha.toLowerCase()
})

function shortSha(sha: string | null | undefined) {
  return sha ? sha.slice(0, 7) : '未回报'
}

function displayTime(value: string | null | undefined) {
  if (!value) return '—'
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? '未知时间' : date.toLocaleString('zh-CN', { hour12: false })
}

async function copyText(text: string) {
  try {
    await navigator.clipboard.writeText(text)
  } catch {
    // 忽略无权限环境
  }
  copiedPath.value = true
  if (copyTimer) clearTimeout(copyTimer)
  copyTimer = setTimeout(() => { copiedPath.value = false }, 1600)
  emit('action', '已复制工作树路径')
}
</script>

<template>
  <aside class="pane-props" aria-label="节点属性与工作树回执">
    <!-- 1. 三阶段真实执行状态轨 -->
    <section class="prop-sec">
      <div class="prop-sec-h">
        <span>执行回执阶段</span>
      </div>
      <div class="v-steps">
        <div class="v-step" :class="stageStates.accepted.cls">
          <span class="v-dot" />
          <div class="v-copy">
            <b>已接单</b>
            <span>{{ stageStates.accepted.sub }}</span>
          </div>
        </div>
        <div class="v-step" :class="stageStates.executed.cls">
          <span class="v-dot" />
          <div class="v-copy">
            <b>已执行</b>
            <span>{{ stageStates.executed.sub }}</span>
          </div>
        </div>
        <div class="v-step" :class="stageStates.receipt.cls">
          <span class="v-dot" />
          <div class="v-copy">
            <b>已收到回执</b>
            <span>{{ stageStates.receipt.sub }}</span>
          </div>
        </div>
      </div>
    </section>

    <!-- 2. 执行上下文 -->
    <section class="prop-sec">
      <div class="prop-sec-h"><span>执行上下文</span></div>
      <dl class="prop-kv">
        <div class="row">
          <dt>宿主节点</dt>
          <dd>
            <span class="dot-status" :class="{ online: targetNodeInfo.online }" />
            <span>{{ targetNodeInfo.name }}</span>
          </dd>
        </div>
        <div class="row">
          <dt>工作区代数</dt>
          <dd class="mono num">第 {{ selectedSession?.workspaceGeneration ?? workspace.generation }} 代</dd>
        </div>
        <div v-if="selectedSession?.provider || activeRunStatus" class="row">
          <dt>Agent 提供方</dt>
          <dd>{{ selectedSession?.provider || 'opencode' }}</dd>
        </div>
        <div v-if="activeRunStatus?.model" class="row">
          <dt>模型</dt>
          <dd class="mono">{{ activeRunStatus.model }}</dd>
        </div>
      </dl>
    </section>

    <!-- 3. 实际工作树回执 -->
    <section class="prop-sec">
      <div class="prop-sec-h">
        <span>工作树回执</span>
        <button
          type="button"
          class="mini-icon-btn"
          :disabled="checkoutLoading"
          aria-label="刷新工作树回执"
          title="刷新回执"
          @click="emit('refreshCheckouts')"
        >
          <svg class="ic" viewBox="0 0 24 24" aria-hidden="true">
            <path d="M20.5 12a8.5 8.5 0 1 1-2.5-6" /><path d="M20.5 4v5h-5" />
          </svg>
        </button>
      </div>

      <p v-if="checkoutError" class="prop-err" role="alert">{{ checkoutError }}</p>
      <p v-else-if="checkoutLoading && !checkouts.length" class="prop-muted" role="status">正在加载回执…</p>
      <p v-else-if="!matchedCheckout" class="prop-muted">尚未收到实体工作树回执。</p>

      <dl v-else class="prop-kv">
        <div class="row">
          <dt>状态</dt>
          <dd>
            <span>{{ evidence?.label }}</span>
            <span class="chip" :class="{ current: evidence?.current }">
              G{{ matchedCheckout.workspaceGeneration }} · {{ evidence?.current ? '当前代' : '历史' }}
            </span>
          </dd>
        </div>
        <div class="row">
          <dt>实际基线 / HEAD</dt>
          <dd>
            <code class="mono">{{ shortSha(matchedCheckout.baseSha) }}</code>
            <span v-if="matchedCheckout.headSha" class="faint">→</span>
            <code v-if="matchedCheckout.headSha" class="mono">{{ shortSha(matchedCheckout.headSha) }}</code>
            <span v-if="shaMatchesPin === true" class="chip ok">与基线一致</span>
            <span v-else-if="shaMatchesPin === false" class="chip warn">基线不一致</span>
          </dd>
        </div>
        <div class="row">
          <dt>工作树改动</dt>
          <dd>{{ evidence?.dirty }}</dd>
        </div>
        <div v-if="matchedCheckout.worktreePath" class="row">
          <dt>工作树目录</dt>
          <dd>
            <button type="button" class="path-copy mono" @click="copyText(matchedCheckout.worktreePath!)">
              <span>{{ matchedCheckout.worktreePath }}</span>
              <span class="copy-flag">{{ copiedPath ? '已复制' : '复制' }}</span>
            </button>
          </dd>
        </div>
        <div v-if="matchedCheckout.observedAt" class="row">
          <dt>观测时间</dt>
          <dd class="num">{{ displayTime(matchedCheckout.observedAt) }}</dd>
        </div>
      </dl>
    </section>

    <!-- 4. 会话凭据（可折叠） -->
    <section v-if="selectedSession" class="prop-sec">
      <details class="cred-details">
        <summary class="prop-sec-h"><span>会话凭据</span></summary>
        <dl class="prop-kv cred-kv">
          <div class="row"><dt>尝试 ID</dt><dd class="mono">{{ selectedSession.dispatchId }}</dd></div>
          <div class="row"><dt>工作树回执 ID</dt><dd class="mono">{{ selectedSession.checkoutId }}</dd></div>
          <div class="row"><dt>提供方会话 ID</dt><dd class="mono">{{ selectedSession.sessionId }}</dd></div>
          <div v-if="sessionRead?.epoch" class="row">
            <dt>节点日志游标</dt>
            <dd class="mono">{{ sessionRead.epoch }} / {{ sessionRead.lastSeq }}</dd>
          </div>
        </dl>
      </details>
    </section>
  </aside>
</template>

<style scoped>
.pane-props {
  overflow: auto;
  min-height: 0;
  padding: 16px 18px 28px;
  background: var(--surface-2);
  display: flex;
  flex-direction: column;
  gap: 16px;
}
.prop-sec {
  display: grid;
  gap: 9px;
  padding-bottom: 16px;
  border-bottom: 1px solid var(--line);
}
.prop-sec:last-child { border-bottom: 0; padding-bottom: 0; }
.prop-sec-h {
  display: flex;
  align-items: center;
  justify-content: space-between;
  font-size: 11px;
  font-weight: 660;
  color: var(--text-3);
  letter-spacing: .04em;
  text-transform: uppercase;
}
.ic {
  width: 13px;
  height: 13px;
  stroke: currentColor;
  fill: none;
  stroke-width: 1.8;
  stroke-linecap: round;
  stroke-linejoin: round;
}
.mini-icon-btn {
  width: 22px;
  height: 22px;
  border-radius: 5px;
  display: inline-grid;
  place-items: center;
  color: var(--text-3);
  cursor: pointer;
}
.mini-icon-btn:hover { background: var(--surface-3); color: var(--text); }

/* 竖向三阶段状态轨 */
.v-steps { display: grid; gap: 0; position: relative; }
.v-step {
  display: grid;
  grid-template-columns: 18px minmax(0, 1fr);
  gap: 9px;
  align-items: start;
  padding-bottom: 11px;
  position: relative;
}
.v-step:last-child { padding-bottom: 0; }
.v-step::before {
  content: "";
  position: absolute;
  left: 6.5px;
  top: 15px;
  bottom: 0;
  width: 1.5px;
  background: var(--line-strong);
}
.v-step:last-child::before { display: none; }
.v-dot {
  width: 14px;
  height: 14px;
  border-radius: 50%;
  margin-top: 2px;
  position: relative;
  z-index: 1;
  border: 2px solid var(--line-strong);
  background: var(--surface-2);
}
.v-step.done .v-dot { background: var(--ok); border-color: var(--ok); }
.v-step.done::before { background: var(--ok); }
.v-step.active .v-dot { background: var(--accent); border-color: var(--accent); box-shadow: 0 0 0 3px var(--accent-soft); }
.v-step.warn .v-dot { background: var(--warn); border-color: var(--warn); box-shadow: 0 0 0 3px var(--warn-soft); }
.v-step.fail .v-dot { background: var(--danger); border-color: var(--danger); box-shadow: 0 0 0 3px var(--danger-soft); }
.v-copy { display: grid; gap: 1px; }
.v-copy b { font-size: calc(12.5px * var(--fs)); font-weight: 600; color: var(--text); }
.v-copy span { font-size: calc(11.5px * var(--fs)); color: var(--text-3); line-height: 1.45; overflow-wrap: anywhere; }

.prop-kv { display: grid; gap: 9px; margin: 0; }
.prop-kv .row { display: grid; gap: 2px; }
.prop-kv dt { font-size: 11px; color: var(--text-3); }
.prop-kv dd {
  margin: 0;
  font-size: calc(12.5px * var(--fs));
  color: var(--text);
  overflow-wrap: anywhere;
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}
.mono { font-family: var(--font-mono); font-size: .88em; }
.num { font-variant-numeric: tabular-nums; }
.faint { color: var(--text-3); }
.prop-muted { margin: 0; font-size: calc(12px * var(--fs)); color: var(--text-3); line-height: 1.5; }
.prop-err { margin: 0; font-size: calc(12px * var(--fs)); color: var(--danger); line-height: 1.5; }

.dot-status { width: 7px; height: 7px; border-radius: 50%; background: var(--text-3); flex: none; }
.dot-status.online { background: var(--ok); box-shadow: 0 0 0 3px var(--ok-soft); }

.chip {
  display: inline-flex;
  align-items: center;
  height: 19px;
  padding: 0 6px;
  border-radius: 999px;
  font-size: 10.5px;
  font-weight: 580;
  background: var(--surface-3);
  color: var(--text-2);
}
.chip.current { background: var(--accent-soft); color: var(--accent); }
.chip.ok { background: var(--ok-soft); color: var(--ok); }
.chip.warn { background: var(--warn-soft); color: var(--warn); }

.path-copy {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  text-align: left;
  padding: 4px 7px;
  border-radius: 6px;
  background: var(--surface-3);
  color: var(--text-2);
  cursor: pointer;
  max-width: 100%;
  word-break: break-all;
}
.path-copy:hover { color: var(--accent); background: var(--accent-soft); }
.copy-flag { font-family: var(--font-sans); font-size: 10.5px; color: var(--accent); flex: none; }

.cred-details summary { cursor: pointer; list-style: none; }
.cred-details summary::-webkit-details-marker { display: none; }
.cred-kv { margin-top: 9px; }
</style>
