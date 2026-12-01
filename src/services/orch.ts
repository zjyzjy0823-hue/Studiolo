import { apiRequest } from '../api/client'

type OrchRoute = { token: string; origin: string }
export type GateDecision = 'approve' | 'deny'

export interface OrchRun {
  id: string
  title: string
  status: 'queued' | 'running' | 'succeeded' | 'failed' | 'canceled'
  createdAt: string
  summary: { taskCounts?: Record<string, number> } | null
}

export interface OrchDispatch {
  id: string
  attempt: number
  createdAt: string
  nodeId: string
  provider: string
  status: string
  sessionId: string | null
}

export interface OrchTask {
  id: string
  key: string
  title: string
  dependsOn: string[]
  provider: string | null
  status: string
  attempts: number
  maxAttempts: number
  dispatches: OrchDispatch[]
}

export interface OrchGate {
  id: string
  taskId: string | null
  kind: string
  risk: string
  summary: string
  status: string
  decisionNote: string | null
}

export interface OrchRunTree {
  run: OrchRun
  tasks: OrchTask[]
  gates: OrchGate[]
}

const base = '/api/v1/fleet/orch'

export function listOrchRuns(route: OrchRoute, cursor: string | null, signal: AbortSignal) {
  const query = new URLSearchParams({ limit: '50' })
  if (cursor) query.set('cursor', cursor)
  return apiRequest<{ items: OrchRun[]; nextCursor: string | null }>(`${base}/runs?${query}`, { signal }, route.token, route.origin)
}

export function getOrchRun(route: OrchRoute, id: string, signal: AbortSignal) {
  return apiRequest<OrchRunTree>(`${base}/runs/${encodeURIComponent(id)}`, { signal }, route.token, route.origin)
}

export function cancelOrchRun(route: OrchRoute, id: string, signal: AbortSignal) {
  return apiRequest<{ run: OrchRun; changed: boolean }>(`${base}/runs/${encodeURIComponent(id)}/cancel`, {
    method: 'POST', signal,
  }, route.token, route.origin)
}

export function decideOrchGate(route: OrchRoute, id: string, decision: GateDecision, note: string, signal: AbortSignal) {
  return apiRequest<OrchGate>(`${base}/gates/${encodeURIComponent(id)}/decide`, {
    method: 'POST', body: JSON.stringify({ decision, ...(note ? { note } : {}) }), signal,
  }, route.token, route.origin)
}

export function orderOrchTasks(tasks: OrchTask[]): OrchTask[] {
  const keys = new Set(tasks.map(task => task.key))
  const remaining = new Map<string, number>()
  const dependents = new Map<string, OrchTask[]>()
  const ordered: OrchTask[] = []

  for (const task of tasks) {
    const dependencies = task.dependsOn.filter(key => keys.has(key))
    remaining.set(task.key, dependencies.length)
    if (!dependencies.length) ordered.push(task)
    for (const key of dependencies) {
      const children = dependents.get(key)
      if (children) children.push(task)
      else dependents.set(key, [task])
    }
  }

  for (const task of ordered) {
    for (const child of dependents.get(task.key) ?? []) {
      const count = (remaining.get(child.key) ?? 0) - 1
      remaining.set(child.key, count)
      if (count === 0) ordered.push(child)
    }
  }

  // Keep tasks visible if a response contains a cycle.
  return ordered.concat(tasks.filter(task => (remaining.get(task.key) ?? 0) > 0))
}

export function currentOrchDispatch(task: OrchTask): OrchDispatch | undefined {
  let latest: OrchDispatch | undefined
  for (const dispatch of task.dispatches) {
    if (!latest || dispatch.attempt > latest.attempt ||
        (dispatch.attempt === latest.attempt && Date.parse(dispatch.createdAt) >= Date.parse(latest.createdAt))) {
      latest = dispatch
    }
  }
  return latest
}
