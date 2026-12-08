<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import { useFleetStore } from '../../stores/fleet'
import { parseAnsiText } from '../../services/ansiParser'
import type { DevWorkspace, WorkspaceSession } from '../../services/devWorkspaces'
import {
  terminalArrowOrEscape, WORKSPACE_CONTROL_V1, WORKSPACE_PRIVATE_OUTPUT_V1, WORKSPACE_OUTPUT_LIMIT, WORKSPACE_TERMINAL_ATTACH_V1,
  WorkspaceControlError, workspaceControlErrorText, workspaceLeaseRemaining,
  type TerminalOp, type WorkspaceTerminalEvent, type WorkspaceTerminalLease, type WorkspaceTerminalRef,
} from '../../services/workspaceTerminal'

const props = defineProps<{ workspace: DevWorkspace; session: WorkspaceSession; archiveOnly: boolean }>()
const fleet = useFleetStore()
const target = computed(() => ({
  devWorkspaceId: props.workspace.id, dispatchId: props.session.dispatchId, workspaceGeneration: props.session.workspaceGeneration,
}))
const node = computed(() => fleet.nodes.find(node => node.id === props.session.nodeId))
const historical = computed(() => props.archiveOnly || props.workspace.status !== 'active'
  || props.workspace.generation !== props.session.workspaceGeneration || Boolean(props.session.archiveOnlyReason))
const blocked = computed(() => {
  if (historical.value) return '历史会话只读，不能取得终端控制。'
  if (fleet.wsState !== 'online') return '正在等待 Core 连接，未取得控制。'
  if (!fleet.workspaceControlEnabled) return '当前 Core 未启用 Web 受控终端。会话摘录仍可读取。'
  if (node.value?.status !== 'online') return '原节点不在线，不会切到其他节点。'
  if (!node.value.adapters.some(adapter => adapter.provider === props.session.provider
    && adapter.capabilities.includes(WORKSPACE_CONTROL_V1) && adapter.capabilities.includes(WORKSPACE_TERMINAL_ATTACH_V1)
    && adapter.capabilities.includes(WORKSPACE_PRIVATE_OUTPUT_V1))) {
    return '原节点不支持这版终端控制，不会使用旧终端接口。'
  }
  return ''
})

const lease = ref<WorkspaceTerminalLease>()
const terminal = ref<WorkspaceTerminalRef>()
const busy = ref(false)
const noTerminal = ref(false)
const status = ref('')
const error = ref('')
const draft = ref('')
const output = ref('')
const cols = ref<number>(100)
const rows = ref<number>(28)
const outEl = ref<HTMLElement>()
const validSize = computed(() => Number.isInteger(cols.value) && cols.value >= 20 && cols.value <= 300
  && Number.isInteger(rows.value) && rows.value >= 6 && rows.value <= 120)
const writable = computed(() => !blocked.value && !!lease.value && !!terminal.value && !busy.value)
const rendered = computed(() => {
  // Treat terminal bytes as inert text; OSC clipboard/title/links and DCS
  // sequences are not interpreted. This is a log view, not a full-screen TUI.
  const clean = output.value.replace(/\x1b\][\s\S]*?(?:\x07|\x1b\\)/g, '').replace(/\x1bP[\s\S]*?\x1b\\/g, '')
  return parseAnsiText(clean).map(span => ({ ...span, text: span.text.replace(/[\x00-\x08\x0b-\x0c\x0e-\x1f\x7f]/g, '') }))
})
const keys = [
  { label: 'Esc', data: '\x1b' }, { label: 'Tab', data: '\t' }, { label: '↑', data: '\x1b[A' },
  { label: '↓', data: '\x1b[B' }, { label: '←', data: '\x1b[D' }, { label: '→', data: '\x1b[C' },
]
let revision = 0
let expires = 0
let keepAlive: ReturnType<typeof setInterval> | undefined
let stopOutput: (() => void) | undefined
let waitingForTerminal = false
let early: WorkspaceTerminalEvent[] = []
const composing = ref(false)

function fenced(value: WorkspaceTerminalLease) {
  const { devWorkspaceId, dispatchId, workspaceGeneration, fence } = value
  return { devWorkspaceId, dispatchId, workspaceGeneration, fence }
}

function releaseBestEffort(value: WorkspaceTerminalLease) {
  void fleet.requestWorkspaceControl({ type: 'workspace.control.release', body: fenced(value) }).catch(() => {})
}

