import type { ProcessItem, ToolCallBadge } from '../types/fleet'

function processState(exit: number | null | undefined, status?: string) {
  const suffix = exit == null ? '' : `（exit ${exit}）`
  if (status === 'cancelled' || status === 'canceled') return { kind: 'cancelled', label: '已取消' + suffix }
  if (status === 'failed' || status === 'error' || (exit != null && exit !== 0)) {
    return { kind: 'failed', label: '失败' + suffix }
  }
  if (exit === 0) return { kind: 'success', label: '已完成' + suffix }
  if (status === 'running') return { kind: 'running', label: '运行中' }
  if (status === 'waiting' || status === 'queued' || status === 'pending') return { kind: 'waiting', label: '等待中' }
  return { kind: 'unknown', label: '结果未知' }
}

export function describeBackgroundTasks(tools: ToolCallBadge[], activity: Map<string, ProcessItem>) {
  const owners = new Map<string, ToolCallBadge[]>()
  const unresolved: string[] = []
  const byTool = new Map<string, string>()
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
    const state = processState(owner?.processExitCode ?? process?.exitCode, process?.status)
    counts.set(state.kind, (counts.get(state.kind) ?? 0) + 1)
    if (owner) byTool.set(owner.id, state.label)
    else unresolved.push(`${id} · 归属未知 · ${state.label}`)
  }
  const running = counts.get('running') ?? 0
  const waiting = counts.get('waiting') ?? 0
  const total = owners.size
  const active = [running && `${running} 个后台任务运行中`, waiting && `${waiting} 个后台任务等待中`].filter(Boolean)
  const exceptions = [['failed', '失败'], ['cancelled', '已取消'], ['unknown', '结果未知']]
    .flatMap(([kind, label]) => counts.has(kind) ? [`${counts.get(kind)} 个${label}`] : [])
  let summary = ''
  if (active.length) summary = active.join(' · ')
  else if (total && counts.get('success') === total && !unresolved.length) summary = `${total} 个后台任务已完成`
  else if (total || unresolved.length) summary = ['后台任务', ...exceptions, ...(unresolved.length ? ['归属未知'] : [])].join(' · ')
  return { byTool, summary, unresolved }
}
