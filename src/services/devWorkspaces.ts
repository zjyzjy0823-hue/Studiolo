import { apiRequest } from '../api/client'
import { checkedPlan } from './devPlanDraft'
import type { BoundWorkspaceRunInput } from './devWorkspaceRun'
import type { OrchRun, OrchRunDetail } from './orch'
import type { GraphDraftNode, WorkspaceGraph } from './devWorkspaceGraph'

export type DevWorkspaceCore = { token: string; origin: string }
export type PageResult<T> = { items: T[]; nextCursor: string | null }

export interface DevProject {
  id: string
  workspaceId: string
  repoKey: string
  name: string
  defaultBaseRef: string | null
  allowedNodeIds: string[]
  createdAt: string
}

export interface DevWorkspace {
  latestRunSummary?: { runId: string | null; stage: string; activeNodeCount: number; totalNodeCount: number; updatedAt: string | null } | null
  id: string
  workspaceId: string
  projectId: string
  clientKey: string
  name: string
  pathPolicy: 'worktree'
  generation: number
  desiredNodeId: string
  desiredBaseRef: string | null
  desiredBaseSha: string | null
  status: 'active' | 'archived'
  createdAt: string
  updatedAt: string
  archivedAt: string | null
}

export interface DevCheckout {
  id: string
  workspaceId: string
  devWorkspaceId: string
  workspaceGeneration: number
  dispatchId: string
  nodeId: string
  desiredBaseRef: string | null
  desiredBaseSha: string | null
  state: 'reserved' | 'ready' | 'blocked' | 'missing'
  observationSeq: number
  worktreeId: string | null
  worktreePath: string | null
  cwd: string | null
  baseSha: string | null
  headSha: string | null
  dirty: boolean | null
  observedAt: string | null
  createdAt: string
  isCurrent: boolean
}

export interface WorkspaceIntent {
  desiredNodeId: string
  desiredBaseSha: string
}

export interface NewWorkspace extends WorkspaceIntent {
  projectId: string
  clientKey: string
  name: string
}

type Pagination = { cursor?: string | null; signal?: AbortSignal }
const base = '/api/v1/fleet/dev'

function page<T>(core: DevWorkspaceCore, path: string, options: Pagination, filters: Record<string, string> = {}) {
  const params = new URLSearchParams({ limit: '50', ...filters })
  if (options.cursor) params.set('cursor', options.cursor)
  return apiRequest<PageResult<T>>(`${base}${path}?${params}`, { signal: options.signal }, core.token, core.origin)
}

function post<T>(core: DevWorkspaceCore, path: string, payload: object, signal?: AbortSignal) {
  return apiRequest<T>(`${base}${path}`, { method: 'POST', body: JSON.stringify(payload), signal }, core.token, core.origin)
}

export function listDevProjects(core: DevWorkspaceCore, options: Pagination = {}) {
  return page<DevProject>(core, '/projects', options)
}

export function createDevProject(core: DevWorkspaceCore, data: { repoKey: string; name: string }, signal?: AbortSignal) {
  return post<DevProject>(core, '/projects', data, signal)
}

export interface ExecutionHost {
  driver: 'registered_node'
  nodeId: string
  name: string
  platform: string
  provider: 'opencode' | 'codex' | 'hermes' | 'openclaw' | 'antigravity'
  state: 'offline' | 'provider_not_ready' | 'capability_missing' | 'ready'
  missingCapabilities: string[]
}

export function listExecutionHosts(
  core: DevWorkspaceCore, projectId: string, provider: ExecutionHost['provider'],
  options: Pagination & { nodeId?: string } = {},
) {
  return page<ExecutionHost>(core, `/projects/${encodeURIComponent(projectId)}/execution-hosts`, options, {
    provider, ...(options.nodeId ? { nodeId: options.nodeId } : {}),
  })
}

export function listDevWorkspaces(
  core: DevWorkspaceCore, projectId: string, includeArchived: boolean, options: Pagination = {},
) {
  return page<DevWorkspace>(core, '/workspaces', options, { projectId, includeArchived: String(includeArchived) })
}

export function getDevWorkspace(core: DevWorkspaceCore, workspaceId: string, signal?: AbortSignal) {
  return apiRequest<DevWorkspace>(`${base}/workspaces/${encodeURIComponent(workspaceId)}`, { signal }, core.token, core.origin)
}

export function getWorkspaceGraph(core: DevWorkspaceCore, id: string, generation: number, signal?: AbortSignal) {
  return apiRequest<WorkspaceGraph>(`${base}/workspaces/${encodeURIComponent(id)}/graph?generation=${generation}`,
    { signal, cache: 'no-store' }, core.token, core.origin)
}
export function putWorkspaceGraph(core: DevWorkspaceCore, id: string, generation: number, expectedRevision: number,
  nodes: GraphDraftNode[], signal?: AbortSignal) {
  return apiRequest<WorkspaceGraph>(`${base}/workspaces/${encodeURIComponent(id)}/graph`,
    { method: 'PUT', body: JSON.stringify({ generation, expectedRevision, nodes }), signal }, core.token, core.origin)
}

