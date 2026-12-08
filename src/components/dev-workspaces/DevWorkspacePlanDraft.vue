<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import Modal from '../ui/Modal.vue'
import OpusIcon from '../ui/OpusIcon.vue'
import { ApiError } from '../../api/client'
import { generateDevPlanDraft, type DevWorkspace, type DevWorkspaceCore } from '../../services/devWorkspaces'
import { createRequestId } from '../../stores/fleet'
import { checkedPlan, draftItemKeys, stageBlock, type DevPlanTask } from '../../services/devPlanDraft'

const props = defineProps<{ workspace: DevWorkspace; core: DevWorkspaceCore | null | undefined; manualBlock: string; graphWritable: boolean }>()
const emit = defineEmits<{ stage: [task: DevPlanTask, revision: number, clientRunKey: string]; manual: []; persist: [items: { task: DevPlanTask; key: string }[]] }>()
const open = ref(false)
const goal = ref('')
const pending = ref(false)
const error = ref('')
const tasks = ref<DevPlanTask[]>([])
const submitted = ref<Record<string, string>>({})
const revision = ref(0)
const keys = draftItemKeys(createRequestId)
const canGenerate = computed(() => !!props.core && props.workspace.status === 'active'
  && !tasks.value.length && !pending.value && !!goal.value.trim() && goal.value.trim().length <= 2000)
let request: AbortController | undefined
let timer: ReturnType<typeof setTimeout> | undefined

function stopWaiting() {
  request?.abort()
  request = undefined
  clearTimeout(timer)
  pending.value = false
}
function closeDraft() {
  stopWaiting()
  open.value = false
}
function clearDraft() {
  stopWaiting()
  tasks.value = []
  submitted.value = {}
  error.value = ''
  keys.clear()
  revision.value++
}
watch(() => [props.core, props.workspace.id, props.workspace.generation, props.workspace.status, props.workspace.desiredNodeId], () => {
  closeDraft()
  clearDraft()
  goal.value = ''
}, { flush: 'sync' })
onBeforeUnmount(stopWaiting)

