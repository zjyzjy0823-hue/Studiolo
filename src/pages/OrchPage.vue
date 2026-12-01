<script setup lang="ts">
import { computed, onUnmounted, reactive, ref, shallowRef, watch } from 'vue'
import { ApiError } from '../api/client'
import FleetCoreSignIn from '../components/chat/FleetCoreSignIn.vue'
import { PROVIDER_META } from '../components/chat/providerMeta'
import OpusIcon from '../components/ui/OpusIcon.vue'
import { confirmAction } from '../composables/useConfirm'
import {
  cancelOrchRun, currentOrchDispatch, decideOrchGate, getOrchRun, listOrchRuns, orderOrchTasks,
  type GateDecision, type OrchDispatch, type OrchGate, type OrchRun, type OrchRunTree,
} from '../services/orch'
import { sessionKey, useFleetStore } from '../stores/fleet'
import type { AdapterProvider } from '../types/fleet'

const props = defineProps<{ mobile?: boolean }>()
const emit = defineEmits<{ action: [message: string]; mobileDetail: [open: boolean] }>()
const fleet = useFleetStore()

type Route = NonNullable<typeof fleet.coreWorkspaceRoute>
type RequestScope = { route: Route; signal: AbortSignal; reads: Map<string, Promise<void>> }
type RunAction = { kind: 'cancel'; run: OrchRun }
  | { kind: 'decide'; gate: OrchGate; decision: GateDecision; note: string }

const statusLabels: Record<string, string> = {
  queued: '排队中', running: '运行中', succeeded: '成功', failed: '失败', canceled: '已取消',
  pending: '待处理', ready: '就绪', dispatched: '已派发', skipped: '已跳过', leased: '已领取',
  expired: '已过期', approved: '已批准', denied: '已拒绝',
}
const dateFormat = new Intl.DateTimeFormat('zh-CN', { dateStyle: 'medium', timeStyle: 'short' })
const runs = ref<OrchRun[]>([])
const nextCursor = ref<string | null>(null)
const selectedId = ref('')
const detail = shallowRef<OrchRunTree>()
const mobileDetail = ref(false)
const listLoading = ref(false)
const listError = shallowRef<{ message: string; more: boolean }>()
const detailError = ref('')
const progress = reactive(new Map<string, { finished: number; total: number }>())
const progressErrors = reactive(new Set<string>())
const progressLoading = ref(false)
const gateNotes = reactive<Record<string, string>>({})
const actionPending = ref(false)
const actionError = shallowRef<{ message: string; retry?: RunAction }>()
const openingDispatch = ref('')
const sessionError = shallowRef<{ message: string; dispatch: OrchDispatch }>()
let scope: RequestScope | undefined
let releaseSessionOpen: (() => void) | undefined

const tasks = computed(() => orderOrchTasks(detail.value?.tasks ?? []).map(task => ({
  task, dispatch: currentOrchDispatch(task),
})))
const taskKeys = computed(() => new Map(detail.value?.tasks.map(task => [task.id, task.key])))
const pendingGates = computed(() => detail.value?.gates.filter(gate => gate.status === 'pending') ?? [])
const settledGates = computed(() => detail.value?.gates.filter(gate => gate.status !== 'pending') ?? [])
const hasRunningRun = computed(() => runs.value.some(run => run.status === 'running'))
const runRows = computed(() => runs.value.map(run => ({ run, counts: taskProgress(run) })))

function errorText(error: unknown, fallback: string) {
  return error instanceof ApiError ? error.message : fallback
}

function taskProgress(run: OrchRun) {
  const counts = run.summary?.taskCounts
  if (counts) {
    return { finished: counts.succeeded ?? 0, total: Object.values(counts).reduce((sum, count) => sum + count, 0) }
  }
  return progress.get(run.id)
}

function updateRun(run: OrchRun) {
  const index = runs.value.findIndex(item => item.id === run.id)
  if (index >= 0) runs.value[index] = run
}

