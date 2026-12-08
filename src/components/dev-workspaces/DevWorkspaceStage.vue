<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, shallowRef, watch } from 'vue'
import OpusIcon from '../ui/OpusIcon.vue'
import DevWorkspaceAgentCanvas, { type CanvasNode, type CanvasNodeStatus } from './DevWorkspaceAgentCanvas.vue'
import DevWorkspaceInspector from './DevWorkspaceInspector.vue'
import DevWorkspacePlanDraft from './DevWorkspacePlanDraft.vue'
import DevWorkspaceTerminal from './DevWorkspaceTerminal.vue'
import { ApiError } from '../../api/client'
import { desktopPlatform } from '../../desktop/platform'
import { createRequestId, useFleetStore } from '../../stores/fleet'
import {
  createBoundDevRun, devWorkspaceLocation, getBoundDevRun, getWorkspaceSession, listExecutionHosts,
  listWorkspaceSessions, readWorkspaceSession, setDevWorkspaceLocation,
  type DevCheckout, type DevProject, type DevWorkspace, type WorkspaceSession, type WorkspaceSessionRead,
} from '../../services/devWorkspaces'
import { createWorkspaceDraftKeys, devWorkspaceError, type FleetRepo } from '../../services/devWorkspacePresentation'
import {
  boundRunContext, routeBlock, selectableOrchModels, TEST_PLAN_MODEL, workspaceRunInput, workspaceRunProgress,
  type BoundWorkspaceRunInput,
} from '../../services/devWorkspaceRun'
import { draftAttempts, taskPrompt, type DevPlanTask } from '../../services/devPlanDraft'
import type { OrchRunDetail } from '../../services/orch'
import { clearStagedInboxTicket, stagedInboxTicket } from '../../services/devHandoff'

const props = defineProps<{
  project: DevProject
  workspace: DevWorkspace
  repo?: FleetRepo
  checkouts: DevCheckout[]
  checkoutLoading: boolean
  checkoutError: string
  receiptRevision: number
}>()

const emit = defineEmits<{
  back: []
  action: [message: string]
  evidenceChanged: []
  refreshCheckouts: []
  renew: []
  archive: []
}>()

const fleet = useFleetStore()
const core = computed(() => fleet.coreWorkspaceRoute)
const showWebTerminal = desktopPlatform() === 'web'
const node = computed(() => fleet.nodes.find(item => item.id === props.workspace.desiredNodeId))
const runContext = computed(() =>
  boundRunContext(props.workspace, props.project, props.repo, node.value, fleet.wsState === 'online'),
)

// 顶栏状态
const copiedSha = ref(false)
const menuOpen = ref(false)
let copyShaTimer: ReturnType<typeof setTimeout> | undefined

// 代数筛选（默认当前代）
const viewGeneration = ref(props.workspace.generation)
const availableGenerations = computed(() => {
  const gens = new Set<number>([props.workspace.generation])
  for (const s of sessions.value) gens.add(s.workspaceGeneration)
  for (const c of props.checkouts) gens.add(c.workspaceGeneration)
  return [...gens].sort((a, b) => b - a)
})

// 会话列表与读取（真实后端）
const sessions = ref<WorkspaceSession[]>([])
const sessionsLoading = ref(false)
const sessionsError = ref('')
const sessionRead = ref<WorkspaceSessionRead | null>(null)
const sessionReadLoading = ref(false)
const sessionReadError = ref('')
const readFrom = ref<'node' | 'archive'>('node')
const primaryView = ref<'chat' | 'terminal'>('chat')
let sessionsCtrl: AbortController | undefined
let readCtrl: AbortController | undefined

const reasonText: Record<string, string> = {
  archived: '工作区已经归档。',
  old_generation: '这是旧代会话，不再读取节点。',
  superseded: '同一任务已有更新的尝试。',
  checkout_unavailable: 'Core 未能确认该次的工作树回执。',
  node_removed: '节点已移除或撤销。',
  identity_conflict: '记录的会话归属冲突，未读取正文。',
  session_deleted: '会话已删除。',
  node_offline: '原节点未连接。',
  node_connection_changed: '节点连接已经更换，未使用旧连接返回的数据。',
  node_snapshot_unavailable: '节点未提供可验证的快照，可能是旧版节点或尚未写入记录。',
  binding_changed: '工作树或会话归属已经变化。',
  no_archive: 'Core 暂未保留这次尝试的正文。',
}

// 派工草稿与运行状态（完整复用 DevWorkspaceRunPanel 的安全守卫）
const plannerRef = ref<InstanceType<typeof DevWorkspacePlanDraft>>()
const showDraftNode = ref(Boolean(stagedInboxTicket.value))
const stagedPlan = ref<{ id: string; revision: number; clientRunKey: string; recommendedModel: string | null }>()
const attempted = draftAttempts<BoundWorkspaceRunInput>()
const lastAttempt = shallowRef<BoundWorkspaceRunInput>()
const draftTitle = ref(stagedInboxTicket.value?.title ?? '')
const draftPrompt = ref(composeInboxPrompt())
const draftDirectory = ref('')
const draftModel = ref('')
const draftSaving = ref(false)
const draftFormError = ref('')
const catalogError = ref('')
const catalogPending = ref(false)
const modelInventory = computed(() => fleet.catalogs[`${props.workspace.desiredNodeId}::opencode`])
const catalogBefore = shallowRef<typeof modelInventory.value>()
const confirmedCatalog = computed(() =>
  modelInventory.value && modelInventory.value !== catalogBefore.value ? modelInventory.value : undefined,
)
const modelOptions = computed(() => selectableOrchModels(confirmedCatalog.value?.models ?? []))
const idempotency = createWorkspaceDraftKeys(createRequestId)

const activeSubmission = ref<{ id: string; title: string; model: string; workspaceId: string; generation: number }>()
const activeRunDetail = ref<OrchRunDetail>()
const activeRunLoading = ref(false)
const activeRunReadError = ref('')

let modelTimer: ReturnType<typeof setTimeout> | undefined
let pollTimer: ReturnType<typeof setTimeout> | undefined
let writeCtrl: AbortController | undefined
let runReadCtrl: AbortController | undefined

const activeRunProgress = computed(() =>
  activeSubmission.value
    ? workspaceRunProgress(activeRunDetail.value, activeSubmission.value.workspaceId, activeSubmission.value.generation)
    : undefined,
)

const activeRunTask = computed(() =>
  activeSubmission.value
    ? activeRunDetail.value?.tasks.find(
      row => row.devWorkspaceId === activeSubmission.value!.workspaceId
        && row.workspaceGeneration === activeSubmission.value!.generation,
    )
    : undefined,
)