function friendlyError(e: unknown) {
  if (e instanceof ApiError) {
    const messages: Record<string, string> = {
      planner_unavailable: 'Hermes 不在线、未配置或不支持规划。',
      planner_timeout: 'Hermes 没有在时限内返回草案。',
      planner_busy: 'Hermes 正在处理其他规划请求，请稍后重试。',
      planner_goal_unsafe: '目标包含不适合发送的内容。请去掉密钥、令牌或隐私信息。',
      invalid_plan: 'Hermes 返回了无效草案，未采用其中的任何任务。',
      workspace_changed: '工作区已变化，请刷新后重试。',
      workspace_archived: '工作区已归档，不能生成草案。',
    }
    // Core sends a string detail today; other API versions use { code, message }.
    const code = e.code || e.message
    if (Object.hasOwn(messages, code)) return messages[code]
    if (e.status === 504) return 'Hermes 没有在时限内返回草案。'
    if (e.status === 401 || e.status === 403) return '当前账号无权使用此工作区的规划功能。'
    if (e.status === 404) return '此 Core 未提供规划接口，或所选工作区已不存在。'
    if (e.status === 0 || e.status === 503) return '暂时连不上 Core 或 Hermes。'
  }
  return '未能取得有效草案。'
}
async function generate() {
  const route = props.core
  if (!open.value || !canGenerate.value || !route) return
  const active = request = new AbortController()
  error.value = ''
  pending.value = true
  // Also bound a broken connection that never sends HTTP headers.
  timer = setTimeout(() => {
    if (request !== active) return
    stopWaiting()
    error.value = '等待草案超时。没有创建任务，可以重试或手动填写。'
  }, 65_000)
  try {
    const result = await generateDevPlanDraft(route, props.workspace.id, goal.value, active.signal)
    if (request === active && !active.signal.aborted) tasks.value = result
  } catch (e) {
    if (request === active && !active.signal.aborted) error.value = friendlyError(e) + ' 没有创建任务，可以重试或手动填写。'
  } finally {
    if (request === active) {
      clearTimeout(timer)
      request = undefined
      pending.value = false
    }
  }
}
function reorder(index: number, step: number) {
  const next = index + step
  if (next < 0 || next >= tasks.value.length) return
  const [task] = tasks.value.splice(index, 1)
  tasks.value.splice(next, 0, task)
}
function block(t: DevPlanTask) {
  if (Object.hasOwn(submitted.value, t.id)) return '此项已提交，请查看运行回执。'
  return stageBlock(t, tasks.value, props.workspace.desiredNodeId) || props.manualBlock
}
function stage(t: DevPlanTask) {
  if (!open.value || !props.core || block(t)) return
  closeDraft()
  emit('stage', t, revision.value, keys.forTask(t.id))
}
function persist() {
  if (!props.graphWritable || !tasks.value.length || !open.value) return
  try {
    const valid = checkedPlan({ tasks: tasks.value })
    closeDraft()
    emit('persist', valid.map(task => ({ task, key: keys.forTask(task.id) })))
  } catch (e) { error.value = e instanceof Error ? e.message : '草案格式无效。' }
}
function manual() {
  if (!props.core || props.manualBlock) return
  closeDraft()
  emit('manual')
}
function markSubmitted(version: number, id: string, runId: string) {
  if (version === revision.value) submitted.value = { ...submitted.value, [id]: runId }
}
defineExpose({ markSubmitted })
</script>
<template>
  <button v-if="workspace.status === 'active'" class="btn btn-ghost plan-trigger-btn" type="button" :disabled="!core" @click="open = true">
    <OpusIcon name="hermes" class="plan-trigger-ic" /> 帮我拆任务
  </button>
  <Modal :open="open" wide title="Hermes 拆任务" :description="workspace.name + ' · 第 ' + workspace.generation + ' 代'" @close="closeDraft">
    <div class="plan-draft">
      <form v-if="!tasks.length" @submit.prevent="generate">
        <label class="field"><span>工作目标</span>
          <textarea v-model="goal" class="input" required maxlength="2000" rows="3" data-initial-focus :disabled="pending"
            placeholder="例如：为登录页补上错误提示和回归测试"></textarea>
        </label>
        <p>Hermes 只提供草案，不会运行任务。目标会发给规划节点，请勿粘贴密钥或私人对话。</p>
        <p v-if="error" role="alert" class="dlg-error">{{ error }}</p>
        <p v-if="pending" role="status">正在等 Hermes 返回草案，可随时关闭。</p>
        <div class="plan-actions">
          <button class="btn btn-ghost" type="button" :disabled="!!manualBlock || !core" @click="manual">手动填写任务</button>
          <button class="btn btn-primary" type="submit" :disabled="!canGenerate">生成草案</button>
        </div>
        <p v-if="manualBlock"><small>手动任务暂不可用：{{ manualBlock }}</small></p>
      </form>
      <template v-else>
        <p><strong>目标：</strong>{{ goal }}</p>
        <p role="status">草案共 {{ tasks.length }} 项。可以修改内容和顺序；排序不会改变依赖。当前只能逐条预填没有前置依赖的 OpenCode 任务，不支持按图批量派发。</p>
        <fieldset v-for="(t, index) in tasks" :key="t.id" class="plan-task">
          <legend>{{ index + 1 }}. {{ t.id }}</legend>
          <div class="plan-actions">
            <button class="btn btn-ghost" type="button" :disabled="index === 0" @click="reorder(index, -1)">上移</button>
            <button class="btn btn-ghost" type="button" :disabled="index === tasks.length - 1" @click="reorder(index, 1)">下移</button>
          </div>
          <label class="field"><span>任务标题</span><input v-model="t.title" class="input" maxlength="160"></label>
          <label class="field"><span>任务说明</span><textarea v-model="t.description" class="input" rows="2" maxlength="1200"></textarea></label>
          <label class="field"><span>验收标准（每行一条）</span>
            <textarea class="input" rows="2" :value="t.acceptanceCriteria.join('\n')" @input="t.acceptanceCriteria = ($event.target as HTMLTextAreaElement).value.split('\n')"></textarea>
          </label>
          <div><strong>前置依赖</strong>
            <p v-if="tasks.length === 1">无</p>
            <div v-else class="plan-deps">
              <label v-for="other in tasks.filter(item => item.id !== t.id)" :key="other.id" class="dlg-check">
                <input v-model="t.dependsOn" type="checkbox" :value="other.id"> {{ other.id }} · {{ other.title }}
              </label>
            </div>
          </div>
          <p><strong>Hermes 推荐</strong> · 节点：{{ t.recommendation.nodeId || '未推荐' }} · 提供方：{{ t.recommendation.provider || '未推荐' }} · 模型：{{ t.recommendation.model || '待手选' }}</p>
          <p v-if="submitted[t.id] && Object.hasOwn(submitted, t.id)">任务已登记：<code>{{ submitted[t.id] }}</code></p>
          <p v-if="block(t)">{{ block(t) }}</p>
          <button class="btn btn-ghost plan-stage" type="button" :disabled="!!block(t)" @click="stage(t)">预填这条任务</button>
        </fieldset>
        <p v-if="error" role="alert" class="dlg-error">{{ error }}</p>
        <p>预填不会执行。请在下一步核对节点、目录与模型，再点击「提交任务」。未保存的编辑仅保留在此页面。也可以仅保存整张草案，再逐项审核。</p>
        <div class="plan-actions">
          <button class="btn btn-primary" type="button" :disabled="!graphWritable" @click="persist">保存整张草案到行动图</button>
          <button class="btn btn-ghost" type="button" @click="clearDraft">丢弃草案并重新填写</button>
        </div>
      </template>
      <div class="plan-actions"><button class="btn btn-ghost" type="button" @click="closeDraft">收起草案</button></div>
    </div>
  </Modal>
</template>
<style scoped>
.plan-trigger-btn {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  height: 28px;
  padding: 0 10px;
  border-radius: var(--r-sm);
  font-size: calc(12px * var(--fs));
  font-weight: 560;
  white-space: nowrap;
}
.plan-trigger-ic {
  width: 16px;
  height: 16px;
  border-radius: 50%;
  object-fit: cover;
  flex: none;
}
.plan-draft, .plan-task { display: grid; gap: 10px; min-width: 0; }
.plan-draft p { margin: 0; color: var(--text-2); line-height: 1.55; overflow-wrap: anywhere; }
.plan-actions, .plan-deps { display: flex; flex-wrap: wrap; gap: 6px; }
.plan-actions { justify-content: flex-end; }
.plan-task { padding: 12px; border: 1px solid var(--line); border-radius: var(--r-sm); margin: 0; }
.plan-task legend { font-weight: 600; padding: 0 4px; overflow-wrap: anywhere; }
.plan-task .input { width: 100%; min-width: 0; box-sizing: border-box; }
.plan-deps { margin-top: 6px; }
.plan-stage { justify-self: start; }
</style>