function readRun(requestScope: RequestScope, id: string, fresh = false): Promise<void> {
  const existing = requestScope.reads.get(id)
  if (existing && !fresh) return existing
  const { route, signal, reads } = requestScope
  const isCurrent = () => !signal.aborted && reads.get(id) === request
  const request = getOrchRun(route, id, signal).then(tree => {
    if (!isCurrent()) return
    updateRun(tree.run)
    progress.set(id, { finished: tree.tasks.filter(task => task.status === 'succeeded').length, total: tree.tasks.length })
    progressErrors.delete(id)
    if (selectedId.value === id) {
      detail.value = tree
      detailError.value = ''
    }
  }).catch(error => {
    if (!isCurrent()) return
    const run = runs.value.find(item => item.id === id)
    if (run && !taskProgress(run)) progressErrors.add(id)
    if (selectedId.value === id) detailError.value = errorText(error, '无法加载编排详情。')
  }).finally(() => {
    if (reads.get(id) === request) reads.delete(id)
  })
  reads.set(id, request)
  return request
}

async function fillProgress(requestScope: RequestScope, candidates = runs.value) {
  if (progressLoading.value) return
  progressLoading.value = true
  // The list only has task counts for terminal runs. Share these reads with detail selection.
  const queue = candidates.filter(run => !taskProgress(run)).values()
  try {
    await Promise.all(Array.from({ length: 4 }, async () => {
      for (const { id } of queue) {
        if (requestScope.signal.aborted) return
        await readRun(requestScope, id)
      }
    }))
  } finally {
    if (!requestScope.signal.aborted) progressLoading.value = false
  }
}

async function loadRuns(more = false) {
  const requestScope = scope
  if (!requestScope || listLoading.value || progressLoading.value || (more && !nextCursor.value)) return
  const { route, signal } = requestScope
  listLoading.value = true
  listError.value = undefined
  try {
    const page = await listOrchRuns(route, more ? nextCursor.value : null, signal)
    if (signal.aborted) return
    const items = page.items.sort((a, b) => Date.parse(b.createdAt) - Date.parse(a.createdAt))
    if (more) {
      const seen = new Set(runs.value.map(run => run.id))
      runs.value.push(...items.filter(run => !seen.has(run.id)))
    } else {
      runs.value = items
      progress.clear()
      progressErrors.clear()
      if (!runs.value.some(run => run.id === selectedId.value)) {
        selectedId.value = props.mobile ? '' : (runs.value[0]?.id ?? '')
      } else {
        void readRun(requestScope, selectedId.value)
      }
    }
    nextCursor.value = page.nextCursor
    void fillProgress(requestScope, items)
  } catch (error) {
    if (!signal.aborted) listError.value = { message: errorText(error, '无法加载编排列表。'), more }
  } finally {
    if (!signal.aborted) listLoading.value = false
  }
}

function retryProgress() {
  if (scope) void fillProgress(scope)
}

function retryDetail() {
  if (scope && selectedId.value) void readRun(scope, selectedId.value)
}

function selectRun(id: string) {
  selectedId.value = id
  if (props.mobile) {
    mobileDetail.value = true
    emit('mobileDetail', true)
  }
}

function closeMobileDetail() {
  if (!mobileDetail.value) return false
  mobileDetail.value = false
  selectedId.value = ''
  emit('mobileDetail', false)
  return true
}
defineExpose({ handleMobileBack: closeMobileDetail })

watch(() => props.mobile, mobile => {
  if (mobile) return
  mobileDetail.value = false
  emit('mobileDetail', false)
  if (!selectedId.value) selectedId.value = runs.value[0]?.id ?? ''
})

watch(selectedId, id => {
  releaseSessionOpen?.()
  detail.value = undefined
  detailError.value = ''
  actionError.value = undefined
  sessionError.value = undefined
  if (scope && id) void readRun(scope, id)
})

watch([selectedId, hasRunningRun], ([id, running], _, onCleanup) => {
  const requestScope = scope
  if (!requestScope || !id || !running) return
  const timer = setInterval(() => {
    if (!actionPending.value) void readRun(requestScope, id)
  }, 5000)
  onCleanup(() => clearInterval(timer))
})

