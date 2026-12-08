import type { DevCheckout, DevWorkspace } from './devWorkspaces'
import type { OrchDispatch } from './orch'
import { validPlanDependencies } from './devPlanDraft.ts'

/** Editor input only: execution state and receipt identifiers are Core-owned. */
export interface GraphDraftNode {
  id: string
  title: string
  prompt: string
  acceptanceCriteria: string[]
  dependsOn: string[]
  agentProvider: string | null
  model: string | null
  sourceTicketId: string | null
}
export interface GraphAttempt {
  dispatchId: string
  checkoutId: string | null
  attempt: number
  state: string
  startedAt: string | null
  receiptReceived: boolean
  headSha: string | null
}
export interface GraphNode extends GraphDraftNode {
  state: 'draft' | 'accepted' | 'worktree_ready' | 'running' | 'succeeded' | 'failed' | 'canceled' | 'unknown'
  runId: string | null
  taskId: string | null
  attempts: GraphAttempt[]
}
export interface WorkspaceGraph {
  workspaceId: string
  generation: number
  revision: number
  nodes: GraphNode[]
}

export function editableGraphNode(n: GraphDraftNode): GraphDraftNode {
  return {
    id: n.id, title: n.title, prompt: n.prompt, acceptanceCriteria: [...n.acceptanceCriteria],
    dependsOn: [...n.dependsOn], agentProvider: n.agentProvider, model: n.model, sourceTicketId: n.sourceTicketId,
  }
}

export function nextGraphNodes(nodes: GraphNode[], next: GraphDraftNode | string) {
  const id = typeof next === 'string' ? next : next.id
  const prior = nodes.find(n => n.id === id)
  if (prior && (prior.runId || prior.state !== 'draft')) throw new Error('已经派工的节点不能修改。')
  const result = nodes.filter(n => n.id !== id).map(editableGraphNode)
  if (typeof next !== 'string') {
    const at = nodes.findIndex(n => n.id === id)
    result.splice(at < 0 ? result.length : at, 0, editableGraphNode(next))
  }
  if (!validPlanDependencies(result)) throw new Error('前置节点不存在、重复或构成循环。请先调整依赖。')
  return result
}

/** Never infer dependency from display position/time. Depth controls layout only. */
export function graphPositions(nodes: Pick<GraphNode, 'id' | 'dependsOn'>[]) {
  const byId = new Map(nodes.map(n => [n.id, n]))
  const levels = new Map<string, number>()
  const rows = new Map<number, number>()
  function depth(id: string, seen = new Set<string>()): number {
    if (levels.has(id)) return levels.get(id)!
    if (seen.has(id) || !byId.has(id)) return 0
    const n = byId.get(id)!
    const branch = new Set(seen).add(id)
    const d = n.dependsOn.length ? 1 + Math.max(...n.dependsOn.map(p => depth(p, branch))) : 0
    levels.set(id, d)
    return d
  }
  return nodes.map(n => {
    const d = depth(n.id)
    const r = rows.get(d) ?? 0
    rows.set(d, r + 1)
    return { id: n.id, x: 320 + 190 * d, y: 115 + 85 * r, from: n.dependsOn.filter(p => byId.has(p)).map(p => 'graph:' + p) }
  })
}

/** All independently supplied identifiers must agree; never return a nearby checkout. */
export function exactCheckout(checkouts: DevCheckout[], workspace: Pick<DevWorkspace, 'id' | 'workspaceId'>,
  target?: { dispatchId: string; checkoutId?: string | null; workspaceGeneration: number } | null) {
  if (!target?.dispatchId || !target.checkoutId) return null
  return checkouts.find(c => c.id === target.checkoutId && c.dispatchId === target.dispatchId &&
    c.devWorkspaceId === workspace.id && c.workspaceId === workspace.workspaceId &&
    c.workspaceGeneration === target.workspaceGeneration) ?? null
}

export function executionFacts(attempt?: Pick<OrchDispatch, 'startedAt' | 'status'> | null, graphAttempt?: GraphAttempt | null) {
  // Core can synthesize a canceled/failed dispatch on lease expiry or delivery failure.
  // Only the graph's authenticated Node receipt projection can confirm a final report.
  return { started: Boolean(graphAttempt?.startedAt || attempt?.startedAt), receipt: graphAttempt?.receiptReceived === true }
}

export function confirmedDispatchKey(workspaceId: string, generation: number, nodeId: string) {
  // Stable across refresh and devices, never a function of editable text or wall time.
  return 'graph:' + workspaceId + ':' + generation + ':' + nodeId
}