const activeRunStatusForInspector = computed(() => {
  if (selectedNodeId.value !== 'active-run' || !activeSubmission.value) return null
  const task = activeRunTask.value
  const attempt = task?.dispatches.reduce<NonNullable<typeof task>['dispatches'][number] | undefined>(
    (cur, item) => (!cur || item.attempt > cur.attempt ? item : cur),
    undefined,
  )
  const code = activeRunProgress.value?.code
  const unknown = code === 'dispatch_outcome_unknown' || attempt?.deliveryState === 'unknown'
  const failed = ['failed', 'canceled', 'skipped'].includes(task?.status ?? '')
  const succeeded = task?.status === 'succeeded'
  return {
    id: activeSubmission.value.id,
    model: activeSubmission.value.model,
    message: activeRunProgress.value?.message ?? 'Core 已登记任务，尚未确认 Agent 启动。',
    code: code ?? undefined,
    accepted: true,
    started: Boolean(attempt?.startedAt || succeeded || failed),
    receiptReady: Boolean(succeeded || failed || attempt?.worktreePath),
    failed,
    unknown,
  }
})

function composeInboxPrompt(): string {
  const t = stagedInboxTicket.value
  if (!t) return ''
  const parts: string[] = []
  if (t.rationale) parts.push(`背景与动机：\n${t.rationale}`)
  if (t.description) parts.push(`详细说明：\n${t.description}`)
  parts.push(`关联工单：${t.href}`)
  return parts.join('\n\n')
}

function shortLabel(text: string, max = 9): string {
  const clean = text.trim()
  if (clean.length <= max) return clean
  return clean.slice(0, max - 1) + '…'
}

function sessionCanvasStatus(s: WorkspaceSession): CanvasNodeStatus {
  const st = (s.dispatchStatus || '').toLowerCase()
  if (['succeeded', 'completed'].includes(st)) return 'done'
  if (['failed', 'canceled', 'skipped', 'error'].includes(st)) return 'failed'
  if (['unknown'].includes(st)) return 'unknown'
  if (['running', 'started', 'dispatched'].includes(st)) return 'running'
  return 'accepted'
}

function activeRunCanvasStatus(): CanvasNodeStatus {
  const task = activeRunTask.value
  const code = activeRunProgress.value?.code
  if (code === 'dispatch_outcome_unknown') return 'unknown'
  if (task?.status === 'succeeded') return 'done'
  if (task?.status === 'failed' || task?.status === 'canceled' || task?.status === 'skipped') return 'failed'
  const attempt = task?.dispatches.at(-1)
  if (attempt?.startedAt) return 'running'
  if (attempt?.worktreePath) return 'worktree_ready'
  return 'accepted'
}

const generationSessions = computed(() =>
  sessions.value
    .filter(s => s.workspaceGeneration === viewGeneration.value)
    .slice()
    .sort((a, b) => Date.parse(a.createdAt) - Date.parse(b.createdAt)),
)

// 构建真实的多 Agent 行动画布节点（按类型区分形状，Agent 节点使用真实头像）
const canvasNodes = computed<CanvasNode[]>(() => {
  const list: CanvasNode[] = []
  const ticket = stagedInboxTicket.value
  const sourceId = 'source'
  const baseY = 115

  list.push({
    id: sourceId,
    role: 'source',
    label: ticket ? ticket.title : '工作区基线提交',
    shortLabel: ticket ? shortLabel(ticket.title, 10) : '基线提交',
    subtitle: ticket ? '工单草稿' : (props.workspace.desiredBaseSha?.slice(0, 7) || '未固定'),
    status: 'done',
    x: 118,
    y: baseY,
    from: [],
  })

  // 已登记的真实会话节点（按最多 3 行网格水平排布）
  const genSessions = generationSessions.value
  const sessionIds: string[] = []
  const rowCount = Math.min(3, Math.max(1, genSessions.length))
  const rowGap = 94
  const startY = baseY - ((rowCount - 1) * rowGap) / 2

  genSessions.forEach((s, idx) => {
    const col = Math.floor(idx / rowCount)
    const row = idx % rowCount
    const nid = `session:${s.dispatchId}`
    sessionIds.push(nid)
    list.push({
      id: nid,
      role: 'agent',
      label: s.taskTitle || `尝试 #${s.attempt}`,
      shortLabel: shortLabel(s.taskTitle || `尝试 #${s.attempt}`, 8),
      provider: s.provider,
      status: sessionCanvasStatus(s),
      x: 340 + col * 200,
      y: startY + row * rowGap,
      from: col === 0 ? [sourceId] : [sessionIds[(col - 1) * rowCount + Math.min(row, rowCount - 1)]],
    })
  })

  const maxSessionX = list.reduce((m, n) => Math.max(m, n.x), 118)
  const tailParents = sessionIds.length
    ? sessionIds.slice(-Math.min(rowCount, sessionIds.length))
    : [sourceId]

  // 正在提交的实时运行节点（若尚未同步进 sessions 列表）
  const activeRunSynced = activeSubmission.value
    && genSessions.some(s => s.runId === activeSubmission.value!.id)
  let nextColX = sessionIds.length ? maxSessionX + 185 : 330

  if (activeSubmission.value && viewGeneration.value === props.workspace.generation && !activeRunSynced) {
    list.push({
      id: 'active-run',
      role: 'agent',
      label: activeSubmission.value.title,
      shortLabel: shortLabel(activeSubmission.value.title, 8),
      provider: 'opencode',
      status: activeRunCanvasStatus(),
      x: nextColX,
      y: baseY,
      from: tailParents,
    })
    nextColX += 185
  }

  // 待提交的草稿节点（手动点击「准备任务」、从开发工单带入、或 Hermes 草案预填）
  if (showDraftNode.value && props.workspace.status === 'active' && viewGeneration.value === props.workspace.generation) {
    if (stagedPlan.value) {
      list.push({
        id: 'planner',
        role: 'planner',
        label: 'Hermes 规划草案',
        shortLabel: 'Hermes',
        provider: 'hermes',
        status: 'done',
        x: nextColX,
        y: baseY,
        from: [sourceId],
      })
      nextColX += 165
      list.push({
        id: 'draft',
        role: 'draft',
        label: draftTitle.value.trim() || `草案 ${stagedPlan.value.id}`,
        shortLabel: shortLabel(draftTitle.value.trim() || stagedPlan.value.id, 8),
        provider: 'opencode',
        status: 'draft',
        x: nextColX,
        y: baseY,
        from: ['planner'],
      })
    } else {
      list.push({
        id: 'draft',
        role: 'draft',
        label: draftTitle.value.trim() || '待派工任务',
        shortLabel: shortLabel(draftTitle.value.trim() || '准备任务', 8),
        provider: 'opencode',
        status: 'draft',
        x: nextColX,
        y: baseY,
        from: tailParents,
      })
    }
  }

  return list
})