function reset(keepOutput = false) {
  revision++
  clearInterval(keepAlive)
  keepAlive = undefined
  stopOutput?.()
  stopOutput = undefined
  waitingForTerminal = false
  early = []
  lease.value = undefined
  terminal.value = undefined
  busy.value = false
  noTerminal.value = false
  draft.value = ''
  expires = 0
  if (!keepOutput) output.value = ''
  return revision
}

function applyLease(next: WorkspaceTerminalLease) {
  const remaining = workspaceLeaseRemaining(next.expiresAt)
  if (!remaining) throw new WorkspaceControlError('workspace_control_expired')
  expires = performance.now() + remaining
  lease.value = next
}

function assertLive() {
  if (!lease.value || blocked.value || performance.now() >= expires) {
    throw new WorkspaceControlError('workspace_control_expired')
  }
  return lease.value
}

function receive(event: WorkspaceTerminalEvent) {
  if (!lease.value || blocked.value) return
  if (!terminal.value && waitingForTerminal) {
    early.push(event)
    if (early.length > 12) early.shift()
    return
  }
  if (event.terminalId !== terminal.value?.terminalId) return
  if (event.type === 'TerminalClosed') {
    terminal.value = undefined
    noTerminal.value = true
    draft.value = ''
    status.value = event.exitCode === undefined ? '终端已退出。' : `终端已退出（${event.exitCode}）。`
    return
  }
  const el = outEl.value
  const follow = !el || el.scrollHeight - el.scrollTop - el.clientHeight < 40
  output.value = (output.value + (event.data ?? '')).slice(-WORKSPACE_OUTPUT_LIMIT)
  if (follow) void nextTick(() => { if (outEl.value) outEl.value.scrollTop = outEl.value.scrollHeight })
}

function explain(failure: unknown, clear = true) {
  const previous = lease.value
  status.value = ''
  if (clear) {
    reset(true)
    if (previous) releaseBestEffort(previous)
  }
  error.value = workspaceControlErrorText(failure)
}

async function maintain() {
  if (!lease.value) return
  if (blocked.value || performance.now() >= expires) {
    explain(new WorkspaceControlError('workspace_control_expired'))
    return
  }
  if (busy.value || document.visibilityState !== 'visible' || expires - performance.now() > 20_000) return
  const tick = revision
  busy.value = true
  try {
    const reply = await fleet.requestWorkspaceControl({ type: 'workspace.control.renew', body: fenced(lease.value) })
    if (tick === revision && reply.lease) applyLease(reply.lease)
  } catch (reason) {
    if (tick === revision) explain(reason)
  } finally {
    if (tick === revision) busy.value = false
  }
}

async function termAction(action: TerminalOp, epoch: number) {
  const reply = await fleet.requestWorkspaceControl({ type: 'workspace.terminal.action', body: { ...fenced(assertLive()), ...action } })
  if (epoch !== revision || blocked.value || !lease.value) return
  if ((action.action === 'open' || action.action === 'attach') && reply.terminal) {
    terminal.value = reply.terminal
    const received = early
    early = []
    status.value = action.action === 'attach' ? '已连接原终端。' : '工作区终端已连接。'
    noTerminal.value = false
    received.forEach(receive) // A buffered TerminalClosed must win over the earlier open/attach reply.
  }
}

async function take() {
  if (blocked.value || busy.value || lease.value) return
  const epoch = reset()
  busy.value = true
  error.value = status.value = ''
  try {
    const reply = await fleet.requestWorkspaceControl({ type: 'workspace.control.acquire', body: target.value })
    if (!reply.lease) return
    if (epoch !== revision || blocked.value) { releaseBestEffort(reply.lease); return }
    applyLease(reply.lease)
    stopOutput = fleet.subscribeWorkspaceTerminal({
      ...target.value, nodeId: props.session.nodeId, provider: props.session.provider, sessionId: props.session.sessionId,
    }, receive)
    keepAlive = setInterval(() => { void maintain() }, 1000)
    waitingForTerminal = true
    await termAction({ action: 'attach' }, epoch)
  } catch (reason) {
    if (epoch !== revision) return
    if (reason instanceof WorkspaceControlError && reason.code === 'workspace_control_terminal_unavailable' && lease.value) {
      noTerminal.value = true
      status.value = '控制权已取得。没有可复用的原终端，需显式打开。'
    } else explain(reason)
  } finally {
    if (epoch === revision) { busy.value = false; waitingForTerminal = false; early = [] }
  }
}