export async function generateDevPlanDraft(core: DevWorkspaceCore, workspaceId: string, goal: string, signal?: AbortSignal) {
  return checkedPlan(await post<unknown>(core, `/workspaces/${encodeURIComponent(workspaceId)}/plan-drafts`, { goal: goal.trim() }, signal))
}

export function createDevWorkspace(core: DevWorkspaceCore, data: NewWorkspace, signal?: AbortSignal) {
  return post<DevWorkspace>(core, '/workspaces', { ...data, pathPolicy: 'worktree' }, signal)
}

export function listDevCheckouts(core: DevWorkspaceCore, workspaceId: string, options: Pagination & { dispatchId?: string } = {}) {
  return page<DevCheckout>(core, `/workspaces/${encodeURIComponent(workspaceId)}/checkouts`, options,
    options.dispatchId ? { dispatchId: options.dispatchId } : {})
}

export function archiveDevWorkspace(core: DevWorkspaceCore, workspaceId: string, expectedGeneration: number, signal?: AbortSignal) {
  return post<DevWorkspace>(core, `/workspaces/${encodeURIComponent(workspaceId)}/archive`, { expectedGeneration }, signal)
}

export function renewDevWorkspace(
  core: DevWorkspaceCore, workspaceId: string, expectedGeneration: number, intent: WorkspaceIntent, signal?: AbortSignal,
) {
  return post<DevWorkspace>(core, `/workspaces/${encodeURIComponent(workspaceId)}/renew`, { expectedGeneration, ...intent }, signal)
}

export function createBoundDevRun(core: DevWorkspaceCore, body: BoundWorkspaceRunInput, signal?: AbortSignal) {
  return apiRequest<OrchRun>('/api/v1/fleet/orch/runs', {
    method: 'POST', body: JSON.stringify(body), signal,
  }, core.token, core.origin)
}

export function getBoundDevRun(core: DevWorkspaceCore, runId: string, signal?: AbortSignal) {
  return apiRequest<OrchRunDetail>(`/api/v1/fleet/orch/runs/${encodeURIComponent(runId)}`, { signal }, core.token, core.origin)
}

export interface WorkspaceSession {
  dispatchId: string
  checkoutId: string
  workspaceGeneration: number
  nodeId: string
  provider: string
  sessionId: string
  taskTitle: string
  runId: string
  attempt: number
  dispatchStatus: string
  createdAt: string
  archiveOnlyReason: string | null
}

export interface WorkspaceSessionRead {
  session: WorkspaceSession
  source: 'node' | 'core' | 'none'
  reason: string | null
  epoch: string | null
  lastSeq: number | null
  messages: { role: 'user' | 'assistant' | 'system'; text: string }[]
}

export function getDevProject(core: DevWorkspaceCore, id: string, signal?: AbortSignal) {
  return apiRequest<DevProject>(`${base}/projects/${encodeURIComponent(id)}`, { signal }, core.token, core.origin)
}

function sessionPath(workspaceId: string, dispatchId?: string) {
  return `/workspaces/${encodeURIComponent(workspaceId)}/sessions${dispatchId ? '/' + encodeURIComponent(dispatchId) : ''}`
}

export function listWorkspaceSessions(core: DevWorkspaceCore, workspaceId: string, options: Pagination = {}) {
  return page<WorkspaceSession>(core, sessionPath(workspaceId), options)
}

export function getWorkspaceSession(core: DevWorkspaceCore, workspaceId: string, id: string, signal?: AbortSignal) {
  return apiRequest<WorkspaceSession>(`${base}${sessionPath(workspaceId, id)}`, { signal }, core.token, core.origin)
}

export function readWorkspaceSession(core: DevWorkspaceCore, workspaceId: string, ref: WorkspaceSession,
  source: 'node' | 'archive', signal?: AbortSignal) {
  return post<WorkspaceSessionRead>(core, `${sessionPath(workspaceId, ref.dispatchId)}/read`,
    { workspaceGeneration: ref.workspaceGeneration, source }, signal)
}

function parseSessionUuid(value: string | null): string {
  return value && /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/i.test(value) ? value.toLowerCase() : ''
}

export function devWorkspaceLocation(search = window.location.search) {
  const query = new URLSearchParams(search)
  const workspaceId = parseSessionUuid(query.get('workspace'))
  const dispatchId = workspaceId ? parseSessionUuid(query.get('session')) : ''
  const rawGen = query.get('generation') ?? ''
  const generation = /^\d{1,9}$/.test(rawGen) ? Number(rawGen) : 0
  return { workspaceId, dispatchId, ...(dispatchId && generation > 0 ? { generation } : {}) }
}

export function setDevWorkspaceLocation(workspaceId: string, dispatchId = '', generation?: number) {
  const url = new URL(window.location.href)
  if (workspaceId) url.searchParams.set('workspace', workspaceId)
  else url.searchParams.delete('workspace')
  if (workspaceId && dispatchId) url.searchParams.set('session', dispatchId)
  else url.searchParams.delete('session')
  if (workspaceId && dispatchId && generation && Number.isSafeInteger(generation) && generation > 0) {
    url.searchParams.set('generation', String(generation))
  } else url.searchParams.delete('generation')
  window.history.replaceState(window.history.state, '', url)
}
