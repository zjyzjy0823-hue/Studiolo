import { apiRequest, apiResponse } from '../api/client'
import { useFleetStore } from '../stores/fleet'

type JsonValue = string | number | boolean | null | JsonValue[] | JsonObject
type JsonObject = { [key: string]: JsonValue }
export type GateDecision = 'approve' | 'deny'

interface OrchRecord {
  id: string
  workspaceId: string
  createdAt: string
  updatedAt: string
}

export interface OrchRun extends OrchRecord {
  initiatorUserId: number
  title: string
  clientRunKey: string | null
  projectKey: string | null
  status: 'queued' | 'running' | 'succeeded' | 'failed' | 'canceled'
  budget: JsonObject | null
  summary: JsonObject | null
  result: JsonObject | null
  finishedAt: string | null
}

export interface OrchDispatch extends OrchRecord {
  runId: string
  taskId: string
  attempt: number
  nodeId: string
  provider: string
  sessionId: string | null
  worktreeId: string | null
  checkoutId?: string | null
  deliveryState?: string | null
  deliveryErrorCode?: string | null
  cwd?: string | null
  worktreePath?: string | null
  baseSha?: string | null
  status: string
  leaseExpiresAt: string | null
  startedAt: string | null
  endedAt: string | null
  errorCode: string | null
  result: JsonObject | null
}

export interface OrchTask extends OrchRecord {
  runId: string
  key: string
  title: string
  dependsOn: string[]
  provider: string | null
  isolation: string
  devWorkspaceId?: string | null
  workspaceGeneration?: number | null
  baseSha?: string | null
  status: string
  maxAttempts: number
  attempts: number
  payload: JsonValue
  result: JsonObject | null
  errorCode: string | null
  sessionId: string | null
  finishedAt: string | null
  dispatches: OrchDispatch[]
}

export interface OrchGate extends OrchRecord {
  runId: string
  taskId: string | null
  kind: string
  risk: string
  summary: string
  payload: JsonValue
  status: string
  decisionBy: number | null
  decisionNote: string | null
  expiresAt: string | null
  decidedAt: string | null
  result: JsonObject | null
}

export interface OrchRunDetail {
  run: OrchRun
  tasks: OrchTask[]
  gates: OrchGate[]
}

export interface OrchRetryResult {
  changed: boolean
  runId: string
  taskIds: string[]
}

const base = '/api/v1/fleet/orch'

function coreRoute() {
  const route = useFleetStore().coreWorkspaceRoute
  if (!route) throw new Error('Core 连接尚未就绪')
  return route
}

export async function listRuns(limit = 50, signal?: AbortSignal): Promise<OrchRun[]> {
  const { token, origin } = coreRoute()
  const query = new URLSearchParams({ limit: String(limit) })
  const { items } = await apiRequest<{ items: OrchRun[]; nextCursor: string | null }>(
    `${base}/runs?${query}`, { signal }, token, origin,
  )
  return items
}

export async function getRun(id: string, signal?: AbortSignal): Promise<OrchRunDetail> {
  const { token, origin } = coreRoute()
  return apiRequest<OrchRunDetail>(`${base}/runs/${encodeURIComponent(id)}`, { signal }, token, origin)
}

export async function cancelRun(id: string): Promise<void> {
  const { token, origin } = coreRoute()
  await apiResponse(`${base}/runs/${encodeURIComponent(id)}/cancel`, { method: 'POST' }, token, origin)
}

export async function retryRun(id: string): Promise<OrchRetryResult> {
  const { token, origin } = coreRoute()
  return apiRequest<OrchRetryResult>(`${base}/runs/${encodeURIComponent(id)}/retry`, { method: 'POST' }, token, origin)
}

export async function retryTask(id: string): Promise<OrchRetryResult> {
  const { token, origin } = coreRoute()
  return apiRequest<OrchRetryResult>(`${base}/tasks/${encodeURIComponent(id)}/retry`, { method: 'POST' }, token, origin)
}

export async function decideGate(id: string, decision: GateDecision, note?: string): Promise<void> {
  const { token, origin } = coreRoute()
  await apiResponse(`${base}/gates/${encodeURIComponent(id)}/decide`, {
    method: 'POST', body: JSON.stringify({ decision, note }),
  }, token, origin)
}

export async function answerWorkerQuestion(id: string, dispatchId: string, requestKey: string, answer: string): Promise<void> {
  const { token, origin } = coreRoute()
  await apiResponse(`${base}/gates/${encodeURIComponent(id)}/answer`, {
    method: 'POST', body: JSON.stringify({ dispatchId, requestKey, answer }),
  }, token, origin)
}
