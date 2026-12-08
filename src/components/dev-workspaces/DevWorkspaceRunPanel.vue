<script setup lang="ts">
import { computed, onBeforeUnmount, ref, shallowRef, watch } from 'vue'
import Modal from '../ui/Modal.vue'
import DevWorkspacePlanDraft from './DevWorkspacePlanDraft.vue'
import { ApiError } from '../../api/client'
import { draftAttempts, taskPrompt, type DevPlanTask } from '../../services/devPlanDraft'
import OpusIcon from '../ui/OpusIcon.vue'
import { createRequestId, useFleetStore } from '../../stores/fleet'
import { createBoundDevRun, getBoundDevRun, listExecutionHosts, type DevProject, type DevWorkspace } from '../../services/devWorkspaces'
import { createWorkspaceDraftKeys, devWorkspaceError, type FleetRepo } from '../../services/devWorkspacePresentation'
import {
  type BoundWorkspaceRunInput, boundRunContext, routeBlock, selectableOrchModels, TEST_PLAN_MODEL, workspaceRunInput, workspaceRunProgress,
} from '../../services/devWorkspaceRun'
import type { OrchRunDetail } from '../../services/orch'

const props = defineProps<{ workspace: DevWorkspace; project: DevProject; repo?: FleetRepo }>()
const emit = defineEmits<{ action: [message: string]; evidenceChanged: [] }>()
const fleet = useFleetStore()
const core = computed(() => fleet.coreWorkspaceRoute)
const node = computed(() => fleet.nodes.find(item => item.id === props.workspace.desiredNodeId))
const context = computed(() => boundRunContext(props.workspace, props.project, props.repo, node.value, fleet.wsState === 'online'))
const open = ref(false)
const planner = ref<InstanceType<typeof DevWorkspacePlanDraft>>()
const staged = ref<{ id: string; revision: number; clientRunKey: string; recommendedModel: string | null }>()
const attempted = draftAttempts<BoundWorkspaceRunInput>()
const lastAttempt = shallowRef<BoundWorkspaceRunInput>()
const saving = ref(false)
const loading = ref(false)
const catalogError = ref('')
const readError = ref('')
const formError = ref('')
const model = ref('')
const title = ref('')
const prompt = ref('')
const directory = ref('')
const modelInventory = computed(() => fleet.catalogs[`${props.workspace.desiredNodeId}::opencode`])
const catalogBefore = shallowRef<typeof modelInventory.value>()
const confirmedCatalog = computed(() => modelInventory.value && modelInventory.value !== catalogBefore.value ? modelInventory.value : undefined)
const modelOptions = computed(() => selectableOrchModels(confirmedCatalog.value?.models ?? []))
const catalogPending = ref(false)
let modelTimer: ReturnType<typeof setTimeout> | undefined
let pollTimer: ReturnType<typeof setTimeout> | undefined
let write: AbortController | undefined
let read: AbortController | undefined
const idempotency = createWorkspaceDraftKeys(createRequestId)
const submission = ref<{ id: string; title: string; model: string; workspaceId: string; generation: number }>()
const result = ref<OrchRunDetail>()
const progress = computed(() => submission.value
  ? workspaceRunProgress(result.value, submission.value.workspaceId, submission.value.generation)
  : undefined)

