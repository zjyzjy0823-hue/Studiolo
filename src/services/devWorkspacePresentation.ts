import type { AgentNode, ChatSession } from '../types/fleet'
import type { DevCheckout, DevProject, DevWorkspace } from './devWorkspaces'

type ProjectSession = Pick<ChatSession, 'projectKey' | 'projectName' | 'projectDirectory' | 'nodeId'>
type ProjectNode = Pick<AgentNode, 'id' | 'name' | 'status' | 'revokedAt'>
export type FleetRepo = { key: string; name: string; hosts: { nodeId: string; directory: string }[] }

export function observedFleetRepos(sessions: readonly ProjectSession[], nodes: readonly ProjectNode[]): FleetRepo[] {
  const available = new Set(nodes.filter(node => node.status !== 'revoked' && !node.revokedAt).map(node => node.id))
  const repos = new Map<string, { name: string; hosts: Map<string, { nodeId: string; directory: string }> }>()
  for (const session of sessions) {
    // Chat's folder:name fallback is a display grouping, never a durable Git identity.
    const key = session.projectKey
    const directory = session.projectDirectory?.trim()
    if (!key || !/^git:[0-9a-f]{64}$/.test(key) || !directory || !available.has(session.nodeId)) continue
    const name = session.projectName?.trim() || directory.replace(/[\\/]+$/, '').split(/[\\/]/).at(-1)
    if (!name) continue
    const group = repos.get(key) ?? { name, hosts: new Map() }
    group.hosts.set(`${session.nodeId}\0${directory}`, { nodeId: session.nodeId, directory })
    repos.set(key, group)
  }
  return [...repos].map(([key, repo]) => ({
    key, name: repo.name,
    hosts: [...repo.hosts.values()].sort((a, b) =>
      a.nodeId.localeCompare(b.nodeId) || a.directory.localeCompare(b.directory, 'zh-CN')),
  })).sort((a, b) => a.name.localeCompare(b.name, 'zh-CN') || a.key.localeCompare(b.key))
}

export function eligibleDevHosts<T extends ProjectNode>(nodes: readonly T[], project: Pick<DevProject, 'allowedNodeIds'>, repo?: FleetRepo) {
  const seen = new Set(repo?.hosts.map(host => host.nodeId))
  return nodes.filter(node => node.status !== 'revoked' && !node.revokedAt
    && (!project.allowedNodeIds.length || project.allowedNodeIds.includes(node.id)))
    .slice().sort((a, b) => (Number(seen.has(b.id)) - Number(seen.has(a.id)))
      || (Number(b.status === 'online') - Number(a.status === 'online'))
      || a.name.localeCompare(b.name, 'zh-CN'))
}

export function normalizedCommit(value: string): string | null {
  const normalized = value.trim().toLowerCase()
  return /^(?:[a-f0-9]{40}|[a-f0-9]{64})$/.test(normalized) ? normalized : null
}

export function createWorkspaceDraftKeys(next: () => string) {
  const keys = new Map<string, string>()
  return {
    key(intent: readonly string[]) {
      const group = JSON.stringify(intent)
      const existing = keys.get(group)
      if (existing) return existing
      const issued = next()
      keys.set(group, issued)
      return issued
    },
    clear() { keys.clear() },
  }
}

export function checkoutEvidence(checkout: DevCheckout, workspace: DevWorkspace) {
  const current = checkout.isCurrent && checkout.workspaceGeneration === workspace.generation
    && workspace.status === 'active'
  const label = {
    reserved: '已预留 · 尚未回报',
    ready: '已收到工作树回执',
    blocked: '节点报告阻塞',
    missing: '节点报告工作树缺失',
  }[checkout.state]
  return {
    current,
    label,
    dirty: checkout.dirty === true ? '有未提交改动'
      : checkout.dirty === false ? '未发现未提交改动' : '尚未检查改动',
  }
}

const errorMessages: Record<string, string> = {
  legacy_run_receipt_only: '旧版派工无法核对原请求，请打开原运行回执；不要换请求键重发。',
  run_idempotency_conflict: '此派工键已用于不同内容。请核对原运行回执，不要换键重发。',
  graph_revision_conflict: '行动图已改变，请刷新核对后再操作。',
  action_node_already_bound: '该节点已有派工，请刷新行动图查看原回执。',
  project_definition_conflict: '这个仓库已经登记，名称或配置不同。请使用已有项目。',
  workspace_create_conflict: '这次创建请求与已保存的内容不一致，请刷新后检查。',
  base_required: '请选择一个明确的基线提交。',
  base_mismatch: '实际提交与固定基线不一致，没有接受此回执。',
  node_not_found: '这个节点已撤销、移除，或不在当前 Core 账户下。',
  node_not_allowed_for_project: '这个项目不允许使用所选节点。',
  project_not_found: '项目已不存在，或不在当前 Core 账户下。',
  workspace_not_found: '工作区已不存在，或不在当前 Core 账户下。',
  stale_generation: '其他操作已更新工作区。请查看当前代数后重新确认，不会自动覆盖。',
  workspace_session_not_found: '找不到这个工作区的指定尝试。不会自动切到另一个会话。',
  workspace_generation_mismatch: '会话代数已变化，请重新读取同一次尝试。',
  invalid_cursor: '会话列表已经变化，请从第一页刷新。',
  workspace_archived: '工作区已归档。要恢复新任务，请开启新一代。',
  workspace_outbox_disabled: '当前 Core 未启用工作区持久派工。任务没有启动。',
  workspace_base_unpinned: '当前工作区没有固定提交。请先开启新一代。',
  workspace_project_mismatch: '用于派工的仓库和注册项目不一致。',
  host_provider_not_ready: '目标节点当前没有就绪的适配器，没有改投其他宿主。',
  host_capability_missing: '当前节点没有同时声明隔离工作树和持久派工能力。',
  workspace_repo_unverified: '节点未能确认源仓库身份。',
  opencode_model_unavailable: '节点不能使用已选模型，没有自动替换。',
  workspace_repo_mismatch: '源目录的实际 Git 身份与工作区不一致，没有启动任务。',
  dispatch_outcome_unknown: '节点结果不明，需要核对；没有自动重跑。',
  'Not Found': '当前 Core 未提供开发工作区接口，请确认连接的是支持 V2 的 Core。',
  'Endpoint requires Studiolo Core': '开发工作区需要连接 Studiolo Core，不能只用本机数据。',
}

export function devWorkspaceError(error: unknown): string {
  const message = error instanceof Error ? error.message : ''
  const code = error && typeof error === 'object' && 'code' in error && typeof error.code === 'string' ? error.code : ''
  return errorMessages[code || message] || message || '暂时无法访问开发工作区，请重试。'
}
