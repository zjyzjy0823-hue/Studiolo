<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, shallowRef, watch } from 'vue'
import OpusIcon from '../ui/OpusIcon.vue'
import DevWorkspaceAgentCanvas, { type CanvasNode, type CanvasNodeStatus } from './DevWorkspaceAgentCanvas.vue'
import DevWorkspaceInspector from './DevWorkspaceInspector.vue'
import DevWorkspacePlanDraft from './DevWorkspacePlanDraft.vue'
import DevWorkspaceTerminal from './DevWorkspaceTerminal.vue'
import { ApiError } from '../../api/client'
import { desktopPlatform } from '../../desktop/platform'
import { useAuthStore } from '../../stores/auth'
import { readWorkspaceLayout, saveWorkspaceLayout, workspaceLayoutKey, type WorkspaceLayout } from '../../services/devWorkspaceLayout'
import { newKey as newNodeId } from '../../services/devInbox'
import { useFleetStore } from '../../stores/fleet'
import {
  createBoundDevRun, devWorkspaceLocation, getBoundDevRun, getWorkspaceGraph, putWorkspaceGraph, getWorkspaceSession, listExecutionHosts, listDevCheckouts,
  listWorkspaceSessions, readWorkspaceSession, setDevWorkspaceLocation,
  type DevCheckout, type DevProject, type DevWorkspace, type WorkspaceSession, type WorkspaceSessionRead,
} from '../../services/devWorkspaces'
import { devWorkspaceError, type FleetRepo } from '../../services/devWorkspacePresentation'
import {
  boundRunContext, routeBlock, selectableOrchModels, TEST_PLAN_MODEL, workspaceRunInput, workspaceRunProgress,
  type BoundWorkspaceRunInput,
} from '../../services/devWorkspaceRun'
import { confirmedDispatchKey, editableGraphNode, executionFacts, graphPositions, nextGraphNodes, exactCheckout,
  type GraphNode, type GraphDraftNode, type WorkspaceGraph } from '../../services/devWorkspaceGraph'