watch(() => fleet.coreWorkspaceRoute, (route, _, onCleanup) => {
  closeMobileDetail()
  selectedId.value = ''
  detail.value = undefined
  runs.value = []
  nextCursor.value = null
  listError.value = undefined
  listLoading.value = false
  actionPending.value = false
  progress.clear()
  progressErrors.clear()
  progressLoading.value = false
  for (const key of Object.keys(gateNotes)) delete gateNotes[key]
  if (!route) {
    scope = undefined
    return
  }
  const controller = new AbortController()
  scope = { route, signal: controller.signal, reads: new Map() }
  onCleanup(() => controller.abort())
  void loadRuns()
}, { immediate: true })

onUnmounted(() => {
  releaseSessionOpen?.()
  if (mobileDetail.value) emit('mobileDetail', false)
})

async function performAction(action: RunAction) {
  const requestScope = scope
  const id = selectedId.value
  if (!requestScope || !id || listLoading.value || actionPending.value) return
  const { route, signal } = requestScope
  actionPending.value = true
  actionError.value = undefined
  try {
    if (action.kind === 'cancel') {
      if (!(await confirmAction(`取消「${action.run.title}」？`)) || signal.aborted) return
      const { run } = await cancelOrchRun(route, action.run.id, signal)
      if (signal.aborted) return
      updateRun(run)
      if (detail.value?.run.id === id) detail.value = { ...detail.value, run }
      emit('action', run.status === 'canceled' ? '已取消编排。' : '编排已结束。')
    } else {
      const gate = await decideOrchGate(route, action.gate.id, action.decision, action.note, signal)
      if (signal.aborted) return
      delete gateNotes[gate.id]
      if (detail.value?.run.id === id) {
        detail.value = { ...detail.value, gates: detail.value.gates.map(item => item.id === gate.id ? gate : item) }
      }
      emit('action', gate.status === 'approved' ? '已批准。' : '已拒绝。')
    }
    await readRun(requestScope, id, true)
  } catch (error) {
    if (signal.aborted || selectedId.value !== id) return
    const message = errorText(error, '无法提交编排操作。')
    if (error instanceof ApiError && error.status === 409) {
      actionError.value = { message }
      await readRun(requestScope, id, true)
    } else {
      actionError.value = { message, retry: action }
    }
  } finally {
    if (!signal.aborted) actionPending.value = false
  }
}

function decide(gate: OrchGate, decision: GateDecision) {
  void performAction({ kind: 'decide', gate, decision, note: gateNotes[gate.id]?.trim() ?? '' })
}

function openDispatchSession(dispatch: OrchDispatch) {
  const { nodeId, sessionId } = dispatch
  if (!sessionId || openingDispatch.value) return
  sessionError.value = undefined
  if (!Object.hasOwn(PROVIDER_META, dispatch.provider)) {
    sessionError.value = { message: '无法打开会话：当前客户端不支持该 provider。', dispatch }
    return
  }
  const provider = dispatch.provider as AdapterProvider
  const target = { nodeId, provider, sessionId }
  const key = sessionKey(nodeId, provider, sessionId)
  if (fleet.sessionsByKey[key]) {
    fleet.openNotifiedSession(key)
    return
  }

  openingDispatch.value = dispatch.id
  let stopWatching: (() => void) | undefined
  function release() {
    stopWatching?.()
    clearTimeout(timer)
    openingDispatch.value = ''
    releaseSessionOpen = undefined
  }
  function fail(message: string) {
    release()
    sessionError.value = { message, dispatch }
  }
  function sendOpen() {
    stopWatching?.()
    try {
      fleet.openSession({ ...target, onOpened: openedKey => {
        if (releaseSessionOpen !== release) return
        release()
        fleet.openNotifiedSession(openedKey)
      } })
    } catch (error) {
      fail(error instanceof Error ? error.message : '无法打开会话。')
    }
  }
  const timer = setTimeout(() => fail('打开会话超时，请确认节点在线。'), 15_000)
  releaseSessionOpen = release
  if (fleet.wsState === 'online') {
    sendOpen()
  } else {
    stopWatching = watch(() => fleet.wsState, state => { if (state === 'online') sendOpen() })
    fleet.connectSocket()
  }
}
</script>