const selectedNodeId = ref<string>(showDraftNode.value ? 'draft' : 'source')

const selectedNode = computed(() =>
  canvasNodes.value.find(n => n.id === selectedNodeId.value) ?? canvasNodes.value[0] ?? null,
)

const selectedSession = computed<WorkspaceSession | null>(() => {
  if (!selectedNodeId.value.startsWith('session:')) return null
  const dispatchId = selectedNodeId.value.slice('session:'.length)
  return sessions.value.find(s => s.dispatchId === dispatchId) ?? null
})

function selectCanvasNode(id: string) {
  selectedNodeId.value = id
  primaryView.value = 'chat'
  if (id.startsWith('session:')) {
    const dispatchId = id.slice('session:'.length)
    setDevWorkspaceLocation(props.workspace.id, dispatchId)
    readFrom.value = 'node'
    void recoverSession(dispatchId)
  } else {
    setDevWorkspaceLocation(props.workspace.id)
    if (id === 'draft') {
      ensureDraftDefaults()
    }
  }
}

function ensureDraftDefaults() {
  if (!draftDirectory.value && runContext.value.directories.length === 1) {
    draftDirectory.value = runContext.value.directories[0]
  }
  if (!confirmedCatalog.value && !catalogPending.value && !runContext.value.blocked) {
    requestModelCatalog()
  }
}

function openDraftNode(task?: DevPlanTask, revision = 0, clientRunKey = '') {
  if (props.workspace.status !== 'active') return
  viewGeneration.value = props.workspace.generation
  showDraftNode.value = true
  draftFormError.value = ''
  if (task && clientRunKey) {
    lastAttempt.value = attempted.previous(clientRunKey)
    stagedPlan.value = { id: task.id, revision, clientRunKey, recommendedModel: task.recommendation.model }
    draftTitle.value = task.title
    draftPrompt.value = taskPrompt(task)
  } else if (!task) {
    stagedPlan.value = undefined
    lastAttempt.value = undefined
    if (stagedInboxTicket.value && !draftTitle.value.trim()) {
      draftTitle.value = stagedInboxTicket.value.title
      draftPrompt.value = composeInboxPrompt()
    }
  }
  draftDirectory.value = runContext.value.directories.length === 1 ? runContext.value.directories[0] : draftDirectory.value
  selectedNodeId.value = 'draft'
  if (!runContext.value.blocked) requestModelCatalog()
}

function discardDraftNode() {
  showDraftNode.value = false
  stagedPlan.value = undefined
  lastAttempt.value = undefined
  draftFormError.value = ''
  if (stagedInboxTicket.value) clearStagedInboxTicket()
  selectedNodeId.value = generationSessions.value.length
    ? `session:${generationSessions.value[generationSessions.value.length - 1].dispatchId}`
    : 'source'
}

function requestModelCatalog() {
  draftModel.value = ''
  catalogBefore.value = modelInventory.value
  catalogError.value = ''
  if (modelTimer) clearTimeout(modelTimer)
  catalogPending.value = !runContext.value.blocked && fleet.requestModels(props.workspace.desiredNodeId, 'opencode')
  if (!catalogPending.value) {
    catalogError.value = runContext.value.blocked || '无法请求模型目录，请检查节点与 Fleet 连接。'
    return
  }
  modelTimer = setTimeout(() => {
    catalogPending.value = false
    if (!confirmedCatalog.value) catalogError.value = '节点尚未回报模型目录，可以重试。'
  }, 10_000)
}

watch(confirmedCatalog, value => {
  if (!value) return
  if (modelTimer) clearTimeout(modelTimer)
  catalogPending.value = false
  if (!modelOptions.value.length) catalogError.value = value.message || '此节点没有可确认的 OpenCode 模型，不能提交。'
})

function restoreAttempt() {
  const previous = lastAttempt.value?.tasks[0]
  if (!previous) return
  draftTitle.value = previous.title
  draftPrompt.value = previous.payload.prompt
  draftDirectory.value = previous.payload.cwd
  draftModel.value = modelOptions.value.some(option => option.id === previous.payload.model) ? previous.payload.model : ''
  draftFormError.value = ''
}

async function submitRun() {
  const route = core.value
  const workspace = props.workspace
  if (!route || draftSaving.value) return
  draftFormError.value = ''
  const request = writeCtrl = new AbortController()
  const current = () => core.value === route && writeCtrl === request && !request.signal.aborted && props.workspace.id === workspace.id
  draftSaving.value = true
  let firstStagedPost: string | undefined
  try {
    if (stagedPlan.value?.recommendedModel && draftModel.value !== stagedPlan.value.recommendedModel) {
      throw new Error('所选模型与这条草案推荐不符，不会替换为其他模型。')
    }
    const body = workspaceRunInput(workspace, props.project, runContext.value, {
      key: stagedPlan.value?.clientRunKey
        || idempotency.key([
          workspace.id, String(workspace.generation), draftDirectory.value, draftModel.value,
          draftTitle.value.trim(), draftPrompt.value.trim(),
        ]),
      title: draftTitle.value,
      prompt: draftPrompt.value,
      directory: draftDirectory.value,
      model: draftModel.value,
    }, modelOptions.value)

    const routes = await listExecutionHosts(route, workspace.projectId, 'opencode', {
      nodeId: workspace.desiredNodeId, signal: request.signal,
    })
    if (!current()) return
    if (props.workspace.status !== 'active' || props.workspace.generation !== body.tasks[0].workspaceGeneration
      || props.workspace.desiredNodeId !== body.tasks[0].payload.nodeId) {
      throw new Error('工作区在宿主核对期间已变化，请重新打开任务。')
    }
    const blocked = routeBlock(routes.items.find(host => host.nodeId === workspace.desiredNodeId), workspace.desiredNodeId)
    if (blocked) throw new Error(blocked)
    if (stagedPlan.value) {
      if (!attempted.previous(body.clientRunKey)) firstStagedPost = body.clientRunKey
      attempted.bind(body)
    }

    const run = await createBoundDevRun(route, body, request.signal)
    if (!current()) return
    activeRunDetail.value = undefined
    activeSubmission.value = {
      id: run.id,
      title: run.title,
      model: body.tasks[0].payload.model,
      workspaceId: workspace.id,
      generation: body.tasks[0].workspaceGeneration,
    }
    if (stagedPlan.value) {
      plannerRef.value?.markSubmitted(stagedPlan.value.revision, stagedPlan.value.id, run.id)
      attempted.forget(stagedPlan.value.clientRunKey)
    }
    if (stagedInboxTicket.value) clearStagedInboxTicket()
    lastAttempt.value = undefined
    stagedPlan.value = undefined
    showDraftNode.value = false
    draftTitle.value = ''
    draftPrompt.value = ''
    idempotency.clear()
    selectedNodeId.value = 'active-run'
    emit('action', run.status === 'failed' ? 'Core 已返回失败，正在读取原因。' : 'Core 已登记任务，等待节点回执。')
    void refreshActiveRun(15)
  } catch (error) {
    if (current()) {
      if (firstStagedPost && error instanceof ApiError && [400, 401, 403, 404, 409, 422].includes(error.status)) {
        attempted.forget(firstStagedPost)
      }
      lastAttempt.value = stagedPlan.value ? attempted.previous(stagedPlan.value.clientRunKey) : undefined
      draftFormError.value = devWorkspaceError(error)
    }
  } finally {
    if (current()) draftSaving.value = false
  }
}