import { draftAttempts, taskPrompt, validPlanDependencies, type DevPlanTask } from '../../services/devPlanDraft'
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
const auth = useAuthStore()
const layoutKey = computed(() => workspaceLayoutKey(core.value?.origin || window.location.origin, auth.replicaAccount, props.workspace.workspaceId, props.workspace.id))
const layout = ref<WorkspaceLayout>('split')
const localLayoutOnly = ref(false)
function prefStorage() { try { return window.localStorage } catch { return undefined } }
watch(layoutKey, key => {
  const saved = readWorkspaceLayout(prefStorage(), key, 'split')
  layout.value = saved.mode; localLayoutOnly.value = false
}, { immediate: true })
function setLayout(mode: WorkspaceLayout) {
  layout.value = mode; localLayoutOnly.value = !saveWorkspaceLayout(prefStorage(), layoutKey.value, mode, 'split')
}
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
const viewGeneration = ref(devWorkspaceLocation().generation ?? props.workspace.generation)
const availableGenerations = computed(() => {
  const gens = new Set<number>([props.workspace.generation, viewGeneration.value])
  for (let i=1; i<=Math.min(12,props.workspace.generation-1); i++) gens.add(props.workspace.generation-i)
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
const graph = shallowRef<WorkspaceGraph | null>(null)
const graphError = ref('')
const graphPending = ref(false)
const graphWrite = ref(false)
let graphReadCtrl: AbortController | undefined
let graphWriteCtrl: AbortController | undefined
const editingId = ref(newNodeId())
const editingRevision = ref<number | null>(null)
const draftSourceTicket = ref<string | null>(stagedInboxTicket.value?.id ?? null)
const draftCriteria = ref('')
const draftDeps = ref<string[]>([])
const draftPin = ref<string | null>(null)
const draftProvider = ref<string | null>('opencode')
const editingSaved = computed(() => graph.value?.nodes.find(n => n.id === editingId.value))
const draftView = computed(() => selectedNodeId.value === 'draft' ||
  (selectedNodeId.value === 'graph:' + editingId.value && showDraftNode.value))
const graphWritable = computed(() => !!graph.value && viewGeneration.value === props.workspace.generation &&
  props.workspace.status === 'active' && !graphPending.value && !graphWrite.value && !draftSaving.value)
const draftSaved = computed(() => !!editingSaved.value && editingSaved.value.state === 'draft' &&
  editingRevision.value === graph.value?.revision &&
  JSON.stringify(editableGraphNode(editingSaved.value)) === JSON.stringify(formNode()))
const gatedBy = computed(() => draftDeps.value.length ? '含有前置任务。本版只允许手动派工无前置的一项。'
  : draftProvider.value && draftProvider.value !== 'opencode' ? '此项指定其他提供方，不能改投 OpenCode。'
  : draftPin.value && draftPin.value !== draftModel.value ? '请选择此节点指定的模型。' : '')
function formNode(): GraphDraftNode {
  return { id: editingId.value, title: draftTitle.value.trim(), prompt: draftPrompt.value.trim(),
    acceptanceCriteria: draftCriteria.value.split('\n').map(x => x.trim()).filter(Boolean),
    dependsOn: [...draftDeps.value], agentProvider: draftProvider.value, model: draftPin.value, sourceTicketId: draftSourceTicket.value }
}

async function loadGraph(rebaseEditor = false) {
  graphReadCtrl?.abort()
  const c = core.value, w = props.workspace.id, g = viewGeneration.value
  if (!c) { graph.value = null; return }
  const ctrl = graphReadCtrl = new AbortController()
  const current = () => !ctrl.signal.aborted && core.value === c && w === props.workspace.id && viewGeneration.value === g
  graphPending.value = true
  graphError.value = ''
  try {
    const data = await getWorkspaceGraph(c, w, g, ctrl.signal)
    if (!current()) return
    if (data.workspaceId !== w || data.generation !== g) throw new Error('行动图归属不匹配。')
    graph.value = data
    if (editingRevision.value === null) editingRevision.value = data.revision
    if (rebaseEditor && draftView.value) {
      // Explicit refresh discards stale local edits, never autosaves against the newer revision.
      const n = data.nodes.find(x => x.id === editingId.value)
      if (n?.state === 'draft') editGraphNode(n)
      else if (n) { showDraftNode.value = false; selectedNodeId.value = 'graph:' + n.id }
      else if (selectedNodeId.value.startsWith('graph:')) cancelEditor()
      else editingRevision.value = data.revision
    }
  } catch (e) { if (current()) { graph.value = null; graphError.value = devWorkspaceError(e) } }
  finally { if (current()) graphPending.value = false }
}

async function saveGraphDraft(remove = false) {
  const c = core.value, old = graph.value, w = props.workspace.id, g = viewGeneration.value
  if (!c || !old || !graphWritable.value || lastAttempt.value) return
  if (editingRevision.value !== old.revision) { draftFormError.value = '草稿版本已改变。请重新读取行动图，再核对修改。'; return }
  const node = formNode()
  if (!remove && (!node.title || !node.prompt)) { draftFormError.value = '请填写标题和任务要求。'; return }
  const ctrl = graphWriteCtrl = new AbortController()
  const current = () => !ctrl.signal.aborted && core.value === c && w === props.workspace.id && g === viewGeneration.value
  graphWrite.value = true; draftFormError.value = ''
  graphReadCtrl?.abort(); graphPending.value = false
  try {
    const nodes = nextGraphNodes(old.nodes, remove ? node.id : node)
    const saved = await putWorkspaceGraph(c, w, g, old.revision, nodes, ctrl.signal)
    if (!current()) return
    if (saved.workspaceId !== w || saved.generation !== g) throw new Error('Core 返回了另一张行动图。')
    graph.value = saved; editingRevision.value = saved.revision
    if (remove) { cancelEditor(); emit('action','已移除草稿，未派工。'); return }
    const found = saved.nodes.find(n => n.id === node.id)
    if (!found) throw new Error('Core 未返回这个保存的草稿。')
    selectedNodeId.value = 'graph:' + node.id
    if (stagedInboxTicket.value?.id === node.sourceTicketId) clearStagedInboxTicket()
    emit('action', '草稿已保存到 Core，尚未派工。')
  } catch (e) { if (current()) draftFormError.value = e instanceof ApiError && e.status === 409 ?
    '行动图已被其他设备修改。未覆盖；请先重新读取行动图。' : devWorkspaceError(e) }
  finally { if (current()) graphWrite.value = false }
}

function editGraphNode(n: GraphNode) {
  editingId.value = n.id; editingRevision.value = graph.value!.revision
  draftTitle.value = n.title; draftPrompt.value = n.prompt; draftCriteria.value = n.acceptanceCriteria.join('\n')
  draftDeps.value = [...n.dependsOn]; draftSourceTicket.value = n.sourceTicketId; draftPin.value = n.model
  draftProvider.value = n.agentProvider; stagedPlan.value = undefined
  lastAttempt.value = attempted.previous(confirmedDispatchKey(props.workspace.id, props.workspace.generation, n.id))
  draftFormError.value = ''; showDraftNode.value = true; selectedNodeId.value = 'graph:' + n.id
  ensureDraftDefaults()
}
// Each generated planner item maps to one stable UUID for the lifetime of that proposal.
const planNodeIds = new Map<string, string>()
function planNodeId(key: string) {
  if (!planNodeIds.has(key)) planNodeIds.set(key, newNodeId())
  return planNodeIds.get(key)!
}
async function persistPlan(items: { task: DevPlanTask; key: string }[]) {
  const c = core.value, old = graph.value, w = props.workspace.id, g = viewGeneration.value
  if (!c || !old || !graphWritable.value || !items.length || !validPlanDependencies(items.map(x => x.task))) return
  const mapping = new Map(items.map(({task,key}) => [task.id, planNodeId(key)]))
  const imported = items.map(({task,key}) => ({
    id: planNodeId(key), title: task.title.trim(), prompt: taskPrompt(task),
    acceptanceCriteria: task.acceptanceCriteria.map(t => t.trim()), dependsOn: task.dependsOn.map(id => mapping.get(id)!),
    agentProvider: task.recommendation.provider ?? 'opencode', model: task.recommendation.model ?? null,
    sourceTicketId: stagedInboxTicket.value?.id ?? null,
  }))
  if (items.some(({task}) => task.recommendation.nodeId && task.recommendation.nodeId !== props.workspace.desiredNodeId)) {
    graphError.value = '草案推荐了其他宿主，未保存到此工作区。'; return
  }
  // Do not update earlier saved work without the editor/revision guard. A repeated import never clones nodes.
  if (old.nodes.some(n => imported.some(i => i.id === n.id))) {
    graphError.value = '草案中有节点已保存。请在行动图内修改，未覆盖已保存节点。'; return
  }
  const ctrl = graphWriteCtrl = new AbortController(); graphWrite.value = true
  graphReadCtrl?.abort(); graphPending.value = false
  const active = () => !ctrl.signal.aborted && core.value === c && props.workspace.id === w && viewGeneration.value === g
  try {
    const next = await putWorkspaceGraph(c,w,g,old.revision,[...old.nodes.map(editableGraphNode), ...imported],ctrl.signal)
    if (!active()) return
    if (next.generation !== g || next.workspaceId !== w) throw new Error('行动图归属不匹配。')
    graph.value = next; cancelEditor()
    if (stagedInboxTicket.value) clearStagedInboxTicket()
    emit('action', `已保存 ${items.length} 个行动节点和依赖，未派工。`)
  } catch (e) { if (active()) graphError.value = devWorkspaceError(e) }
  finally { if (active()) graphWrite.value = false }
}

function cancelEditor() {
  showDraftNode.value = false; lastAttempt.value = undefined; stagedPlan.value = undefined
  draftFormError.value = ''; selectedNodeId.value = 'source'
}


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
  const bound = graph.value?.nodes.find(n => n.runId === activeSubmission.value!.id)
  const observation = bound?.attempts.find(a => a.dispatchId === attempt?.id)
  const facts = executionFacts(attempt, observation)
  return {
    id: activeSubmission.value.id,
    model: activeSubmission.value.model,
    message: activeRunProgress.value?.message ?? 'Core 已登记任务，尚未确认 Agent 启动。',
    code: code ?? undefined,
    accepted: true,
    started: facts.started, receiptReady: facts.receipt,
    dispatchId: attempt?.id, checkoutId: attempt?.checkoutId, generation: activeSubmission.value.generation,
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
  if (['running', 'started'].includes(st)) return 'running'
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

const displayedBaseline = computed(() => viewGeneration.value === props.workspace.generation
  ? props.workspace.desiredBaseSha : props.checkouts.find(c => c.devWorkspaceId === props.workspace.id &&
    c.workspaceId === props.workspace.workspaceId && c.workspaceGeneration === viewGeneration.value)?.desiredBaseSha ?? null)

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
    subtitle: ticket ? '工单草稿' : (displayedBaseline.value?.slice(0, 7) || '无本代基线记录'),
    status: 'done',
    x: 118,
    y: baseY,
    from: [],
  })

  // Only persisted dependsOn creates edges; timestamps and layout are not evidence.
  const gn = graph.value?.nodes ?? []
  const pos = new Map(graphPositions(gn).map(p => [p.id, p]))
  for (const n of gn) {
    const p = pos.get(n.id)!
    list.push({ id: 'graph:' + n.id, role: n.state === 'draft' ? 'draft' : 'agent', label: n.title,
      shortLabel: shortLabel(n.title), provider: n.agentProvider ?? undefined,
      status: n.state === 'succeeded' ? 'done' : n.state === 'canceled' ? 'failed' : n.state,
      x: p.x, y: p.y, from: p.from })
  }
  const mx = list.reduce((m,n) => Math.max(m,n.x),118)
  const genSessions = generationSessions.value
  genSessions.forEach((s, i) => {
    list.push({ id: 'session:' + s.dispatchId, role: 'agent', label: s.taskTitle || `尝试 #${s.attempt}`,
      shortLabel: shortLabel(s.taskTitle || '会话'), provider: s.provider, status: sessionCanvasStatus(s),
      x: mx + 190 + 165 * Math.floor(i/3), y: baseY + 85*(i%3), from: [] })
  })
  const tail = list.reduce((m,n) => Math.max(m,n.x),118) + 165
  if (activeSubmission.value && viewGeneration.value === props.workspace.generation &&
    (!gn.some(n => n.runId === activeSubmission.value!.id) || selectedNodeId.value === 'active-run')) {
    list.push({ id: 'active-run', role: 'agent', label: activeSubmission.value.title,
      shortLabel: shortLabel(activeSubmission.value.title), provider: 'opencode', status: activeRunCanvasStatus(),
      x: tail, y: baseY, from: [] })
  }
  if (showDraftNode.value && !gn.some(n => n.id === editingId.value) && viewGeneration.value === props.workspace.generation) {
    list.push({ id: 'draft', role: 'draft', label: draftTitle.value || '待保存的草稿',
      shortLabel: shortLabel(draftTitle.value || '待保存'), status: 'draft', x: tail, y: baseY + 85, from: [] })
  }

  return list
})