<template>
  <div class="orch-page" :class="{ 'mpage push': mobile && mobileDetail }">
    <div v-if="mobile && mobileDetail" class="navbar">
      <button class="icon-btn" type="button" aria-label="返回编排列表" @click="closeMobileDetail"><OpusIcon name="chevL" /></button>
      <div class="t">编排详情</div>
    </div>
    <header v-else class="ph">
      <div><h1>编排</h1><div class="sub">查看运行进度、任务派发和审批</div></div>
      <div class="actions">
        <button class="icon-btn" type="button" aria-label="刷新编排" :disabled="!fleet.coreWorkspaceRoute || listLoading || progressLoading || actionPending" @click="loadRuns()">
          <OpusIcon name="sync" />
        </button>
      </div>
    </header>

    <FleetCoreSignIn v-if="fleet.coreSignInUrl" feature="编排" />
    <div v-else-if="!fleet.coreWorkspaceRoute" class="cleared" role="status">Core 连接尚未就绪。</div>
    <template v-else>
      <div v-if="listError && !mobileDetail" class="notice danger orch-error" role="alert">
        <span>{{ listError.message }}</span>
        <button class="btn btn-sm btn-ghost" type="button" @click="loadRuns(listError.more)">重试</button>
      </div>
      <div v-if="!runs.length && listLoading" class="cleared" role="status">正在加载编排…</div>
      <div v-else-if="!runs.length && !listError" class="cleared">
        <OpusIcon name="branch" />
        <strong>还没有编排任务</strong>
        <span>目前只能通过 API 创建编排任务。</span>
      </div>
      <div v-else-if="runs.length" class="orch-layout" :class="{ 'orch-mobile': mobile }">
        <section v-if="!mobileDetail" class="orch-list" aria-label="编排列表">
          <ul class="mat-solid orch-runs">
            <li v-for="{ run, counts } in runRows" :key="run.id">
              <button class="orch-run" :aria-pressed="selectedId === run.id" type="button" @click="selectRun(run.id)">
                <span class="orch-row"><strong>{{ run.title }}</strong><span class="chip orch-status" :data-status="run.status">{{ statusLabels[run.status] ?? run.status }}</span></span>
                <span class="orch-row orch-meta">
                  <time :datetime="run.createdAt">{{ dateFormat.format(new Date(run.createdAt)) }}</time>
                  <span v-if="counts" class="num">{{ counts.finished }}/{{ counts.total }} 任务完成</span>
                  <span v-else>{{ progressErrors.has(run.id) ? '进度暂不可用' : '正在读取进度…' }}</span>
                </span>
              </button>
            </li>
          </ul>
          <div v-if="progressErrors.size" class="notice danger orch-error" role="alert">
            <span>部分任务进度加载失败。</span>
            <button class="btn btn-sm btn-ghost" type="button" :disabled="progressLoading" @click="retryProgress">重试进度</button>
          </div>
          <button v-if="nextCursor" class="btn btn-ghost orch-more" type="button" :disabled="listLoading || progressLoading" @click="loadRuns(true)">
            {{ listLoading ? '正在加载…' : '加载更多' }}
          </button>
        </section>

        <section v-if="!mobile || mobileDetail" class="orch-detail" aria-label="编排详情">
          <div v-if="detailError" class="notice danger orch-error" role="alert">
            <span>{{ detailError }}</span>
            <button class="btn btn-sm btn-ghost" type="button" @click="retryDetail">重试</button>
          </div>
          <div v-else-if="!detail && selectedId" class="cleared" role="status">正在加载详情…</div>
          <template v-if="detail">
            <header class="orch-row">
              <div>
                <h2>{{ detail.run.title }}</h2>
                <span class="chip orch-status" :data-status="detail.run.status">{{ statusLabels[detail.run.status] ?? detail.run.status }}</span>
              </div>
              <button v-if="detail.run.status === 'queued' || detail.run.status === 'running'" type="button" class="btn btn-danger" :disabled="actionPending || listLoading" @click="performAction({ kind: 'cancel', run: detail.run })">取消 Run</button>
            </header>

            <div v-if="actionError" class="notice danger orch-error" role="alert">
              <span>{{ actionError.message }}</span>
              <button v-if="actionError.retry" class="btn btn-sm btn-ghost" type="button" :disabled="actionPending || listLoading" @click="performAction(actionError.retry)">重试</button>
              <button v-else class="btn btn-sm btn-ghost" type="button" @click="actionError = undefined; retryDetail()">刷新详情</button>
            </div>
            <details v-if="pendingGates.length" class="orch-approval">
              <summary class="notice warn"><OpusIcon name="lock" /><strong>等待你批准</strong><span>{{ pendingGates.length }} 项</span><OpusIcon name="chevD" /></summary>
              <section v-for="gate in pendingGates" :key="gate.id" class="orch-gate">
                <strong>{{ gate.summary || gate.kind }}</strong>
                <div class="orch-meta">{{ gate.kind }} · {{ gate.risk }}<template v-if="gate.taskId && taskKeys.has(gate.taskId)"> · {{ taskKeys.get(gate.taskId) }}</template></div>
                <label class="orch-note">备注（可选）
                  <textarea v-model="gateNotes[gate.id]" class="input" rows="2" maxlength="500" :disabled="actionPending" />
                </label>
                <div class="orch-buttons">
                  <button class="btn btn-danger" type="button" :disabled="actionPending || listLoading" @click="decide(gate, 'deny')">拒绝</button>
                  <button class="btn btn-primary" type="button" :disabled="actionPending || listLoading" @click="decide(gate, 'approve')">批准</button>
                </div>
              </section>
            </details>

            <h3>任务</h3>
            <div v-if="sessionError" class="notice danger orch-error" role="alert">
              <span>{{ sessionError.message }}</span>
              <button class="btn btn-sm btn-ghost" type="button" @click="openDispatchSession(sessionError.dispatch)">重试</button>
            </div>
            <div v-if="!tasks.length" class="cleared">此 Run 没有任务。</div>
            <ol v-else class="orch-tasks">
              <li v-for="{ task, dispatch } in tasks" :key="task.id" class="card mat-solid orch-task" :class="{ 'orch-dependent': task.dependsOn.length }">
                <div class="orch-row">
                  <div><strong>{{ task.title }}</strong><div class="mono orch-meta">{{ task.key }}</div></div>
                  <span class="chip orch-status" :data-status="task.status">{{ statusLabels[task.status] ?? task.status }}</span>
                </div>
                <div v-if="task.dependsOn.length" class="orch-meta">依赖 <span class="mono">{{ task.dependsOn.join('、') }}</span></div>
                <div class="orch-meta orch-task-info">
                  <span class="num">尝试 {{ task.attempts }}/{{ task.maxAttempts }}</span>
                  <span>Provider {{ task.provider || dispatch?.provider || '未绑定' }}</span>
                </div>
                <div class="orch-row orch-dispatch">
                  <template v-if="dispatch">
                    <div>
                      <span class="orch-meta">派发 · {{ statusLabels[dispatch.status] ?? dispatch.status }}</span>
                      <span v-if="dispatch.sessionId" class="mono" :title="dispatch.sessionId">{{ dispatch.sessionId.length > 8 ? dispatch.sessionId.slice(0, 8) + '…' : dispatch.sessionId }}</span>
                      <span v-else class="orch-meta">尚无会话</span>
                    </div>
                    <button v-if="dispatch.sessionId" class="btn btn-sm btn-ghost" type="button" :disabled="!!openingDispatch" @click="openDispatchSession(dispatch)">
                      <OpusIcon name="chat" />{{ openingDispatch === dispatch.id ? '正在打开…' : '打开会话' }}
                    </button>
                  </template>
                  <span v-else class="orch-meta">暂无派发</span>
                </div>
              </li>
            </ol>

            <template v-if="settledGates.length">
              <h3>审批记录</h3>
              <section v-for="gate in settledGates" :key="gate.id" class="card mat-solid orch-gate">
                <div class="orch-row"><strong>{{ gate.summary || gate.kind }}</strong><span class="chip orch-status" :data-status="gate.status">{{ statusLabels[gate.status] ?? gate.status }}</span></div>
                <div v-if="gate.decisionNote" class="orch-meta">{{ gate.decisionNote }}</div>
              </section>
            </template>
          </template>
        </section>
      </div>
    </template>
  </div>
