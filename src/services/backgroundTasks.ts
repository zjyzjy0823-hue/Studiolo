import { buildThreadRenderItems, type ThreadRenderItem } from './messageSegments.ts'
import type { ChatMessage, ProcessCompletion, ProcessItem, ToolCallBadge } from '../types/fleet'

const cancelled = new Set(['cancelled', 'canceled', 'stopped', 'killed', 'interrupted'])
const failed = new Set(['failed', 'error'])

export function mergeProcessOutcome(previous: ProcessCompletion, next: ProcessCompletion): ProcessCompletion {
  const statuses = [next.status, previous.status]
  const status = statuses.find(value => cancelled.has(value ?? '')) ?? statuses.find(value => failed.has(value ?? ''))
    ?? next.status ?? previous.status
  const exitCode = [next.exitCode, previous.exitCode].find(code => code != null && code !== 0)
    ?? next.exitCode ?? previous.exitCode
  return { ...previous, status, exitCode }
}

function processState(exit: number | null | undefined, ...statuses: (string | undefined)[]) {
  const status = statuses.find(Boolean)
  const suffix = exit == null ? '' : `（exit ${exit}）`
  if (statuses.some(value => cancelled.has(value ?? ''))) return { kind: 'cancelled', label: '已取消' + suffix }
  if (statuses.some(value => failed.has(value ?? '')) || (exit != null && exit !== 0)) {
    return { kind: 'failed', label: '失败' + suffix }
  }
  if (exit === 0) return { kind: 'success', label: '已完成' + suffix }
  if (status === 'running') return { kind: 'running', label: '运行中' }
  if (status === 'waiting' || status === 'queued' || status === 'pending') return { kind: 'waiting', label: '等待中' }
  return { kind: 'unknown', label: '结果未知' }
}

export function describeBackgroundTasks(tools: ToolCallBadge[], activity: Map<string, ProcessItem>, inline = new Set<string>()) {
  const owners = new Map<string, ToolCallBadge[]>()
  const unresolved: string[] = []
  const byProcess = new Map<string, string>()
  for (const tool of tools) {
    if (tool.name !== 'terminal') continue
    if (!tool.processId) {
      if (tool.backgrounded || tool.processExitCode != null) unresolved.push('进程归属未知 · ' + processState(tool.processExitCode).label)
      continue
    }
    const list = owners.get(tool.processId) ?? []
    list.push(tool)
    owners.set(tool.processId, list)
  }
  const counts = new Map<string, number>()
  for (const [id, matches] of owners) {
    const process = activity.get(id)
    const owner = matches.length === 1 ? matches[0] : undefined
    const state = processState(owner?.processExitCode ?? process?.exitCode, owner?.processFinalStatus, process?.status)
    if (!inline.has(id)) counts.set(state.kind, (counts.get(state.kind) ?? 0) + 1)
    if (owner) byProcess.set(id, state.label)
    else unresolved.push(`${id} · 归属未知 · ${state.label}`)
  }
  const running = counts.get('running') ?? 0
  const waiting = counts.get('waiting') ?? 0
  const total = Array.from(counts.values()).reduce((sum, n) => sum + n, 0)
  const active = [running && `${running} 个后台任务运行中`, waiting && `${waiting} 个后台任务等待中`].filter(Boolean)
  const exceptions = [['failed', '失败'], ['cancelled', '已取消'], ['unknown', '结果未知']]
    .flatMap(([kind, label]) => counts.has(kind) ? [`${counts.get(kind)} 个${label}`] : [])
  let summary = ''
  if (active.length) summary = active.join(' · ')
  else if (total && counts.get('success') === total && !unresolved.length) summary = `${total} 个后台任务已完成`
  else if (total || unresolved.length) summary = ['后台任务', ...exceptions, ...(unresolved.length ? ['归属未知'] : [])].join(' · ')
  return { byProcess, summary, unresolved }
}

