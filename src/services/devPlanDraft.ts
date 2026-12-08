// A proposal, not an Orch run. No run/dispatch clients belong in this module.
export interface DevPlanTask {
  id: string
  title: string
  description: string
  dependsOn: string[]
  acceptanceCriteria: string[]
  recommendation: { nodeId: string | null; provider: string | null; model: string | null }
}

const textWithin = (value: unknown, max: number): value is string =>
  typeof value === 'string' && value.trim().length > 0 && value.length <= max
const record = (v: unknown): v is Record<string, unknown> =>
  !!v && typeof v === 'object' && !Array.isArray(v)
const invalid = () => new Error('草案格式无效，不能转入任务。请重新生成或手动填写。')

export function checkedPlan(value: unknown): DevPlanTask[] {
  if (!record(value) || !Array.isArray(value.tasks) || value.tasks.length < 1 || value.tasks.length > 12) throw invalid()
  const tasks: DevPlanTask[] = value.tasks.map((t: unknown) => {
    if (!record(t) || !textWithin(t.id, 48) || !/^[a-z][a-z0-9_-]*$/.test(t.id) || ['constructor', 'prototype'].includes(t.id)
      || !textWithin(t.title, 160) || !textWithin(t.description, 1200)
      || !Array.isArray(t.acceptanceCriteria) || t.acceptanceCriteria.length < 1 || t.acceptanceCriteria.length > 6
      || !t.acceptanceCriteria.every(s => textWithin(s, 240))
      || !Array.isArray(t.dependsOn) || t.dependsOn.length > 11 || !t.dependsOn.every(s => textWithin(s, 48))) throw invalid()
    const r = t.recommendation
    if (!record(r) || ![r.nodeId, r.provider, r.model].every(s => s === null || textWithin(s, 256))
      || (r.nodeId === null) !== (r.provider === null) || (r.provider === null && r.model !== null)) throw invalid()
    return {
      id: t.id, title: t.title, description: t.description,
      dependsOn: [...t.dependsOn], acceptanceCriteria: [...t.acceptanceCriteria],
      recommendation: { nodeId: r.nodeId as string | null, provider: r.provider as string | null, model: r.model as string | null },
    }
  })
  if (!validPlanDependencies(tasks)) throw invalid()
  return tasks
}

export function validPlanDependencies(tasks: Pick<DevPlanTask, 'id' | 'dependsOn'>[]): boolean {
  const byId = new Map(tasks.map(task => [task.id, task]))
  if (byId.size !== tasks.length) return false
  const checked = new Set<string>()
  const visiting = new Set<string>()
  function visit(id: string): boolean {
    if (checked.has(id)) return true
    const t = byId.get(id)
    if (!t || visiting.has(id) || new Set(t.dependsOn).size !== t.dependsOn.length) return false
    visiting.add(id)
    if (!t.dependsOn.every(visit)) return false
    visiting.delete(id)
    checked.add(id)
    return true
  }
  return tasks.every(t => visit(t.id))
}

export function stageBlock(task: DevPlanTask, tasks: DevPlanTask[], workspaceNode: string): string {
  if (!validPlanDependencies(tasks)) return '依赖关系有循环或引用了无效任务，请先修改草案。'
  if (task.dependsOn.length) return '此项有前置任务；单条任务不能核实依赖，不可直接转入。'
  if (!textWithin(task.title, 160) || !textWithin(task.description, 1200)
    || task.acceptanceCriteria.length < 1 || task.acceptanceCriteria.length > 6
    || !task.acceptanceCriteria.every(s => textWithin(s, 240))) return '请填写任务标题、说明和 1 至 6 条验收标准（每条最多 240 字）。'
  const r = task.recommendation
  if ((r.nodeId && r.nodeId !== workspaceNode) || (r.provider && r.provider !== 'opencode')) {
    return '推荐目标与此工作区的 OpenCode 任务不一致，不会改投。'
  }
  return ''
}

export function taskPrompt(task: DevPlanTask) {
  return task.description.trim() + '\n\n验收标准：\n' + task.acceptanceCriteria.map(line => '- ' + line.trim()).join('\n')
}

// Separate identity (one logical draft item) from content (the exact POST that may already exist).
// Core deduplicates by clientRunKey and can return the original run even when replay content differs.
export function draftItemKeys(next: () => string) {
  const keys = new Map<string, string>()
  return {
    forTask(id: string) {
      if (!keys.has(id)) keys.set(id, next())
      return keys.get(id)!
    },
    clear() { keys.clear() },
  }
}
export function draftAttempts<T extends { clientRunKey: string }>() {
  const attempts = new Map<string, string>()
  return {
    bind(body: T) {
      const encoded = JSON.stringify(body)
      const before = attempts.get(body.clientRunKey)
      if (before !== undefined && before !== encoded) {
        throw new Error('这项草案上次提交的结果尚未确认。为避免重复或误报，请恢复上次提交内容，再用原请求核对。')
      }
      attempts.set(body.clientRunKey, encoded)
    },
    previous(key: string): T | undefined {
      const encoded = attempts.get(key)
      return encoded === undefined ? undefined : JSON.parse(encoded)
    },
    clear() { attempts.clear() },
    forget(key: string) { attempts.delete(key) },
  }
}