async function refreshActiveRun(remaining = 0) {
  const route = core.value
  const target = activeSubmission.value
  if (!route || !target) return
  if (pollTimer) clearTimeout(pollTimer)
  runReadCtrl?.abort()
  const request = runReadCtrl = new AbortController()
  const current = () => core.value === route && runReadCtrl === request && !request.signal.aborted && target === activeSubmission.value
  activeRunLoading.value = true
  activeRunReadError.value = ''
  try {
    const value = await getBoundDevRun(route, target.id, request.signal)
    if (!current()) return
    activeRunDetail.value = value
    emit('evidenceChanged')
    void loadSessions()
  } catch (error) {
    if (current()) activeRunReadError.value = devWorkspaceError(error)
  } finally {
    if (current()) {
      activeRunLoading.value = false
      if (remaining > 0 && !activeRunProgress.value?.done) {
        pollTimer = setTimeout(() => { void refreshActiveRun(remaining - 1) }, 2_500)
      }
    }
  }
}

// 会话加载与恢复（100% 真实 API）
async function loadSessions() {
  const route = core.value
  if (!route) return
  sessionsCtrl?.abort()
  const request = sessionsCtrl = new AbortController()
  const workspaceId = props.workspace.id
  const active = () => sessionsCtrl === request && !request.signal.aborted && core.value === route && props.workspace.id === workspaceId
  sessionsLoading.value = true
  sessionsError.value = ''
  try {
    const page = await listWorkspaceSessions(route, workspaceId, { signal: request.signal })
    if (!active()) return
    sessions.value = page.items

    // 若 URL 带有深链 ?session=，自动选中对应节点
    const linked = devWorkspaceLocation()
    if (linked.workspaceId === workspaceId && linked.dispatchId) {
      const hit = page.items.find(item => item.dispatchId === linked.dispatchId)
      if (hit) {
        viewGeneration.value = hit.workspaceGeneration
        selectedNodeId.value = `session:${hit.dispatchId}`
        void recoverSession(hit.dispatchId)
        return
      }
    }
    // 默认没有暂存工单时，优先选中最近一条会话节点
    if (!showDraftNode.value && selectedNodeId.value === 'source' && generationSessions.value.length) {
      const last = generationSessions.value[generationSessions.value.length - 1]
      selectedNodeId.value = `session:${last.dispatchId}`
      void recoverSession(last.dispatchId)
    }
  } catch (error) {
    if (active()) sessionsError.value = devWorkspaceError(error)
  } finally {
    if (active()) sessionsLoading.value = false
  }
}

async function recoverSession(dispatchId: string) {
  readCtrl?.abort()
  const route = core.value
  const source = readFrom.value
  const workspaceId = props.workspace.id
  const fence = [props.workspace.generation, props.workspace.status]
  sessionRead.value = null
  sessionReadError.value = ''
  if (!route || !dispatchId) return
  const request = readCtrl = new AbortController()
  const active = () => readCtrl === request && !request.signal.aborted && core.value === route
    && selectedNodeId.value === `session:${dispatchId}`
    && props.workspace.id === workspaceId
    && props.workspace.generation === fence[0]
    && props.workspace.status === fence[1]
  sessionReadLoading.value = true
  try {
    const refSession = await getWorkspaceSession(route, workspaceId, dispatchId, request.signal)
    if (!active()) return
    const read = await readWorkspaceSession(route, workspaceId, refSession, source, request.signal)
    if (!active()) return
    sessionRead.value = read
    const idx = sessions.value.findIndex(item => item.dispatchId === read.session.dispatchId)
    if (idx >= 0) sessions.value.splice(idx, 1, read.session)
    else sessions.value = [...sessions.value, read.session]
  } catch (error) {
    if (active()) sessionReadError.value = devWorkspaceError(error)
  } finally {
    if (active()) sessionReadLoading.value = false
  }
}

function assistantIcon(provider: string) {
  switch (provider.toLowerCase()) {
    case 'codex': return 'codex'
    case 'opencode': return 'opencode'
    case 'antigravity': return 'antigravity'
    case 'openclaw': return 'claw'
    case 'dsh':
    case 'claude': return 'claude'
    default: return 'sparkle'
  }
}

function reloadSelectedSession(source: 'node' | 'archive') {
  if (!selectedSession.value) return
  readFrom.value = source
  void recoverSession(selectedSession.value.dispatchId)
}

async function copyPinnedSha() {
  if (!props.workspace.desiredBaseSha) return
  try {
    await navigator.clipboard.writeText(props.workspace.desiredBaseSha)
  } catch {
    // 静默降级
  }
  copiedSha.value = true
  if (copyShaTimer) clearTimeout(copyShaTimer)
  copyShaTimer = setTimeout(() => { copiedSha.value = false }, 1600)
  emit('action', '已复制固定基线 SHA')
}

function closeTopMenu(e: MouseEvent) {
  if (menuOpen.value && !(e.target as Element | null)?.closest('.top-more')) {
    menuOpen.value = false
  }
}

watch(() => props.workspace.id, () => {
  viewGeneration.value = props.workspace.generation
  showDraftNode.value = Boolean(stagedInboxTicket.value)
  if (stagedInboxTicket.value) {
    draftTitle.value = stagedInboxTicket.value.title
    draftPrompt.value = composeInboxPrompt()
    selectedNodeId.value = 'draft'
    ensureDraftDefaults()
  } else {
    selectedNodeId.value = 'source'
  }
  activeSubmission.value = undefined
  activeRunDetail.value = undefined
  stagedPlan.value = undefined
  lastAttempt.value = undefined
  attempted.clear()
  idempotency.clear()
  void loadSessions()
}, { immediate: true })

watch(() => props.workspace.generation, next => {
  viewGeneration.value = next
})