// Legacy transcripts and live Node frames use different episode namespaces.
// Only bridge them through a unique original terminal binding in this session.
export function liveProcessEpisode(messages: ChatMessage[], runId: string, processId?: string, episodeId?: string) {
  if (!processId || messages.some(row => row.runId !== runId && episodeId && (row.runId === episodeId || row.episodeId === episodeId))) return episodeId
  const origins = messages.filter(row => row.role === 'assistant' &&
    row.toolCalls?.some(tool => tool.name === 'terminal' && tool.processId === processId))
  if (origins.length !== 1) return episodeId
  const origin = origins[0]
  if (!episodeId || (!origin.runId && origin.episodeId)) return origin.episodeId ?? origin.runId ?? episodeId
  return episodeId
}

function originalCommand(input: unknown): string | undefined {
  if (typeof input === 'string') {
    // Hermes function.arguments may carry the same input as encoded JSON.
    if (input.trimStart().startsWith('{')) {
      try {
        const args = JSON.parse(input)
        if (typeof args?.command === 'string') return args.command
      } catch { /* Literal shell command. */ }
    }
    return input
  }
  if (input && typeof input === 'object' && 'command' in input && typeof input.command === 'string') return input.command
}

export function episodeNotices(members: ChatMessage[], activity: Map<string, ProcessItem>) {
  const owners = new Map<string, { tool: ToolCallBadge; index: number } | null>()
  const positions = new Map<string, { boundary: number; event: ProcessCompletion; causal?: boolean }>()
  for (const [index, member] of members.entries()) {
    for (const tool of member.toolCalls ?? []) {
      if (tool.name === 'terminal' && tool.processId) {
        owners.set(tool.processId, owners.has(tool.processId) ? null : { tool, index })
      }
    }
  }
  // A causal edge places the notice before *all* work of the resumed turn.
  // Ordered completions are only used when there is no such edge.
  for (const [i, member] of members.entries()) {
    const id = member.causedByProcessId
    const owner = id && owners.get(id)
    if (id && owner && owner.index < i && !positions.has(id)) {
      positions.set(id, { boundary: i, event: { processId: id }, causal: true })
    }
  }
  for (const [i, member] of members.entries()) {
    for (const event of member.processCompletionsAfter ?? []) {
      const owner = owners.get(event.processId)
      if (!owner || owner.index > i || positions.has(event.processId)) continue
      if (event.beforeItem && !buildThreadRenderItems(member).some(item => item.id === event.beforeItem)) continue
      positions.set(event.processId, { boundary: event.beforeItem ? i : i + 1, event })
    }
  }
  const boundaries = new Map<number, { type: 'process-notice'; id: string; text: string }[]>()
  const beforeItems = new Map<string, Extract<ThreadRenderItem, { type: 'process-notice' }>[]>()
  for (const [id, { boundary, event, causal }] of positions) {
    const tool = owners.get(id)!.tool
    const process = activity.get(id)
    const command = originalCommand(tool.input) || process?.command
    const state = processState(tool.processExitCode ?? event.exitCode ?? process?.exitCode, tool.processFinalStatus, event.status, process?.status)
    const label = ['unknown', 'running', 'waiting'].includes(state.kind) ? '已结束（结果未知）' : state.label
    const notice = { type: 'process-notice' as const, id: 'completion-' + id, text: `后台任务 ${command || id} ${label}` }
    if (event.beforeItem) {
      const items = beforeItems.get(event.beforeItem) ?? []
      items.push(notice)
      beforeItems.set(event.beforeItem, items)
    } else {
      const items = boundaries.get(boundary) ?? []
      // Keep any causal notice immediately adjacent to its resumed turn.
      if (!causal && items.at(-1)?.id === 'completion-' + members[boundary]?.causedByProcessId) items.splice(items.length - 1, 0, notice)
      else items.push(notice)
      boundaries.set(boundary, items)
    }
  }
  return { boundaries, beforeItems, inline: new Set(positions.keys()) }
}
