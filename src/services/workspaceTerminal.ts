/** Ephemeral, non-retrying Web terminal RPC for the Core lease protocol. */
export const WORKSPACE_CONTROL_V1 = 'workspace.control.v1'
export const WORKSPACE_TERMINAL_ATTACH_V1 = 'workspace.terminal.attach.v1'
export const WORKSPACE_PRIVATE_OUTPUT_V1 = 'workspace.terminal.private-output.v1'
export const WORKSPACE_OUTPUT_LIMIT = 32_000
export const WORKSPACE_LEASE_MAX_MS = 30_000

export type WorkspaceTerminalTarget = { devWorkspaceId: string; dispatchId: string; workspaceGeneration: number }
export type WorkspaceTerminalIdentity = WorkspaceTerminalTarget & { nodeId: string; sessionId: string; provider: string }
export type WorkspaceTerminalLease = WorkspaceTerminalTarget & { fence: number; expiresAt: string }
export type WorkspaceTerminalRef = { terminalId: string; pty: boolean }
type FencedTarget = WorkspaceTerminalTarget & { fence: number }
export type TerminalOp =
  | { action: 'attach' | 'open' }
  | { action: 'input'; terminalId: string; data: string }
  | { action: 'resize'; terminalId: string; rows: number; cols: number }
  | { action: 'signal'; terminalId: string }

export type WorkspaceWireCommand =
  | { type: 'workspace.control.acquire'; body: WorkspaceTerminalTarget }
  | { type: 'workspace.control.renew' | 'workspace.control.release'; body: FencedTarget }
  | { type: 'workspace.terminal.action'; body: FencedTarget & TerminalOp }

export type WorkspaceTerminalEvent = {
  type: 'TerminalOutput' | 'TerminalClosed'
  terminalId: string
  data?: string
  exitCode?: number
}
type WorkspaceControlReply = { lease?: WorkspaceTerminalLease; terminal?: WorkspaceTerminalRef }

export class WorkspaceControlError extends Error {
  readonly code: string
  constructor(code: string) { super(code); this.code = code }
}

function targetMatches(value: WorkspaceTerminalTarget, target: WorkspaceTerminalTarget): boolean {
  return value.devWorkspaceId === target.devWorkspaceId
    && value.dispatchId === target.dispatchId && value.workspaceGeneration === target.workspaceGeneration
}

export function workspaceEventKey(value: Partial<WorkspaceTerminalIdentity>): string | undefined {
  const { devWorkspaceId, dispatchId, workspaceGeneration, nodeId, sessionId, provider } = value
  if (!devWorkspaceId || !dispatchId || (typeof workspaceGeneration !== 'number' || !Number.isSafeInteger(workspaceGeneration) || workspaceGeneration < 1) || !nodeId || !sessionId || !provider) {
    return undefined
  }
  return JSON.stringify([devWorkspaceId, dispatchId, workspaceGeneration, nodeId, provider, sessionId])
}

const terminalIdPattern = /^term-[a-f0-9]{32}$/

export function workspaceTerminalEvent(frame: Record<string, unknown>): WorkspaceTerminalEvent | undefined {
  if (typeof frame.terminalId !== 'string' || !terminalIdPattern.test(frame.terminalId)) return
  if (frame.type === 'TerminalOutput' && typeof frame.data === 'string') {
    return { type: frame.type, terminalId: frame.terminalId, data: frame.data.slice(-WORKSPACE_OUTPUT_LIMIT) }
  }
  if (frame.type === 'TerminalClosed') {
    return { type: frame.type, terminalId: frame.terminalId,
      exitCode: typeof frame.exitCode === 'number' && Number.isInteger(frame.exitCode) ? frame.exitCode : undefined }
  }
}

export function workspaceLeaseRemaining(expiresAt: string, now = Date.now()): number {
  const remaining = Date.parse(expiresAt) - now
  return Number.isFinite(remaining) ? Math.max(0, Math.min(WORKSPACE_LEASE_MAX_MS, remaining)) : 0
}