watch(() => props.receiptRevision, () => {
  void loadSessions()
  if (selectedSession.value) void recoverSession(selectedSession.value.dispatchId)
})

watch([
  () => fleet.wsState,
  () => fleet.nodePresenceRevision[props.workspace.desiredNodeId] ?? 0,
], () => {
  if (readFrom.value === 'node' && selectedSession.value && !selectedSession.value.archiveOnlyReason) {
    void recoverSession(selectedSession.value.dispatchId)
  }
})

onMounted(() => {
  document.addEventListener('click', closeTopMenu)
})

onBeforeUnmount(() => {
  sessionsCtrl?.abort()
  readCtrl?.abort()
  writeCtrl?.abort()
  runReadCtrl?.abort()
  if (modelTimer) clearTimeout(modelTimer)
  if (pollTimer) clearTimeout(pollTimer)
  if (copyShaTimer) clearTimeout(copyShaTimer)
  document.removeEventListener('click', closeTopMenu)
})
</script>

<template>
  <div class="ws-detail">
    <!-- 顶部极薄 44px 导航条 -->
    <header class="ws-topbar">
      <button type="button" class="ticon-btn" aria-label="返回工作区大厅" data-tip="返回大厅" @click="emit('back')">
        <svg class="ic" viewBox="0 0 24 24" aria-hidden="true"><path d="M19 12H5M10.5 6.5 5 12l5.5 5.5" /></svg>
      </button>

      <div class="ws-crumbs">
        <span class="crumb-proj">{{ project.name }}</span>
        <span class="crumb-slash">/</span>
        <h1>{{ workspace.name }}</h1>
      </div>

      <select v-model.number="viewGeneration" class="gen-select" aria-label="切换代数">
        <option v-for="g in availableGenerations" :key="g" :value="g">
          G{{ g }}{{ g === workspace.generation ? ' · 当前' : ' · 历史' }}
        </option>
      </select>

      <span class="dot-node" :class="{ online: node?.status === 'online' }">
        {{ node?.name ?? '节点不可见' }}
      </span>

      <button
        v-if="workspace.desiredBaseSha"
        type="button"
        class="sha-chip"
        :class="{ copied: copiedSha }"
        @click="copyPinnedSha"
      >
        <span class="mono">{{ workspace.desiredBaseSha.slice(0, 7) }}</span>
        <svg v-if="copiedSha" class="ic" viewBox="0 0 24 24" aria-hidden="true"><path d="M5 12.8 9.8 17.5 19.2 7.5" /></svg>
        <svg v-else class="ic" viewBox="0 0 24 24" aria-hidden="true">
          <rect x="9" y="9" width="10.5" height="10.5" rx="2" />
          <path d="M5.5 15A1.5 1.5 0 0 1 4 13.5V6a2 2 0 0 1 2-2h7.5A1.5 1.5 0 0 1 15 5.5" />
        </svg>
      </button>

      <span class="spacer" />

      <div class="topbar-actions">
        <DevWorkspacePlanDraft
          ref="plannerRef"
          :workspace="workspace"
          :core="core"
          :manual-block="runContext.blocked"
          @manual="openDraftNode()"
          @stage="openDraftNode"
        />

        <button
          v-if="workspace.status === 'active'"
          type="button"
          class="tbtn tbtn-primary"
          :disabled="!core"
          @click="openDraftNode()"
        >
          <svg class="ic" viewBox="0 0 24 24" aria-hidden="true"><path d="M12 5v14M5 12h14" /></svg>
          <span>准备任务</span>
        </button>

        <div class="top-more">
          <button
            type="button"
            class="ticon-btn"
            aria-label="工作区更多操作"
            :aria-expanded="menuOpen"
            @click.stop="menuOpen = !menuOpen"
          >
            <svg class="ic" viewBox="0 0 24 24" aria-hidden="true">
              <circle cx="12" cy="5.5" r="1.55" fill="currentColor" stroke="none" />
              <circle cx="12" cy="12" r="1.55" fill="currentColor" stroke="none" />
              <circle cx="12" cy="18.5" r="1.55" fill="currentColor" stroke="none" />
            </svg>
          </button>
          <div v-if="menuOpen" class="top-menu" role="menu">
            <button type="button" role="menuitem" @click="menuOpen = false; emit('renew')">
              {{ workspace.status === 'archived' ? '重新启用' : '开启新一代' }}
            </button>
            <button v-if="workspace.status === 'active'" type="button" role="menuitem" class="danger" @click="menuOpen = false; emit('archive')">
              归档工作区
            </button>
          </div>
        </div>
      </div>
    </header>

    <!-- 上半区 ~39%：可缩放拖拽多 Agent 异形画布 -->
    <DevWorkspaceAgentCanvas
      :nodes="canvasNodes"
      :selected-id="selectedNode?.id ?? ''"
      @select="selectCanvasNode"
    />

    <!-- 下半区 ~61%：左 75% 无框纯白主区 + 右 25% 无框属性列 -->
    <div class="bottom-split">
      <section class="pane-primary" aria-label="节点主视图">
        <div class="primary-bar">
          <div class="primary-title">
            <h2>{{ selectedNode?.label || workspace.name }}</h2>
            <span v-if="selectedSession" class="ptag mono">
              {{ selectedSession.provider }} · #{{ selectedSession.attempt }}
            </span>
            <span v-else-if="selectedNode?.role === 'draft'" class="ptag">未提交草稿</span>
          </div>

          <div class="primary-tools">
            <template v-if="selectedSession">
              <button
                type="button"
                class="ticon-btn"
                :aria-pressed="primaryView === 'chat'"
                aria-label="对应会话"
                data-tip="对应会话"
                @click="primaryView = 'chat'"
              >
                <svg class="ic" viewBox="0 0 24 24" aria-hidden="true">
                  <path d="M21 12a8 8 0 0 1-8 8H5.5L3 21.5V12a8 8 0 1 1 18 0z" />
                </svg>
              </button>
              <button
                v-if="showWebTerminal"
                type="button"
                class="ticon-btn"
                :aria-pressed="primaryView === 'terminal'"
                aria-label="受控终端"
                data-tip="受控终端"
                @click="primaryView = 'terminal'"
              >
                <svg class="ic" viewBox="0 0 24 24" aria-hidden="true">
                  <rect x="3" y="4.5" width="18" height="15" rx="2.5" />
                  <path d="m7.5 10 3 2.5-3 2.5M12.5 15h4" />
                </svg>
              </button>
              <button
                v-if="primaryView === 'chat' && !selectedSession.archiveOnlyReason"
                type="button"
                class="tbtn tbtn-subtle tbtn-xs"
                :disabled="sessionReadLoading"
                @click="reloadSelectedSession(readFrom === 'node' ? 'archive' : 'node')"
              >
                {{ readFrom === 'node' ? '只看 Core 历史' : '读原节点快照' }}
              </button>
              <button
                v-if="primaryView === 'chat'"
                type="button"
                class="ticon-btn"
                :disabled="sessionReadLoading"
                aria-label="重新读取会话"
                data-tip="重新读取"
                @click="reloadSelectedSession(readFrom)"
              >
                <svg class="ic" viewBox="0 0 24 24" aria-hidden="true">
                  <path d="M20.5 12a8.5 8.5 0 1 1-2.5-6" /><path d="M20.5 4v5h-5" />
                </svg>
              </button>
            </template>

            <button
              v-else-if="selectedNodeId === 'active-run'"
              type="button"
              class="tbtn tbtn-ghost tbtn-xs"
              :disabled="activeRunLoading"
              @click="refreshActiveRun()"
            >
              刷新运行状态
            </button>
          </div>
        </div>

        <div class="primary-body">
          <!-- 视图 1：来源 / 基线节点 -->
          <div v-if="selectedNode?.role === 'source'" class="primary-inner">
            <div v-if="stagedInboxTicket" class="source-ticket-block">
              <div class="source-kicker">来自开发工单（未自动派工）</div>
              <h3>{{ stagedInboxTicket.title }}</h3>
              <p v-if="stagedInboxTicket.rationale" class="prose">{{ stagedInboxTicket.rationale }}</p>
              <p v-if="stagedInboxTicket.description" class="prose muted">{{ stagedInboxTicket.description }}</p>
              <div class="inline-actions">
                <button
                  v-if="workspace.status === 'active'"
                  type="button"
                  class="tbtn tbtn-primary"
                  @click="openDraftNode()"
                >
                  带入任务草稿
                </button>
              </div>
            </div>

            <div class="baseline-block">
              <div class="source-kicker">工作区基线</div>
              <dl class="kv-inline">
                <div><dt>固定提交</dt><dd class="mono">{{ workspace.desiredBaseSha || '未固定提交' }}</dd></div>
                <div v-if="workspace.desiredBaseRef"><dt>引用</dt><dd class="mono">{{ workspace.desiredBaseRef }}</dd></div>
                <div><dt>目标宿主</dt><dd>{{ node?.name ?? '节点已移除或不可见' }}</dd></div>
              </dl>
              <p v-if="sessionsError" class="err-line" role="alert">{{ sessionsError }}</p>
              <p v-else-if="sessionsLoading" class="muted-line" role="status">正在读取已登记会话…</p>
              <div v-else-if="!generationSessions.length && workspace.status === 'active'" class="inline-actions">
                <button type="button" class="tbtn tbtn-primary" @click="openDraftNode()">准备第一个隔离任务</button>
              </div>
            </div>
          </div>

          <!-- 视图 2：草稿节点的原地极简派工表单（无占位字） -->
          <form v-else-if="selectedNode?.role === 'draft'" class="inline-form" @submit.prevent="submitRun">
            <p v-if="stagedPlan" class="plan-note">
              草案项 <code>{{ stagedPlan.id }}</code> · 节点 {{ node?.name }} · 提供方 OpenCode
              <span v-if="stagedPlan.recommendedModel"> · 推荐模型 <code>{{ stagedPlan.recommendedModel }}</code></span>
            </p>

            <div v-if="lastAttempt" class="retry-bar">
              <span>上次提交结果未确认，请原样重试以核对同一任务。</span>
              <button type="button" class="tbtn tbtn-ghost tbtn-xs" :disabled="draftSaving || catalogPending" @click="restoreAttempt">
                恢复上次提交内容
              </button>
            </div>

            <label class="wfield">
              <span>任务标题</span>
              <input v-model="draftTitle" class="winput" required maxlength="200" :disabled="draftSaving" />
            </label>

            <label class="wfield">
              <span>任务要求</span>
              <textarea v-model="draftPrompt" class="wtextarea" required rows="4" maxlength="12000" :disabled="draftSaving" />
            </label>

            <div class="form-row-2">
              <label class="wfield">
                <span>源仓库目录</span>
                <select v-model="draftDirectory" class="wselect" required :disabled="draftSaving">
                  <option value="" disabled>选择节点已识别的仓库目录</option>
                  <option v-for="path in runContext.directories" :key="path" :value="path">{{ path }}</option>
                </select>
              </label>

              <label class="wfield">
                <span>OpenCode 模型</span>
                <select
                  v-model="draftModel"
                  class="wselect"
                  required
                  :disabled="draftSaving || catalogPending || !modelOptions.length"
                >
                  <option value="" disabled>{{ catalogPending ? '等待节点回报目录…' : '选择确切模型' }}</option>
                  <option v-for="option in modelOptions" :key="option.id" :value="option.id">
                    {{ option.label }} · {{ option.id }}
                  </option>
                </select>
              </label>
            </div>

            <div class="model-meta-row">
              <small v-if="catalogError" class="err-line" role="alert">{{ catalogError }}</small>
              <small v-else-if="confirmedCatalog && !modelOptions.some(o => o.id === TEST_PLAN_MODEL)" class="muted-line">
                计划验收模型 {{ TEST_PLAN_MODEL }} 不在本次目录中，不会自动替换。
              </small>
              <span v-else class="spacer" />
              <button
                type="button"
                class="tbtn tbtn-subtle tbtn-xs"
                :disabled="draftSaving || catalogPending || !!runContext.blocked"
                @click="requestModelCatalog"
              >
                刷新模型目录
              </button>
            </div>

            <p v-if="runContext.blocked || draftFormError" class="err-line" role="alert">
              {{ runContext.blocked || draftFormError }}
            </p>

            <div class="inline-actions">
              <button type="button" class="tbtn tbtn-ghost" :disabled="draftSaving" @click="discardDraftNode">移除草稿</button>
              <button
                type="submit"
                class="tbtn tbtn-primary"
                :disabled="draftSaving || !!runContext.blocked || !draftModel || !draftDirectory || (!!stagedPlan?.recommendedModel && draftModel !== stagedPlan.recommendedModel)"
              >
                {{ draftSaving ? '正在提交…' : '提交任务' }}
              </button>
            </div>
          </form>

          <!-- 视图 3：实时派工回执 -->
          <div v-else-if="selectedNodeId === 'active-run' && activeSubmission" class="primary-inner">
            <div class="run-live-block">
              <div class="source-kicker">隔离任务状态 · G{{ activeSubmission.generation }}</div>
              <h3>{{ activeSubmission.title }}</h3>
              <p class="prose">{{ activeRunProgress?.message }}</p>
              <p v-if="activeRunProgress?.code" class="err-line">{{ devWorkspaceError(new Error(activeRunProgress.code)) }}</p>
              <p v-if="activeRunReadError" class="err-line" role="alert">{{ activeRunReadError }}</p>
              <div class="muted-line mono">Run ID · {{ activeSubmission.id }}</div>
            </div>
          </div>

          <!-- 视图 4：已登记会话（对应会话流 / Web 受控终端） -->
          <div v-else-if="selectedSession" class="primary-inner primary-inner--wide">
            <template v-if="primaryView === 'terminal' && showWebTerminal">
              <DevWorkspaceTerminal
                :key="selectedSession.dispatchId"
                :workspace="workspace"
                :session="selectedSession"
                :archive-only="readFrom === 'archive'"
              />
            </template>

            <template v-else>
              <p v-if="sessionReadLoading" class="muted-line" role="status">正在核对原节点与会话快照…</p>
              <p v-if="sessionReadError" class="err-line" role="alert">{{ sessionReadError }}</p>

              <template v-if="sessionRead">
                <div class="stream-head-meta">
                  <span class="ptag" :class="sessionRead.source === 'node' ? 'ok' : ''">
                    {{ sessionRead.source === 'node' ? '原节点快照 · 只读' : sessionRead.source === 'core' ? 'Core 保留历史 · 只读' : '无法读取会话正文' }}
                  </span>
                  <span v-if="sessionRead.reason" class="muted-line">{{ reasonText[sessionRead.reason] ?? '当前无法核验。' }}</span>
                  <span v-else-if="sessionRead.source === 'node'" class="muted-line">快照不是进程仍在运行的证明</span>
                </div>

                <div v-if="sessionRead.messages.length" class="stream-list">
                  <div v-for="(msg, idx) in sessionRead.messages" :key="idx" class="stream-item">
                    <span class="stream-av" :class="[`role-${msg.role}`, msg.role === 'assistant' ? `prov-${selectedSession.provider}` : '']">
                      <img v-if="msg.role === 'assistant' && selectedSession.provider === 'hermes'" src="/hermes-agent.png" alt="Hermes" />
                      <OpusIcon v-else-if="msg.role === 'assistant'" :name="assistantIcon(selectedSession.provider)" />
                      <span v-else>{{ msg.role === 'user' ? 'U' : 'S' }}</span>
                    </span>
                    <div class="stream-copy">
                      <div class="stream-meta">
                        <b>{{ msg.role === 'assistant' ? selectedSession.provider : msg.role === 'user' ? '指令' : '系统' }}</b>
                      </div>
                      <div class="stream-text">{{ msg.text }}</div>
                    </div>
                  </div>
                </div>
                <p v-else-if="sessionRead.source === 'node'" class="muted-line">已确认会话归属，尚未记录可展示的正文。</p>
              </template>
            </template>
          </div>
        </div>
      </section>

      <!-- 右 25%：无框属性列 -->
      <DevWorkspaceInspector
        :workspace="workspace"
        :selected-node="selectedNode"
        :selected-session="selectedSession"
        :session-read="sessionRead"
        :active-run-status="activeRunStatusForInspector"
        :checkouts="checkouts"
        :checkout-loading="checkoutLoading"
        :checkout-error="checkoutError"
        :nodes="fleet.nodes"
        @refresh-checkouts="emit('refreshCheckouts')"
        @action="emit('action', $event)"
      />
    </div>
  </div>
