import type { DevProject, DevWorkspace, ExecutionHost } from './devWorkspaces'
import type { OrchRunDetail } from './orch'
import type { AgentNode, FleetModel } from '../types/fleet'
import { normalizedCommit, type FleetRepo } from './devWorkspacePresentation.ts'

export const TEST_PLAN_MODEL = 'opencode-go/deepseek-v4.1-flash'
const MODEL_ID = /^[A-Za-z0-9_.-]{1,64}\/[A-Za-z0-9_.:+/-]{1,160}$/

export interface BoundWorkspaceRunInput {
  clientRunKey: string
  title: string
  projectKey: string
  tasks: [{
    key: 'workspace-task'
    title: string
    provider: 'opencode'
    isolation: 'worktree'
    devWorkspaceId: string
    workspaceGeneration: number
    actionNodeId?: string
    graphRevision?: number
    baseSha: string
    payload: { nodeId: string; cwd: string; model: string; prompt: string }
  }]
}

// This is a preflight display, not a reservation. Core checks the actual socket again at delivery.
export function routeBlock(host: ExecutionHost | undefined, nodeId: string): string {
  if (!host || host.driver !== 'registered_node' || host.nodeId !== nodeId || host.provider !== 'opencode') {
    return '未找到项目允许的目标宿主。不会改投其他节点。'
  }
  switch (host.state) {
    case 'ready': return ''
    case 'offline': return '目标宿主当前不在线，不会改投其他节点。'
    case 'provider_not_ready': return '目标宿主的当前连接没有就绪的 OpenCode。'
    case 'capability_missing': return '当前宿主不支持完整的工作树隔离和持久派工。'
    default: return '未确认目标宿主能力，不能继续。'
  }
}

export function boundRunContext(workspace: DevWorkspace, project: DevProject, repo: FleetRepo | undefined, node: AgentNode | undefined, online: boolean) {
  const directories = [...new Set(repo?.hosts.filter(host => host.nodeId === workspace.desiredNodeId).map(host => host.directory))]
  const adapter = node?.adapters.find(entry => entry.provider === 'opencode')
  let blocked = ''
  if (workspace.status !== 'active') blocked = '已归档的工作区不能提交新任务。'
  else if (!workspace.desiredBaseSha || !normalizedCommit(workspace.desiredBaseSha)) blocked = '请先在新一代中固定完整提交 SHA。'
  else if (!repo || project.id !== workspace.projectId || project.repoKey !== repo.key || !directories.length) blocked = '期望节点尚未上报这个 Git 仓库。请从仓库目录打开一次 Agent 对话，再刷新。'
  else if (!online || node?.status !== 'online' || node.id !== workspace.desiredNodeId || node.revokedAt) blocked = '等待期望节点和 Fleet 在线。'
  else if (!adapter || adapter.status !== 'ready' || !['orch.worktree.v1', 'orch.dispatch.v2'].every(key => adapter.capabilities.includes(key))) blocked = '该节点的 OpenCode 没有声明工作树隔离与持久派工，不能降级为普通会话。'
  return { directories, blocked }
}

export function selectableOrchModels(models: readonly FleetModel[]) {
  return [...new Map(models.filter(model => !model.unavailable && MODEL_ID.test(model.id)).map(model => [model.id, model])).values()]
}

export function workspaceRunInput(
  workspace: DevWorkspace, project: DevProject, context: ReturnType<typeof boundRunContext>,
  draft: { key: string; title: string; prompt: string; directory: string; model: string }, models: readonly FleetModel[],
): BoundWorkspaceRunInput {
  const baseSha = normalizedCommit(workspace.desiredBaseSha ?? '')
  const title = draft.title.trim()
  const prompt = draft.prompt.trim()
  if (context.blocked) throw new Error(context.blocked)
  if (!baseSha || workspace.status !== 'active' || workspace.projectId !== project.id) throw new Error('工作区不再可用，请刷新。')
  if (!context.directories.includes(draft.directory)) throw new Error('请选择已核对的源仓库目录。')
  if (!selectableOrchModels(models).some(model => model.id === draft.model)) throw new Error('请选择节点目录中可用的确切模型。')
  if (!title || title.length > 200 || !prompt || prompt.length > 12000) throw new Error('请填写标题和任务要求。')
  return {
    clientRunKey: draft.key, title, projectKey: project.repoKey,
    tasks: [{
      key: 'workspace-task', title, provider: 'opencode', isolation: 'worktree',
      devWorkspaceId: workspace.id, workspaceGeneration: workspace.generation, baseSha,
      payload: { nodeId: workspace.desiredNodeId, cwd: draft.directory, model: draft.model, prompt },
    }],
  }
}

export function workspaceRunProgress(detail: OrchRunDetail | undefined, workspaceId: string, generation: number) {
  const task = detail?.tasks.find(row => row.devWorkspaceId === workspaceId && row.workspaceGeneration === generation)
  const attempt = task?.dispatches.reduce<NonNullable<typeof task>['dispatches'][number] | undefined>(
    (current, item) => !current || item.attempt > current.attempt ? item : current, undefined,
  )
  const code = attempt?.deliveryErrorCode || attempt?.errorCode || task?.errorCode
  const done = ['succeeded', 'failed', 'canceled', 'skipped'].includes(task?.status ?? '')
  if (code === 'dispatch_outcome_unknown' || attempt?.deliveryState === 'unknown') {
    return { message: '结果待核对，未确认启动或完成。', done, code }
  }
  if (task?.status === 'succeeded') return { message: 'Core 已收到任务完成回报。', done, code }
  if (task?.status === 'failed' || task?.status === 'skipped') return { message: 'Core 报告任务未完成。', done, code }
  if (task?.status === 'canceled') return { message: 'Core 已取消任务。', done, code }
  if (attempt?.startedAt) return { message: 'Core 已收到运行开始回执。', done, code }
  if (attempt?.worktreePath) return { message: '工作树已准备，尚无运行开始回执。', done, code }
  return { message: 'Core 已登记任务，尚未确认 Agent 启动。', done, code }
}