export function createWorkspaceControlRequests(
  send: (frame: Record<string, unknown>) => boolean,
  requestId: () => string,
  timeoutMs = 8500,
) {
  type Pending = {
    command: WorkspaceWireCommand
    finish: (result?: WorkspaceControlReply, code?: string) => void
  }
  const pending = new Map<string, Pending>()
  function request(command: WorkspaceWireCommand): Promise<WorkspaceControlReply> {
    return new Promise((resolve, reject) => {
      if (pending.size >= 16) { reject(new WorkspaceControlError('workspace_control_unavailable')); return }
      const id = requestId()
      if (pending.has(id)) { reject(new WorkspaceControlError('workspace_control_duplicate_action')); return }
      const timer = setTimeout(() => finish(undefined, 'workspace_control_action_unconfirmed'), timeoutMs)
      function finish(result?: WorkspaceControlReply, code?: string) {
        clearTimeout(timer)
        pending.delete(id)
        if (result) resolve(result)
        else reject(new WorkspaceControlError(code || 'workspace_control_unavailable'))
      }
      pending.set(id, { command, finish })
      try {
        if (!send({ ...command, requestId: id })) finish(undefined, 'workspace_control_connection_changed')
      } catch {
        finish(undefined, 'workspace_control_connection_changed')
      }
    })
  }
  function accept(frame: Record<string, unknown>) {
    if (frame.type !== 'WorkspaceControlResult' || typeof frame.requestId !== 'string') return false
    const task = pending.get(frame.requestId)
    if (!task) return false
    if (frame.ok !== true) {
      task.finish(undefined, typeof frame.code === 'string' ? frame.code : 'workspace_control_unavailable')
    } else if (task.command.type === 'workspace.terminal.action') {
      const terminal = frame.terminal as WorkspaceTerminalRef | undefined
      const expected = 'terminalId' in task.command.body ? task.command.body.terminalId : undefined
      if (!terminal || typeof terminal.terminalId !== 'string' || !terminalIdPattern.test(terminal.terminalId)
        || typeof terminal.pty !== 'boolean' || (expected && expected !== terminal.terminalId)) {
        task.finish(undefined, 'workspace_control_action_unconfirmed')
      } else task.finish({ terminal: { terminalId: terminal.terminalId, pty: terminal.pty } })
    } else {
      const lease = frame.lease as WorkspaceTerminalLease | undefined
      if (!lease || !targetMatches(lease, task.command.body) || !Number.isSafeInteger(lease.fence) || lease.fence < 1
        || typeof lease.expiresAt !== 'string' || !Number.isFinite(Date.parse(lease.expiresAt))
        || ('fence' in task.command.body && task.command.body.fence !== lease.fence)) {
        task.finish(undefined, 'workspace_control_action_unconfirmed')
      } else {
        const { devWorkspaceId, dispatchId, workspaceGeneration, fence, expiresAt } = lease
        task.finish({ lease: { devWorkspaceId, dispatchId, workspaceGeneration, fence, expiresAt } })
      }
    }
    return true
  }
  function clear() {
    for (const task of pending.values()) task.finish(undefined, 'workspace_control_connection_changed')
  }
  return { request, accept, clear }
}

export function terminalArrowOrEscape(key: string): string | undefined {
  return ({
    ArrowUp: '\x1b[A', ArrowDown: '\x1b[B', ArrowRight: '\x1b[C', ArrowLeft: '\x1b[D', Escape: '\x1b',
  } as Record<string, string>)[key]
}

const controlErrors: Record<string, string> = {
  workspace_control_disabled: '当前 Core 没有启用受控终端，会话摘录仍可读。',
  workspace_control_node_unsupported: '原节点没有声明受控终端能力。',
  workspace_control_node_unverified: '原节点没有确认这一代的工作树和会话，未取得控制。',
  workspace_control_held: '另一个客户端持有控制权。它释放或租约到期后，才可以重新取得。',
  workspace_control_not_owned: '当前页面没有控制权。请显式重新取得。',
  workspace_control_expired: '控制租约已到期。请显式重新取得。',
  workspace_control_epoch_changed: '节点日志代数已变化，旧控制已失效。',
  workspace_control_node_replaced: '节点已重新连接，旧控制已失效。',
  workspace_control_connection_changed: '连接已变化，当前页面已停止控制。',
  workspace_control_action_unconfirmed: '没有确认这次操作的结果，没有自动重试。请重新取得控制并核对终端。',
  workspace_control_terminal_unavailable: '没有可以连接的原终端。本页不会静默打开替代终端。',
  workspace_control_action_denied: 'Core 或节点拒绝了操作，未自动重发。',
  stale_generation: '工作区已换代，旧终端只读。',
  workspace_archived: '工作区已归档，终端控制不可用。',
  superseded: '已有更新的尝试，不能控制这个旧终端。',
  node_offline: '原节点不在线。不会切到其他节点。',
}

export function workspaceControlErrorText(error: unknown) {
  const code = error instanceof WorkspaceControlError ? error.code : ''
  return controlErrors[code] ?? '受控终端暂不可用。没有自动重试，请核对节点和当前工作区。'
}