async function release() {
  const previous = lease.value
  if (!previous || busy.value) return
  const wasOpen = Boolean(terminal.value)
  const epoch = reset(true)
  busy.value = true
  error.value = status.value = ''
  try {
    await fleet.requestWorkspaceControl({ type: 'workspace.control.release', body: fenced(previous) })
    if (epoch === revision) status.value = wasOpen ? '已释放控制。原终端未关闭。' : '已释放控制。'
  } catch {
    if (epoch === revision) error.value = '本页已停止控制，但没有确认释放。Core 会在租约到期后重新允许取得控制。'
  } finally {
    if (epoch === revision) busy.value = false
  }
}

async function act(action: TerminalOp) {
  if (!lease.value || blocked.value || busy.value) return false
  const epoch = revision
  error.value = ''
  busy.value = true
  waitingForTerminal = action.action === 'open'
  try {
    await termAction(action, epoch)
    if (epoch !== revision) return false
    if (action.action === 'resize') status.value = `工作区终端尺寸已设为 ${action.cols} 列 × ${action.rows} 行。`
    return true
  } catch (reason) {
    if (epoch !== revision) return false
    if (reason instanceof WorkspaceControlError && reason.code === 'workspace_control_terminal_unavailable') {
      terminal.value = undefined
      noTerminal.value = true
      explain(reason, false)
    } else explain(reason)
    return false
  } finally {
    if (epoch === revision) { busy.value = false; waitingForTerminal = false; early = [] }
  }
}

function raw(data: string) {
  const terminalId = terminal.value?.terminalId
  return writable.value && terminalId ? act({ action: 'input', terminalId, data }) : Promise.resolve(false)
}

async function sendLine() {
  if (composing.value || !draft.value.trim()) return
  const text = draft.value
  if (await raw(text + '\n') && draft.value === text) draft.value = ''
}

function interrupt() {
  if (writable.value && terminal.value) void act({ action: 'signal', terminalId: terminal.value.terminalId })
}

function handleKey(event: KeyboardEvent) {
  if (!writable.value || event.isComposing || composing.value || event.metaKey || event.altKey) return
  const selected = (event.target as HTMLInputElement).selectionStart !== (event.target as HTMLInputElement).selectionEnd
  if (event.ctrlKey && event.key.toLowerCase() === 'c' && !selected) {
    event.preventDefault()
    interrupt()
    return
  }
  if (!draft.value && !event.ctrlKey && terminal.value?.pty) {
    const mapped = terminalArrowOrEscape(event.key)
    if (mapped) { event.preventDefault(); void raw(mapped) }
  }
}

function resize() {
  const terminalId = terminal.value?.terminalId
  if (terminalId && writable.value && validSize.value) {
    void act({ action: 'resize', terminalId, cols: cols.value, rows: rows.value })
  }
}

watch([
  blocked, () => fleet.coreWorkspaceRoute, () => fleet.wsState,
  () => fleet.nodePresenceRevision[props.session.nodeId] ?? 0, () => props.workspace.generation,
], () => {
  if (!lease.value && !busy.value) {
    if (historical.value) output.value = ''
    return
  }
  const previous = lease.value
  reset(!historical.value)
  status.value = ''
  error.value = historical.value ? '' : '连接或工作区已变更，旧控制已停用。请显式重新取得。'
  if (previous) releaseBestEffort(previous)
})

onBeforeUnmount(() => {
  const previous = lease.value
  reset()
  if (previous) releaseBestEffort(previous)
})
</script>