</template>

<style scoped>
.orch-page { padding-block: 4px; }
.orch-layout { display: grid; grid-template-columns: minmax(220px, 1fr) minmax(0, 2fr); gap: 20px; }
.orch-mobile { grid-template-columns: minmax(0, 1fr); }
.orch-layout > *, .orch-row > :first-child { min-width: 0; }
.orch-list, .orch-detail, .orch-tasks, .orch-gate, .orch-task { display: grid; gap: 12px; align-content: start; }
.orch-runs, .orch-tasks { list-style: none; margin: 0; padding: 0; }
.orch-runs { border-radius: var(--r-lg); }
.orch-layout:not(.orch-mobile) .orch-list { position: sticky; top: 0; align-self: start; }
.orch-layout:not(.orch-mobile) .orch-runs { max-height: 65dvh; overflow-y: auto; scrollbar-gutter: stable; }
.orch-runs > li + li { border-top: 1px solid var(--line); }
.orch-run { display: grid; gap: 6px; padding: 12px; width: 100%; border-radius: var(--r-md); text-align: left; }
.orch-run:hover { background: var(--surface-2); }
.orch-run[aria-pressed="true"] { background: var(--accent-soft); box-shadow: inset 0 0 0 1px var(--accent-line); }
.orch-row { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.orch-row.orch-meta, .orch-error { flex-wrap: wrap; }
.orch-page :is(h2, h3, strong, .orch-meta) { overflow-wrap: anywhere; }
.orch-detail :is(h2, h3) { margin: 0; }
.orch-detail h2 { margin-bottom: 4px; }
.orch-meta { color: var(--text-2); font-size: calc(12px * var(--fs)); }
.orch-status { height: auto; min-height: 24px; flex: none; }
.orch-status:is([data-status="succeeded"], [data-status="approved"]) { color: var(--ok); background: var(--ok-soft); }
.orch-status:is([data-status="failed"], [data-status="denied"]) { color: var(--danger); background: var(--danger-soft); }
.orch-status:is([data-status="running"], [data-status="dispatched"], [data-status="leased"]) {
  color: var(--tok-property);
  background: color-mix(in srgb, var(--tok-property) 12%, var(--solid));
}
.orch-status[data-status="canceled"] { background: var(--line-strong); }
.orch-status[data-status="expired"] { color: var(--warn); background: var(--warn-soft); }
.orch-more { justify-self: start; }
.orch-approval { border-radius: var(--r-lg); background: var(--surface-2); }
.orch-approval > summary { cursor: pointer; align-items: center; }
.orch-approval > summary::-webkit-details-marker { display: none; }
.orch-approval > summary > .i:last-child { margin-inline-start: auto; }
.orch-approval[open] > summary > .i:last-child { rotate: 180deg; }
.orch-gate { padding: 12px; }
.orch-note { display: grid; gap: 4px; }
.orch-note textarea { min-height: 4em; padding-block: 6px; resize: vertical; }
.orch-buttons, .orch-task-info, .orch-dispatch > div { display: flex; flex-wrap: wrap; gap: 8px 12px; align-items: center; }
.orch-buttons { justify-content: end; }
.orch-task { gap: 6px; min-width: 0; }
.orch-dependent { border-inline-start: 3px solid var(--line-strong); }
.orch-dispatch { border-top: 1px solid var(--line); padding-top: 8px; }

@media (max-width: 950px) {
  .orch-layout:not(.orch-mobile) { grid-template-columns: minmax(190px, 1fr) minmax(0, 1.5fr); gap: 12px; }
}
</style>