function requestModelCatalog() {
  model.value = ''
  catalogBefore.value = modelInventory.value
  catalogError.value = ''
  if (modelTimer) clearTimeout(modelTimer)
  catalogPending.value = !context.value.blocked && fleet.requestModels(props.workspace.desiredNodeId, 'opencode')
  if (!catalogPending.value) {
    catalogError.value = '无法请求模型目录，请检查节点与 Fleet 连接。'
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

function startForm(task?: DevPlanTask, revision = 0, clientRunKey = '') {
  if (context.value.blocked || !core.value) return
  if (task && !clientRunKey) return
  lastAttempt.value = task ? attempted.previous(clientRunKey) : undefined
  staged.value = task ? { id: task.id, revision, clientRunKey, recommendedModel: task.recommendation.model } : undefined
  title.value = task?.title ?? ''
  prompt.value = task ? taskPrompt(task) : ''
  formError.value = ''
  directory.value = context.value.directories.length === 1 ? context.value.directories[0] : ''
  open.value = true
  requestModelCatalog()
}
function restoreAttempt() {
  const previous = lastAttempt.value?.tasks[0]
  if (!previous) return
  title.value = previous.title
  prompt.value = previous.payload.prompt
  directory.value = previous.payload.cwd
  model.value = modelOptions.value.some(option => option.id === previous.payload.model) ? previous.payload.model : ''
  formError.value = ''
}
function closeForm() {
  if (saving.value) return
  open.value = false
  if (modelTimer) clearTimeout(modelTimer)
}

function reset() {
  if (modelTimer) clearTimeout(modelTimer)
  if (pollTimer) clearTimeout(pollTimer)
  write?.abort()
  read?.abort()
  open.value = false
  saving.value = false
  loading.value = false
  submission.value = undefined
  staged.value = undefined
  lastAttempt.value = undefined
  attempted.clear()
  result.value = undefined
  idempotency.clear()
}
watch(() => [core.value, props.workspace.id], reset)
watch(() => [props.workspace.generation, props.workspace.status], () => {
  if (open.value && !saving.value) closeForm()
})
onBeforeUnmount(reset)

async function refreshResult(remaining = 0) {
  const route = core.value
  const target = submission.value
  if (!route || !target) return
  if (pollTimer) clearTimeout(pollTimer)
  read?.abort()
  const request = read = new AbortController()
  const current = () => core.value === route && read === request && !request.signal.aborted && target === submission.value
  loading.value = true
  readError.value = ''
  try {
    const value = await getBoundDevRun(route, target.id, request.signal)
    if (!current()) return
    result.value = value
    emit('evidenceChanged')
  } catch (error) {
    if (current()) readError.value = devWorkspaceError(error)
  } finally {
    if (current()) {
      loading.value = false
      if (remaining > 0 && !progress.value?.done) pollTimer = setTimeout(() => { void refreshResult(remaining - 1) }, 2_500)
    }
  }
}

async function submit() {
  const route = core.value
  const workspace = props.workspace
  if (!route || !open.value || saving.value) return
  formError.value = ''
  const request = write = new AbortController()
  const current = () => core.value === route && write === request && !request.signal.aborted && props.workspace.id === workspace.id
  saving.value = true
  let firstStagedPost: string | undefined
  try {
    if (staged.value?.recommendedModel && model.value !== staged.value.recommendedModel) {
      throw new Error('所选模型与这条草案推荐不符，不会替换为其他模型。')
    }
    const body = workspaceRunInput(workspace, props.project, context.value, {
      key: staged.value?.clientRunKey || idempotency.key([workspace.id, String(workspace.generation), directory.value, model.value, title.value.trim(), prompt.value.trim()]),
      title: title.value, prompt: prompt.value, directory: directory.value, model: model.value,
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
    if (staged.value) {
      if (!attempted.previous(body.clientRunKey)) firstStagedPost = body.clientRunKey
      attempted.bind(body)
    }
    const run = await createBoundDevRun(route, body, request.signal)
    if (!current()) return
    result.value = undefined
    submission.value = { id: run.id, title: run.title, model: body.tasks[0].payload.model, workspaceId: workspace.id, generation: body.tasks[0].workspaceGeneration }
    if (staged.value) {
      planner.value?.markSubmitted(staged.value.revision, staged.value.id, run.id)
      attempted.forget(staged.value.clientRunKey)
    }
    lastAttempt.value = undefined
    staged.value = undefined
    idempotency.clear()
    open.value = false
    emit('action', run.status === 'failed' ? 'Core 已返回失败，正在读取原因。' : 'Core 已登记任务，等待节点回执。')
    void refreshResult(15)
  } catch (error) {
    if (current()) {
      // A definitive rejection on the first POST cannot have accepted it. An earlier unknown
      // result must stay pinned even if a later retry is rejected after conditions changed.
      if (firstStagedPost && error instanceof ApiError && [400, 401, 403, 404, 409, 422].includes(error.status)) {
        attempted.forget(firstStagedPost)
      }
      lastAttempt.value = staged.value ? attempted.previous(staged.value.clientRunKey) : undefined
      formError.value = devWorkspaceError(error)
    }
  } finally {
    if (current()) saving.value = false
  }
}
</script>

<template>
  <section v-if="workspace.status === 'active' || submission" class="ws-run" aria-label="隔离派工">
    <div class="ws-run-header">
      <div>
        <strong>隔离派工</strong>
        <p v-if="context.blocked">{{ context.blocked }}</p>
        <p v-else>在固定提交上创建工作树，按你选的 OpenCode 模型执行。</p>
      </div>
      <div class="ws-run-entry">
        <DevWorkspacePlanDraft ref="planner" :workspace="workspace" :core="core" :manual-block="context.blocked"
          @manual="startForm()" @stage="startForm" />
        <button v-if="workspace.status === 'active'" class="btn btn-ghost" type="button"
          :disabled="!!context.blocked || !core" @click="startForm()">
          <OpusIcon name="tasks" /> 从此工作区运行
        </button>
      </div>
    </div>
    <div v-if="submission" class="ws-run-receipt">
      <div>
        <strong>{{ submission.title }} · 第 {{ submission.generation }} 代</strong>
        <p>{{ progress?.message }}</p>
        <p v-if="progress?.code">{{ devWorkspaceError(new Error(progress.code)) }}</p>
        <p v-if="readError" role="alert">读取运行状态失败：{{ readError }}</p>
        <small>任务 ID <code>{{ submission.id }}</code></small>
      </div>
      <button class="btn btn-ghost" type="button" :disabled="loading" @click="refreshResult()">刷新运行状态</button>
    </div>
    <Modal :open="open" title="提交隔离任务" description="使用当前工作区的固定提交和节点。不回退到共享目录或默认模型。" @close="closeForm">
      <form class="ws-run-form" @submit.prevent="submit">
        <p v-if="staged">仅预填草案中的 {{ staged.id }}，不会提交其他项。执行节点：{{ node?.name }}（{{ workspace.desiredNodeId }}）；提供方：OpenCode。{{ staged.recommendedModel ? '请选取推荐的确切模型：' + staged.recommendedModel : '草案未指定模型，请从当前目录中选择。' }}</p>
        <div v-if="lastAttempt" class="ws-run-model-row">
          <small>上次提交可能已登记。请勿丢弃草案或离开此页；原样重试只会核对同一任务。</small>
          <button type="button" class="btn btn-ghost" :disabled="saving || catalogPending" @click="restoreAttempt">恢复上次提交内容</button>
        </div>
        <label>任务标题<input v-model="title" required maxlength="200" :disabled="saving" data-initial-focus></label>
        <label>任务要求<textarea v-model="prompt" required rows="4" maxlength="12000" :disabled="saving"></textarea></label>
        <label>源仓库目录
          <select v-model="directory" required :disabled="saving">
            <option value="" disabled>请选择节点已识别的仓库目录</option>
            <option v-for="path in context.directories" :key="path" :value="path">{{ path }}</option>
          </select>
        </label>
        <label>OpenCode 模型
          <select v-model="model" required :disabled="saving || catalogPending || !modelOptions.length">
            <option value="" disabled>{{ catalogPending ? '等待节点回报目录…' : '请选择确切模型' }}</option>
            <option v-for="option in modelOptions" :key="option.id" :value="option.id">{{ option.label }} · {{ option.id }}</option>
          </select>
        </label>
        <div class="ws-run-model-row">
          <small v-if="catalogError" role="alert">{{ catalogError }}</small>
          <small v-else-if="confirmedCatalog && !modelOptions.some(option => option.id === TEST_PLAN_MODEL)">计划验收模型 {{ TEST_PLAN_MODEL }} 不在此节点本次目录。不会自动换模型。</small>
          <button type="button" class="btn btn-ghost" :disabled="saving || catalogPending || !!context.blocked" @click="requestModelCatalog">刷新模型目录</button>
        </div>
        <p v-if="context.blocked || formError" class="ws-run-error" role="alert">{{ context.blocked || formError }}</p>
        <div class="ws-run-actions">
          <button class="btn btn-ghost" type="button" :disabled="saving" @click="closeForm">取消</button>
          <button class="btn btn-primary" type="submit" :disabled="saving || !!context.blocked || !model || !directory || (!!staged?.recommendedModel && model !== staged.recommendedModel)">
            {{ saving ? '正在提交…' : '提交任务' }}
          </button>
        </div>
      </form>
    </Modal>
  </section>
</template>

<style scoped>
.ws-run { padding: 10px 0; margin-top: 10px; border-top: 1px solid var(--line); }
.ws-run-entry { display: flex; flex-wrap: wrap; gap: 6px; }
.ws-run-header, .ws-run-receipt, .ws-run-actions, .ws-run-model-row { display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; }
.ws-run-header p, .ws-run-receipt p, .ws-run-form p { margin: 0; line-height: 1.55; color: var(--muted, var(--text-2)); font-size: calc(12.5px * var(--fs)); }
.ws-run-receipt { margin-top: 9px; padding: 9px; border-radius: var(--r-sm); background: var(--surface-2); overflow-wrap: anywhere; }
.ws-run-form { display: grid; gap: 9px; }
.ws-run-form label { display: grid; gap: 5px; font-weight: 600; }
.ws-run-form input, .ws-run-form textarea, .ws-run-form select { width: 100%; min-width: 0; box-sizing: border-box; background: var(--surface-2); color: var(--text); border: 1px solid var(--line); border-radius: var(--r-sm); font: inherit; padding: 7px; }
.ws-run-form option { color: var(--text); background: var(--solid); }
.ws-run-actions { justify-content: flex-end; }
.ws-run-form .ws-run-error { color: var(--danger, #c75257); }
</style>