</template>

<style scoped>
.ws-detail {
  height: 100%;
  min-height: 0;
  display: grid;
  grid-template-rows: 44px 39% minmax(0, 1fr);
  background: var(--solid);
}
.ic {
  width: 15px;
  height: 15px;
  flex: none;
  stroke: currentColor;
  fill: none;
  stroke-width: 1.75;
  stroke-linecap: round;
  stroke-linejoin: round;
}
.mono { font-family: var(--font-mono); font-size: .88em; }

/* 顶部极薄条 */
.ws-topbar {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 0 14px;
  border-bottom: 1px solid var(--line);
  background: var(--surface-2);
  position: relative;
  z-index: 25;
}
.ws-crumbs { display: inline-flex; align-items: center; gap: 6px; min-width: 0; }
.crumb-proj { font-size: calc(12.5px * var(--fs)); color: var(--text-3); white-space: nowrap; }
.crumb-slash { color: var(--text-3); }
.ws-crumbs h1 {
  margin: 0;
  font-size: calc(14px * var(--fs));
  font-weight: 660;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.gen-select {
  height: 24px;
  padding: 0 7px;
  border-radius: 6px;
  border: 1px solid var(--line-strong);
  background: var(--solid);
  color: var(--text);
  font-family: var(--font-mono);
  font-size: 11.5px;
  font-weight: 600;
  cursor: pointer;
}
.dot-node {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: calc(12px * var(--fs));
  color: var(--text-2);
  white-space: nowrap;
}
.dot-node::before { content: ""; width: 6px; height: 6px; border-radius: 50%; background: var(--text-3); }
.dot-node.online::before { background: var(--ok); box-shadow: 0 0 0 3px var(--ok-soft); }

.sha-chip {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 24px;
  padding: 0 8px;
  border-radius: 6px;
  background: var(--surface-3);
  color: var(--text-2);
  cursor: pointer;
}
.sha-chip:hover { color: var(--accent); background: var(--accent-soft); }
.sha-chip.copied { color: var(--ok); background: var(--ok-soft); }
.sha-chip .ic { width: 12px; height: 12px; }
.ws-topbar .spacer { flex: 1; }
.topbar-actions { display: inline-flex; align-items: center; gap: 6px; }

.top-more { position: relative; }
.top-menu {
  position: absolute;
  right: 0;
  top: calc(100% + 4px);
  width: 148px;
  padding: 5px;
  border-radius: var(--r-md);
  background: var(--solid);
  box-shadow: var(--shadow-2);
  z-index: 50;
  display: grid;
  gap: 2px;
}
.top-menu button {
  width: 100%;
  height: 30px;
  padding: 0 10px;
  border-radius: 6px;
  text-align: left;
  font-size: calc(12.5px * var(--fs));
  color: var(--text);
  cursor: pointer;
}
.top-menu button:hover { background: var(--surface-2); }
.top-menu button.danger { color: var(--danger); }
.top-menu button.danger:hover { background: var(--danger-soft); }

/* 按钮 */
.tbtn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 5px;
  height: 28px;
  padding: 0 10px;
  border-radius: var(--r-sm);
  font-size: calc(12px * var(--fs));
  font-weight: 560;
  white-space: nowrap;
  cursor: pointer;
}
.tbtn:disabled { opacity: .45; cursor: not-allowed; }
.tbtn-xs { height: 26px; padding: 0 9px; }
.tbtn-primary { background: var(--accent); color: var(--accent-ink); }
.tbtn-primary:hover:not(:disabled) { background: var(--accent-hover); }
.tbtn-ghost { background: var(--solid); color: var(--text); box-shadow: inset 0 0 0 1px var(--line-strong); }
.tbtn-ghost:hover:not(:disabled) { background: var(--surface-2); }
.tbtn-subtle { color: var(--text-2); }
.tbtn-subtle:hover:not(:disabled) { background: var(--surface-3); color: var(--text); }