const selectedNodeId = ref<string>(showDraftNode.value ? 'draft' : 'source')

const selectedNode = computed(() =>
  canvasNodes.value.find(n => n.id === selectedNodeId.value) ?? null,
)

const selectedSession = computed<WorkspaceSession | null>(() => {
  if (!selectedNodeId.value.startsWith('session:')) return null
  const dispatchId = selectedNodeId.value.slice('session:'.length)
  return sessions.value.find(s => s.dispatchId === dispatchId) ?? null
})

const selectedGraphNode = computed(() => graph.value?.nodes.find(n => 'graph:' + n.id === selectedNodeId.value))
const selectedGraphAttempt = computed(() => {
  const id = selectedNodeId.value.startsWith('session:') ? selectedNodeId.value.slice(8) : null
  if (!id) return null
  return graph.value?.nodes.flatMap(n => n.attempts).find(a => a.dispatchId === id) ?? null
})
const selectedTarget = computed(() => {
  const session = selectedSession.value
  if (session) return { dispatchId: session.dispatchId, checkoutId: session.checkoutId, workspaceGeneration: session.workspaceGeneration }
  const a = selectedGraphAttempt.value
  if (a) return { dispatchId: a.dispatchId, checkoutId: a.checkoutId, workspaceGeneration: viewGeneration.value }
  const r = activeRunStatusForInspector.value
  return r?.dispatchId ? { dispatchId: r.dispatchId, checkoutId: r.checkoutId, workspaceGeneration: r.generation } : null
})
const historicalCheckout = shallowRef<DevCheckout | null>(null)
const checkoutLookupError = ref('')
const visibleCheckouts = computed(() => historicalCheckout.value ? [...props.checkouts, historicalCheckout.value] : props.checkouts)
let checkoutLookup: AbortController | undefined
watch([selectedTarget, () => props.checkouts], async ([t]) => {
  checkoutLookup?.abort(); historicalCheckout.value = null; checkoutLookupError.value = ''
  if (!t?.checkoutId || !core.value || exactCheckout(props.checkouts, props.workspace, t)) return
  const read = checkoutLookup = new AbortController(), w = props.workspace, c = core.value
  try {
    const rows = await listDevCheckouts(c, w.id, { dispatchId:t.dispatchId, signal:read.signal })
    if (!read.signal.aborted && c === core.value && props.workspace.id === w.id) historicalCheckout.value = exactCheckout(rows.items, w, t)
  } catch (e) { if (!read.signal.aborted) checkoutLookupError.value = devWorkspaceError(e) }
}, { immediate: true })
function selectCanvasNode(id: string) {
  if (graphWrite.value || draftSaving.value) return
  readCtrl?.abort(); sessionRead.value = null; sessionReadError.value = ''; sessionReadLoading.value = false
  if (id !== 'draft' && id !== 'graph:' + editingId.value) showDraftNode.value = false
  selectedNodeId.value = id
  primaryView.value = 'chat'
  if (id.startsWith('session:')) {
    const dispatchId = id.slice('session:'.length)
    setDevWorkspaceLocation(props.workspace.id, dispatchId, selectedSession.value?.workspaceGeneration ?? viewGeneration.value)
    readFrom.value = 'node'
    void recoverSession(dispatchId)
  } else {
    setDevWorkspaceLocation(props.workspace.id)
    const n = selectedGraphNode.value
    if (n?.state === 'draft' && viewGeneration.value === props.workspace.generation && props.workspace.status === 'active') {
      editGraphNode(n)
    } else if (id === 'draft') ensureDraftDefaults()
    else showDraftNode.value = false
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
  if (graphWrite.value || draftSaving.value) return
  viewGeneration.value = props.workspace.generation
  showDraftNode.value = true
  const ticket = stagedInboxTicket.value
  editingId.value = task && clientRunKey ? planNodeId(clientRunKey) : newNodeId()
  const prior = graph.value?.nodes.find(n => n.id === editingId.value)
  if (prior) { selectCanvasNode('graph:' + prior.id); return }
  editingRevision.value = graph.value?.generation === props.workspace.generation ? graph.value.revision : null
  draftSourceTicket.value = ticket?.id ?? null
  draftCriteria.value = task?.acceptanceCriteria.join('\n') ?? ''
  draftDeps.value = []; draftPin.value = task?.recommendation.model ?? null
  draftProvider.value = task?.recommendation.provider ?? 'opencode'
  draftFormError.value = ''; lastAttempt.value = undefined
  stagedPlan.value = task && clientRunKey ? { id: task.id, revision, clientRunKey, recommendedModel: task.recommendation.model } : undefined
  draftTitle.value = task?.title ?? ticket?.title ?? ''
  draftPrompt.value = task ? taskPrompt(task) : composeInboxPrompt()
  draftDirectory.value = runContext.value.directories.length === 1 ? runContext.value.directories[0] : draftDirectory.value
  selectedNodeId.value = 'draft'
  if (!runContext.value.blocked) requestModelCatalog()
}

function discardDraftNode() {
  if (editingSaved.value) { void saveGraphDraft(true); return }
  if (stagedInboxTicket.value?.id === draftSourceTicket.value) clearStagedInboxTicket()
  cancelEditor()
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
  const saved = editingSaved.value
  if (!route || !saved || !draftSaved.value || !graphWritable.value || gatedBy.value) return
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
      key: confirmedDispatchKey(workspace.id, workspace.generation, saved.id),
      title: draftTitle.value,
      prompt: draftPrompt.value,
      directory: draftDirectory.value,
      model: draftModel.value,
    }, modelOptions.value)

    body.tasks[0].actionNodeId = saved.id
    body.tasks[0].graphRevision = graph.value!.revision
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
    if (!attempted.previous(body.clientRunKey)) firstStagedPost = body.clientRunKey
    attempted.bind(body)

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
    }
    attempted.forget(body.clientRunKey)
    if (stagedInboxTicket.value) clearStagedInboxTicket()
    lastAttempt.value = undefined
    stagedPlan.value = undefined
    showDraftNode.value = false
    draftTitle.value = ''
    draftPrompt.value = ''
    void loadGraph()
    selectedNodeId.value = 'active-run'
    emit('action', run.status === 'failed' ? 'Core 已返回失败，正在读取原因。' : 'Core 已登记任务，等待节点回执。')
    void refreshActiveRun(15)
  } catch (error) {
    if (current()) {
      if (firstStagedPost && error instanceof ApiError && [400, 401, 403, 404, 409, 422].includes(error.status)) {
        attempted.forget(firstStagedPost)
      }
      lastAttempt.value = attempted.previous(confirmedDispatchKey(workspace.id, workspace.generation, saved.id))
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
    if (!graphWrite.value) void loadGraph()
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
  const link = devWorkspaceLocation()
  const id = link.workspaceId === workspaceId ? link.dispatchId : ''
  let exactVerified = false
  try {
    if (id) {
      selectedNodeId.value = 'session:' + id
      if (link.generation && link.generation <= props.workspace.generation) viewGeneration.value = link.generation
      // The historical target is independently authorized and loaded first: pagination must not
      // determine what a deep link opens (or prevent access if the list itself is unavailable).
      const hit = await getWorkspaceSession(route, workspaceId, id, request.signal)
      if (!active() || devWorkspaceLocation().dispatchId !== id) return
      if (hit.dispatchId !== id || (link.generation && hit.workspaceGeneration !== link.generation)) throw new Error('指定尝试归属不匹配。')
      exactVerified = true
      sessions.value = [...sessions.value.filter(s => s.dispatchId !== id), hit]
      viewGeneration.value = hit.workspaceGeneration
      void recoverSession(id, hit)
    }
    const page = await listWorkspaceSessions(route, workspaceId, { signal:request.signal })
    if (!active() || devWorkspaceLocation().dispatchId !== id) return
    const retained = id ? sessions.value.find(s => s.dispatchId === id) : null
    sessions.value = retained ? [...page.items.filter(s => s.dispatchId !== id), retained] : page.items
  } catch (error) {
    if (active() && devWorkspaceLocation().dispatchId === id) {
      sessionsError.value = devWorkspaceError(error)
      // Never replace or display another attempt. A missing exact record clears any stale copy.
      if (id && !exactVerified) {
        readCtrl?.abort()
        sessions.value = sessions.value.filter(s => s.dispatchId !== id)
        sessionRead.value = null
      }
    }
  } finally {
    if (active()) sessionsLoading.value = false
  }
}

async function recoverSession(dispatchId: string, known?: WorkspaceSession) {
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
    const refSession = known ?? await getWorkspaceSession(route, workspaceId, dispatchId, request.signal)
    if (!active()) return
    const expected = devWorkspaceLocation()
    if (refSession.dispatchId !== dispatchId || (expected.dispatchId === dispatchId && expected.generation && expected.generation !== refSession.workspaceGeneration)) throw new Error('指定尝试归属不匹配。')
    if (!sessions.value.some(s => s.dispatchId === dispatchId)) sessions.value = [...sessions.value, refSession]
    viewGeneration.value = refSession.workspaceGeneration
    const read = await readWorkspaceSession(route, workspaceId, refSession, source, request.signal)
    if (!active()) return
    if (read.session.dispatchId !== dispatchId || read.session.checkoutId !== refSession.checkoutId ||
      read.session.workspaceGeneration !== refSession.workspaceGeneration) throw new Error('指定尝试归属不匹配。')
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
  if (!displayedBaseline.value) return
  try {
    await navigator.clipboard.writeText(displayedBaseline.value)
  } catch {
    emit('action', '无法访问剪贴板，未复制。'); return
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
  viewGeneration.value = devWorkspaceLocation().generation ?? props.workspace.generation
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
  attempted.clear(); planNodeIds.clear()
  void loadSessions()
}, { immediate: true })

watch(() => props.workspace.generation, next => {
  writeCtrl?.abort(); graphWriteCtrl?.abort(); graphWrite.value = false; draftSaving.value = false
  cancelEditor(); activeSubmission.value = undefined; activeRunDetail.value = undefined; attempted.clear()
  viewGeneration.value = next
  if (devWorkspaceLocation().dispatchId) void loadSessions()
})
watch(viewGeneration, (_, old) => {
  graphReadCtrl?.abort(); graphWriteCtrl?.abort(); graphWrite.value = false; graph.value = null
  editingRevision.value = null; sessionRead.value = null
  if (old !== undefined && selectedSession.value?.workspaceGeneration !== viewGeneration.value && !devWorkspaceLocation().dispatchId && selectedNodeId.value !== 'draft') cancelEditor()
  void loadGraph()
}, { immediate: true })
function pickGeneration(event: Event) {
  setDevWorkspaceLocation(props.workspace.id)
  cancelEditor(); primaryView.value = 'chat'; readCtrl?.abort(); sessionRead.value = null
  viewGeneration.value = Number((event.target as HTMLSelectElement).value)
}

watch(() => props.receiptRevision, () => {
  void loadSessions()
  if (selectedSession.value) void recoverSession(selectedSession.value.dispatchId)
})

watch([
  () => fleet.wsState,
  () => fleet.nodePresenceRevision[props.workspace.desiredNodeId] ?? 0,
], () => {
  if (readFrom.value === 'node' && selectedSession.value && (!selectedSession.value.archiveOnlyReason || selectedSession.value.archiveOnlyReason === 'node_offline')) {
    void recoverSession(selectedSession.value.dispatchId)
  }
})

onMounted(() => {
  document.addEventListener('click', closeTopMenu)
})

onBeforeUnmount(() => {
  checkoutLookup?.abort(); graphReadCtrl?.abort(); graphWriteCtrl?.abort()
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

      <select :value="viewGeneration" @change="pickGeneration" class="gen-select" aria-label="切换代数">
        <option v-for="g in availableGenerations" :key="g" :value="g">
          G{{ g }}{{ g === workspace.generation ? ' · 当前' : ' · 历史' }}
        </option>
      </select>

      <span class="dot-node" :class="{ online: node?.status === 'online' }">
        {{ node?.name ?? '节点不可见' }}
      </span>

      <button
        v-if="displayedBaseline"
        type="button"
        class="sha-chip"
        :class="{ copied: copiedSha }"
        @click="copyPinnedSha"
      >
        <span class="mono">{{ displayedBaseline.slice(0, 7) }}</span>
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
          :graph-writable="graphWritable"
          @persist="persistPlan"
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
            <div role="group" aria-label="工作区布局">
              <button type="button" :aria-pressed="layout === 'split'" @click="setLayout('split')">宽屏分栏</button>
              <button type="button" :aria-pressed="layout === 'stacked'" @click="setLayout('stacked')">纵向</button>
              <small v-if="localLayoutOnly">临时布局，离开此页后不保留。窄屏始终纵向。</small>
            </div>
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
      :selected-id="selectedNodeId"
      @select="selectCanvasNode"
    />

    <!-- 下半区 ~61%：左 75% 无框纯白主区 + 右 25% 无框属性列 -->
    <div class="bottom-split" :class="{ stacked: layout === 'stacked' }">
      <section class="pane-primary" aria-label="节点主视图">
        <div class="primary-bar">
          <div class="primary-title">
            <h2>{{ selectedNode?.label || (selectedNodeId.startsWith('session:') ? '指定派工尝试' : '工作区行动') }}</h2>
            <span v-if="selectedSession" class="ptag mono">
              {{ selectedSession.provider }} · #{{ selectedSession.attempt }}
            </span>
            <span v-else-if="selectedNode?.role === 'draft'" class="ptag">未提交草稿</span>
          </div>

          <div class="primary-tools">
            <button type="button" class="tbtn tbtn-ghost tbtn-xs" :disabled="graphPending || graphWrite || draftSaving"
              aria-label="刷新行动图" @click="loadGraph(true)">刷新行动图</button>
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
          <p v-if="graphError" class="err-line" role="alert">行动图读取失败：{{ graphError }}</p>
          <div v-if="selectedGraphAttempt && !selectedSession" class="primary-inner">
            <b>尝试 #{{ selectedGraphAttempt.attempt }}</b>
            <span>{{ selectedGraphAttempt.receiptReceived ? '已收到最终回执' : '暂无最终回执' }}</span>
            <span v-if="selectedGraphAttempt.headSha">已观测到的提交 <code>{{ selectedGraphAttempt.headSha }}</code></span>
          </div>
          <p v-if="selectedNodeId.startsWith('session:') && !selectedSession" class="muted-line" :role="sessionsError || sessionReadError ? 'alert' : 'status'">
            {{ sessionsError || sessionReadError || '正在定位指定尝试…' }}
          </p>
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
                <div><dt>固定提交</dt><dd class="mono">{{ displayedBaseline || '无本代基线记录' }}</dd></div>
                <div v-if="viewGeneration === workspace.generation && workspace.desiredBaseRef"><dt>引用</dt><dd class="mono">{{ workspace.desiredBaseRef }}</dd></div>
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
          <form v-else-if="draftView" aria-label="行动节点草稿" class="inline-form" @submit.prevent="submitRun">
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

            <label class="wfield">
              <span>验收条件（每行一条）</span>
              <textarea v-model="draftCriteria" class="wtextarea" rows="2" :disabled="graphWrite || draftSaving || !!lastAttempt" />
            </label>
            <fieldset v-if="graph?.nodes.some(n => n.id !== editingId)" class="graph-deps">
              <legend>前置节点</legend>
              <label v-for="dep in graph.nodes.filter(n => n.id !== editingId)" :key="dep.id">
                <input v-model="draftDeps" type="checkbox" :value="dep.id" :disabled="graphWrite || draftSaving || !!lastAttempt"> {{ dep.title }}
              </label>
            </fieldset>
            <p v-if="gatedBy" class="muted-line">{{ gatedBy }}</p>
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
              {{ draftFormError || runContext.blocked }}
            </p>

            <div class="inline-actions">
              <span v-if="draftSaved" class="muted-line" role="status">草稿已保存 · v{{ graph?.revision }}</span>
              <button type="button" class="tbtn tbtn-ghost" :disabled="draftSaving || graphWrite || !!lastAttempt" @click="discardDraftNode">移除草稿</button>
              <button type="button" class="tbtn tbtn-ghost" :disabled="!graphWritable || draftSaved || !!lastAttempt" @click="saveGraphDraft()">保存草稿</button>
              <button
                type="submit"
                class="tbtn tbtn-primary"
                :disabled="!graphWritable || !draftSaved || !!runContext.blocked || !!gatedBy || !draftModel || !draftDirectory"
              >
                {{ draftSaving ? '正在提交…' : '提交任务' }}
              </button>
            </div>
          </form>

          <div v-else-if="selectedGraphNode" class="primary-inner">
            <div class="source-kicker">行动节点 · G{{ viewGeneration }} · {{ selectedGraphNode.state }}</div>
            <p class="prose">{{ selectedGraphNode.prompt }}</p>
            <ul v-if="selectedGraphNode.acceptanceCriteria.length">
              <li v-for="(c,i) in selectedGraphNode.acceptanceCriteria" :key="i">{{ c }}</li>
            </ul>
            <p v-if="!selectedGraphNode.attempts.length" class="muted-line">本节点尚无派工尝试。</p>
            <div v-for="a in selectedGraphNode.attempts" :key="a.dispatchId" class="kv-inline">
              <b>尝试 #{{ a.attempt }}</b>
              <span>{{ a.receiptReceived ? '已收到最终回执' : '暂无最终回执' }}</span>
              <span v-if="a.headSha">已观测到的提交 <code>{{ a.headSha }}</code></span>
              <button class="tbtn tbtn-ghost" type="button" @click="selectCanvasNode('session:' + a.dispatchId)">查看尝试 #{{ a.attempt }}</button>
            </div>
          </div>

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
        :graph-attempt="selectedGraphAttempt"
        :active-run-status="activeRunStatusForInspector"
        :checkouts="visibleCheckouts"
        :target="selectedTarget"
        :checkout-loading="checkoutLoading"
        :checkout-error="checkoutError || checkoutLookupError"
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
  font-size: calc(11.5px * var(--fs));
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
  font-size: calc(11px * var(--fs));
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
  font-size: calc(11px * var(--fs));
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
  font-size: calc(11px * var(--fs));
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
.kv-inline dt { font-size: calc(11px * var(--fs)); color: var(--text-3); }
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
  font-size: calc(11px * var(--fs));
  font-weight: 700;
}
.stream-av.role-assistant { background: #141416; color: #f3f4f8; }
.stream-av.role-user { background: var(--accent-soft); color: var(--accent); }
.stream-av img { width: 100%; height: 100%; object-fit: cover; display: block; }
.stream-av :deep(.i) { width: 14px; height: 14px; }
.stream-copy { display: grid; gap: 4px; min-width: 0; }
.stream-meta { display: flex; align-items: center; gap: 8px; font-size: calc(12px * var(--fs)); color: var(--text-3); }
.stream-meta b { color: var(--text); font-weight: 600; }
.stream-text { font-size: calc(13.5px * var(--fs)); line-height: 1.68; color: var(--text); white-space: pre-wrap; overflow-wrap: anywhere; }

.graph-deps { display: flex; gap: 8px 14px; flex-wrap: wrap; border: 1px solid var(--line); margin: 0; min-width: 0; }
.graph-deps legend { color: var(--text-2); font-size: calc(12px * var(--fs)); }
.bottom-split.stacked { grid-template-columns: minmax(0,1fr); grid-auto-rows: minmax(0,1fr); overflow-y: auto; }
.top-menu [role="group"] { display: grid; border-bottom: 1px solid var(--line); padding-bottom: 3px; }
.top-menu button[aria-pressed="true"] { color: var(--accent); }
@media (max-width: 760px) {
  .ws-detail { grid-template-rows: auto minmax(160px,30vh) auto; height: auto; min-height: 100%; overflow-x: clip; }
  .ws-topbar { flex-wrap: wrap; height: auto; min-height: 44px; padding: 6px; gap: 6px; }
  .topbar-actions { flex-wrap: wrap; }
  .bottom-split { grid-template-columns: minmax(0,1fr); height: auto; }
  .pane-primary { border-right: 0; border-bottom: 1px solid var(--line); min-width: 0; }
  .primary-bar { flex-wrap: wrap; height: auto; gap: 4px; min-height: 44px; padding: 4px 12px; }
  .primary-tools, .inline-actions { flex-wrap: wrap; }
  .primary-body { padding: 12px; }
  .form-row-2 { grid-template-columns: minmax(0,1fr); }
  .bottom-split :deep(.pane-props) { height: auto; }
}
</style>