<template>
  <section class="workspace-terminal" aria-label="工作区 Web 终端">
    <header class="term-heading">
      <div class="term-label">
        <h4>工作区终端</h4>
        <span v-if="historical" class="term-tag">只读</span>
        <span v-else-if="terminal?.pty" class="term-tag term-pty">PTY</span>
        <span v-if="lease" class="term-tag">当前页有控制权</span>
      </div>
      <div class="term-actions" v-if="!historical">
        <button v-if="!lease" type="button" class="btn btn-primary btn-sm" :disabled="!!blocked || busy" @click="take">取得终端控制</button>
        <button v-else type="button" class="btn btn-ghost btn-sm" :disabled="busy" @click="release">释放终端控制</button>
      </div>
    </header>

    <p v-if="blocked" class="term-muted">{{ blocked }}</p>
    <p v-else-if="!lease" class="term-muted">只有当前持有控制权的客户端能输入。取得控制不会重发任务或自动新开终端。</p>
    <p v-if="error" class="term-error" role="alert">{{ error }}</p>
    <p v-if="status && !blocked" class="term-muted" role="status">{{ status }}</p>
    <div v-if="noTerminal && lease && !blocked" class="term-actions">
      <button type="button" class="btn btn-ghost btn-sm" :disabled="busy" @click="act({ action: 'open' })">打开工作区终端</button>
    </div>

    <div v-if="!historical && (terminal || output)" class="term-body">
      <div class="term-instance" v-if="terminal">
        <span>终端 ID <code data-testid="workspace-terminal-id">{{ terminal.terminalId }}</code></span>
        <span class="term-muted">只显示收到的输出，不回放断线期间输出。</span>
      </div>
      <pre ref="outEl" class="term-output" aria-label="工作区终端输出" role="log" tabindex="0"><template v-if="rendered.length"><span
        v-for="(span, idx) in rendered" :key="idx"
        :style="{ color: span.fg, backgroundColor: span.bg, fontWeight: span.bold ? 650 : undefined }"
      >{{ span.text }}</span></template><span v-else class="term-muted">等待这次连接的终端输出…</span></pre>
    </div>

    <template v-if="terminal && !historical">
      <form class="term-inputline" @submit.prevent="sendLine">
        <label for="workspace-pty-input" class="term-prefix">$</label>
        <input id="workspace-pty-input" v-model="draft" class="term-input" maxlength="4095" autocomplete="off" autocapitalize="off"
          spellcheck="false" placeholder="输入一行后按 Enter" aria-label="工作区终端输入" :disabled="!lease || !!blocked"
          @keydown="handleKey" @compositionstart="composing = true" @compositionend="composing = false">
        <button type="submit" class="btn btn-primary btn-sm" :disabled="!writable || !draft.trim()">发送</button>
      </form>
      <div class="term-bottom">
        <div class="term-actions" aria-label="终端按键">
          <button type="button" class="btn btn-ghost btn-sm" :disabled="!writable" @click="interrupt">Ctrl+C</button>
          <button v-for="key in keys" v-show="terminal.pty" :key="key.label" type="button" class="btn btn-ghost btn-sm"
            :disabled="!writable" @click="raw(key.data)">{{ key.label }}</button>
        </div>
        <form v-if="terminal.pty" class="term-dim" @submit.prevent="resize">
          <label>列数 <input v-model.number="cols" type="number" min="20" max="300" :disabled="!lease || !!blocked"></label>
          <label>行数 <input v-model.number="rows" type="number" min="6" max="120" :disabled="!lease || !!blocked"></label>
          <button type="submit" class="btn btn-ghost btn-sm" :disabled="!writable || !validSize">设置尺寸</button>
        </form>
      </div>
    </template>
  </section>
</template>

<style scoped>
.workspace-terminal { margin-top: 14px; border: 1px solid var(--line); border-radius: var(--r-sm); padding: 10px; min-width: 0; }
.term-heading, .term-label, .term-actions, .term-bottom, .term-dim, .term-instance { display: flex; align-items: center; gap: 6px 9px; flex-wrap: wrap; }
.term-heading, .term-bottom, .term-instance { justify-content: space-between; }
.term-label h4 { margin: 0; font-size: calc(14px * var(--fs)); }
.term-tag { border: 1px solid var(--line); border-radius: var(--r-full); padding: 2px 6px; font-size: calc(11px * var(--fs)); }
.term-pty, .term-prefix { color: var(--accent); }
.term-muted, .term-error, .term-dim, .term-instance { font-size: calc(12px * var(--fs)); }
.term-muted { color: var(--text-2); }
.term-error { color: var(--danger, #c83647); }
.term-instance { margin: 8px 0 4px; overflow-wrap: anywhere; }
.term-output { min-height: 86px; max-height: 300px; overflow: auto; white-space: pre-wrap; overflow-wrap: anywhere;
  padding: 8px; margin: 3px 0 6px; background: var(--solid); border: 1px solid var(--line);
  font-family: var(--font-mono, monospace); font-size: calc(12px * var(--fs)); line-height: 1.5; }
.term-inputline { display: flex; align-items: center; gap: 6px; margin: 6px 0; }
.term-input, .term-dim input { border: 1px solid var(--line); border-radius: var(--r-xs); background: var(--solid); color: var(--text); padding: 4px 6px; }
.term-input { flex: 1; min-width: 0; font-family: var(--font-mono, monospace); font-size: calc(12px * var(--fs)); }
.term-dim input { width: 52px; }
.term-dim label { white-space: nowrap; }
</style>