.ticon-btn {
  position: relative;
  width: 28px;
  height: 28px;
  border-radius: var(--r-sm);
  display: inline-grid;
  place-items: center;
  color: var(--text-2);
  cursor: pointer;
}
.ticon-btn:hover { background: var(--surface-3); color: var(--text); }
.ticon-btn[aria-pressed="true"] { background: var(--surface-3); color: var(--accent); }
.ticon-btn[data-tip]::after {
  content: attr(data-tip);
  position: absolute;
  left: 50%;
  top: calc(100% + 7px);
  transform: translateX(-50%) translateY(-3px);
  padding: 4px 8px;
  border-radius: 6px;
  background: var(--text);
  color: var(--inv);
  font-size: 11px;
  font-weight: 550;
  white-space: nowrap;
  pointer-events: none;
  opacity: 0;
  z-index: 60;
  box-shadow: var(--shadow-2);
  transition: opacity 150ms var(--ease-out), transform 180ms var(--ease-spring);
}
.ticon-btn[data-tip]:hover::after,
.ticon-btn[data-tip]:focus-visible::after {
  opacity: 1;
  transform: translateX(-50%) translateY(0);
}

/* 下半区：75% 无框纯白主区 + 25% 无框属性列 */
.bottom-split {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 288px;
  min-height: 0;
  height: 100%;
}
.pane-primary {
  display: grid;
  grid-template-rows: auto minmax(0, 1fr);
  min-height: 0;
  background: var(--solid);
  border-right: 1px solid var(--line);
}
.primary-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  height: 44px;
  padding: 0 22px;
  border-bottom: 1px solid var(--line);
}
.primary-title { display: flex; align-items: center; gap: 9px; min-width: 0; }
.primary-title h2 {
  margin: 0;
  font-size: calc(14.5px * var(--fs));
  font-weight: 660;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.primary-tools { display: flex; align-items: center; gap: 4px; }
.ptag {
  display: inline-flex;
  align-items: center;
  height: 20px;
  padding: 0 7px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 580;
  background: var(--surface-3);
  color: var(--text-2);
  white-space: nowrap;
}
.ptag.ok { background: var(--ok-soft); color: var(--ok); }

.primary-body { overflow: auto; min-height: 0; padding: 18px 24px 28px; }
.primary-inner { max-width: 760px; display: grid; gap: 18px; }
.primary-inner--wide { max-width: 920px; }

.source-kicker {
  font-size: 11px;
  font-weight: 660;
  letter-spacing: .04em;
  text-transform: uppercase;
  color: var(--text-3);
  margin-bottom: 6px;
}
.source-ticket-block, .baseline-block, .run-live-block { display: grid; gap: 8px; }
.source-ticket-block h3, .run-live-block h3 { margin: 0; font-size: calc(16px * var(--fs)); font-weight: 650; }
.prose { margin: 0; font-size: calc(13.5px * var(--fs)); line-height: 1.65; white-space: pre-wrap; overflow-wrap: anywhere; }
.muted { color: var(--text-2); }
.muted-line { margin: 0; font-size: calc(12px * var(--fs)); color: var(--text-3); }
.err-line { margin: 0; font-size: calc(12.5px * var(--fs)); color: var(--danger); }

.kv-inline { display: grid; gap: 8px; margin: 0; }
.kv-inline dt { font-size: 11px; color: var(--text-3); }
.kv-inline dd { margin: 2px 0 0; font-size: calc(13px * var(--fs)); color: var(--text); overflow-wrap: anywhere; }

/* 原地极简派工表单 */
.inline-form { display: grid; gap: 13px; max-width: 680px; }
.plan-note {
  margin: 0;
  padding: 9px 12px;
  border-radius: var(--r-sm);
  background: var(--accent-soft);
  color: var(--text);
  font-size: calc(12.5px * var(--fs));
}
.retry-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 9px 12px;
  border-radius: var(--r-sm);
  background: var(--warn-soft);
  color: var(--text);
  font-size: calc(12px * var(--fs));
}
.form-row-2 { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; }
.wfield { display: grid; gap: 5px; }
.wfield > span { font-size: calc(12px * var(--fs)); font-weight: 620; color: var(--text-2); }
.winput, .wtextarea, .wselect {
  width: 100%;
  box-sizing: border-box;
  border-radius: var(--r-sm);
  background: var(--surface-2);
  color: var(--text);
  border: 1px solid var(--line-strong);
  padding: 7px 10px;
  font: inherit;
  outline: none;
}
.winput, .wselect { height: 35px; }
.wtextarea { resize: vertical; line-height: 1.58; }
.winput:focus, .wtextarea:focus, .wselect:focus {
  border-color: var(--accent);
  box-shadow: 0 0 0 3px var(--accent-soft);
  background: var(--solid);
}
.wselect option { background: var(--solid); color: var(--text); }
.model-meta-row { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.inline-actions { display: flex; align-items: center; justify-content: flex-end; gap: 8px; padding-top: 4px; }

/* 无框会话流 */
.stream-head-meta { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.stream-list { display: grid; gap: 16px; }
.stream-item { display: grid; grid-template-columns: 28px minmax(0, 1fr); gap: 12px; align-items: start; }
.stream-av {
  width: 28px;
  height: 28px;
  border-radius: 50%;
  display: grid;
  place-items: center;
  flex: none;
  overflow: hidden;
  background: var(--surface-3);
  color: var(--text-2);
  font-size: 11px;
  font-weight: 700;
}
.stream-av.role-assistant { background: #141416; color: #f3f4f8; }
.stream-av.role-user { background: var(--accent-soft); color: var(--accent); }
.stream-av img { width: 100%; height: 100%; object-fit: cover; display: block; }
.stream-av :deep(.i) { width: 14px; height: 14px; }
.stream-copy { display: grid; gap: 4px; min-width: 0; }
.stream-meta { display: flex; align-items: center; gap: 8px; font-size: 12px; color: var(--text-3); }
.stream-meta b { color: var(--text); font-weight: 600; }
.stream-text { font-size: calc(13.5px * var(--fs)); line-height: 1.68; color: var(--text); white-space: pre-wrap; overflow-wrap: anywhere; }
</style>
