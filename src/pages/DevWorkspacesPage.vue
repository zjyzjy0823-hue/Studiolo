<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import FleetCoreSignIn from '../components/chat/FleetCoreSignIn.vue'
import DevExecutionHostHint from '../components/dev-workspaces/DevExecutionHostHint.vue'
import DevWorkspaceHall from '../components/dev-workspaces/DevWorkspaceHall.vue'
import DevWorkspaceStage from '../components/dev-workspaces/DevWorkspaceStage.vue'
import Modal from '../components/ui/Modal.vue'
import { ApiError } from '../api/client'
import { createRequestId, useFleetStore } from '../stores/fleet'
import {
  archiveDevWorkspace, createDevProject, createDevWorkspace, devWorkspaceLocation, getDevProject, getDevWorkspace,
  listDevCheckouts, listDevProjects, listDevWorkspaces, renewDevWorkspace, setDevWorkspaceLocation,
  type DevCheckout, type DevProject, type DevWorkspace,
} from '../services/devWorkspaces'
import {
  createWorkspaceDraftKeys, devWorkspaceError, eligibleDevHosts, normalizedCommit, observedFleetRepos,
} from '../services/devWorkspacePresentation'
import { clearStagedInboxTicket, restoreStagedInboxTicket, stagedInboxTicket } from '../services/devHandoff'

defineProps<{ mobile?: boolean }>()
const emit = defineEmits<{ navigate: [page: string]; action: [message: string]; back: [] }>()

const fleet = useFleetStore()
const core = computed(() => fleet.coreWorkspaceRoute)
const repos = computed(() => observedFleetRepos(fleet.allSessions, fleet.nodes))

const projects = ref<DevProject[]>([])
const workspacesByProject = ref<Record<string, DevWorkspace[]>>({})
const workspaceMoreByProject = ref<Record<string, string | null>>({})
const workspaceLoadingByProject = ref<Record<string, boolean>>({})

const activeProjectId = ref('')
const activeWorkspaceId = ref('')
const checkouts = ref<DevCheckout[]>([])
const showArchived = ref(false)

const projectMore = ref<string | null>(null)
const projectLoading = ref(false)
const checkoutLoading = ref(false)
const projectError = ref('')
const checkoutError = ref('')
const linkError = ref('')
const sessionRevision = ref(0)

let handoffRead: AbortController | undefined
let linkRead: AbortController | undefined
let projectRead: AbortController | undefined
const workspaceReads = new Map<string, AbortController>()
let checkoutRead: AbortController | undefined
let mutation: AbortController | undefined

const activeProject = computed(() => projects.value.find(row => row.id === activeProjectId.value))
const activeWorkspace = computed(() =>
  (workspacesByProject.value[activeProjectId.value] ?? []).find(row => row.id === activeWorkspaceId.value),
)
const activeRepo = computed(() => repos.value.find(row => row.key === activeProject.value?.repoKey))

// 弹窗状态
type DialogMode = 'project' | 'new' | 'renew' | 'archive'
const dialog = ref<DialogMode | null>(null)
const dialogProjectId = ref('')
const mutationTarget = ref<DevWorkspace>()
const saving = ref(false)
const formError = ref('')
const draft = ref({ repoKey: '', name: '', node: '', commit: '' })
const keyStore = createWorkspaceDraftKeys(createRequestId)

const dialogProject = computed(() =>
  projects.value.find(row => row.id === (dialogProjectId.value || activeProjectId.value)),
)
const dialogRepo = computed(() => repos.value.find(row => row.key === dialogProject.value?.repoKey))
const draftRepo = computed(() => repos.value.find(row => row.key === draft.value.repoKey))
const allowedNodes = computed(() =>
  dialogProject.value ? eligibleDevHosts(fleet.nodes, dialogProject.value, dialogRepo.value) : [],
)
const chosenHost = computed(() => allowedNodes.value.find(node => node.id === draft.value.node))
const hostRecognized = computed(() => dialogRepo.value?.hosts.some(host => host.nodeId === draft.value.node))

const dialogTitle = computed(() => ({
  project: '登记项目',
  new: '新建工作区',
  renew: '开启新一代',
  archive: '归档工作区',
})[dialog.value ?? 'new'])

function mergeRows<T extends { id: string }>(current: T[], next: T[]) {
  return [...new Map([...current, ...next].map(row => [row.id, row])).values()]
}

async function loadProjects(cursor: string | null = null) {
  const route = core.value
  if (!route) return
  projectRead?.abort()
  const read = projectRead = new AbortController()
  const current = () => core.value === route && projectRead === read && !read.signal.aborted
  projectError.value = ''
  projectLoading.value = true
  try {
    const page = await listDevProjects(route, { cursor, signal: read.signal })
    if (!current()) return
    const keep = activeProject.value ? [activeProject.value] : []
    projects.value = mergeRows(cursor ? projects.value : keep, page.items)
    projectMore.value = page.nextCursor
    for (const item of page.items) {
      void loadWorkspacesForProject(item.id)
    }
  } catch (error) {
    if (current()) projectError.value = devWorkspaceError(error)
  } finally {
    if (current()) projectLoading.value = false
  }
}

async function loadWorkspacesForProject(projId: string, cursor: string | null = null) {
  const route = core.value
  if (!route || !projId) return
  workspaceReads.get(projId)?.abort()
  const read = new AbortController()
  workspaceReads.set(projId, read)
  const includeArchived = showArchived.value
  const current = () => core.value === route && workspaceReads.get(projId) === read && !read.signal.aborted
    && showArchived.value === includeArchived
  workspaceLoadingByProject.value = { ...workspaceLoadingByProject.value, [projId]: true }
  try {
    const page = await listDevWorkspaces(route, projId, includeArchived, { cursor, signal: read.signal })
    if (!current()) return
    const prev = workspacesByProject.value[projId] ?? []
    let nextItems = cursor ? mergeRows(prev, page.items) : page.items
    if (!cursor && activeWorkspace.value && activeWorkspace.value.projectId === projId
      && !nextItems.some(row => row.id === activeWorkspace.value!.id)) {
      try {
        const updated = await getDevWorkspace(route, activeWorkspace.value.id, read.signal)
        if (!current()) return
        if (updated.projectId === projId && (includeArchived || updated.status === 'active')) {
          nextItems = [updated, ...nextItems]
        }
      } catch (error) {
        if (!current()) return
        if (!(error instanceof ApiError) || error.status !== 404) throw error
      }
    }
    workspacesByProject.value = { ...workspacesByProject.value, [projId]: nextItems }
    workspaceMoreByProject.value = { ...workspaceMoreByProject.value, [projId]: page.nextCursor }
  } catch (error) {
    if (current()) projectError.value = devWorkspaceError(error)
  } finally {
    if (current()) workspaceLoadingByProject.value = { ...workspaceLoadingByProject.value, [projId]: false }
  }
}

async function loadCheckouts() {
  const route = core.value
  const id = activeWorkspaceId.value
  if (!route || !id) return
  checkoutRead?.abort()
  const read = checkoutRead = new AbortController()
  const current = () => core.value === route && checkoutRead === read && !read.signal.aborted && activeWorkspaceId.value === id
  checkoutError.value = ''
  checkoutLoading.value = true
  try {
    const page = await listDevCheckouts(route, id, { signal: read.signal })
    if (!current()) return
    checkouts.value = page.items
  } catch (error) {
    if (current()) checkoutError.value = devWorkspaceError(error)
  } finally {
    if (current()) checkoutLoading.value = false
  }
}

function refreshFleet() {
  if (!core.value) return
  void fleet.loadNodes()
  fleet.connectSocket()
}

function refreshAll() {
  sessionRevision.value++
  refreshFleet()
  void loadProjects()
  if (activeWorkspaceId.value) void loadCheckouts()
}

async function restoreWorkspaceLink() {
  const route = core.value
  if (!route) return
  const requested = devWorkspaceLocation()
  if (!requested.workspaceId) {
    refreshAll()
    return
  }
  const read = linkRead = new AbortController()
  const active = () => core.value === route && linkRead === read && !read.signal.aborted
  refreshFleet()
  try {
    const item = await getDevWorkspace(route, requested.workspaceId, read.signal)
    const owner = await getDevProject(route, item.projectId, read.signal)
    if (!active()) return
    projects.value = mergeRows(projects.value, [owner])
    if (item.status === 'archived') showArchived.value = true
    workspacesByProject.value = {
      ...workspacesByProject.value,
      [owner.id]: mergeRows(workspacesByProject.value[owner.id] ?? [], [item]),
    }
    activeProjectId.value = owner.id
    activeWorkspaceId.value = item.id
  } catch (error) {
    if (active()) {
      linkError.value = error instanceof ApiError && error.status === 404
        ? '无法打开此链接的工作区。请确认当前登录的 Core 账号。'
        : devWorkspaceError(error)
    }
  } finally {
    if (active()) void loadProjects()
  }
}

function openWorkspace(projId: string, wsId: string) {
  linkError.value = ''
  activeProjectId.value = projId
  activeWorkspaceId.value = wsId
  setDevWorkspaceLocation(wsId)
}

function backToHall() {
  activeWorkspaceId.value = ''
  setDevWorkspaceLocation('')
}

function refreshRunEvidence() {
  void loadCheckouts()
  sessionRevision.value++
}

function reset() {
  handoffRead?.abort()
  linkRead?.abort()
  projectRead?.abort()
  for (const ctrl of workspaceReads.values()) ctrl.abort()
  workspaceReads.clear()
  checkoutRead?.abort()
  mutation?.abort()
  projects.value = []
  workspacesByProject.value = {}
  workspaceMoreByProject.value = {}
  workspaceLoadingByProject.value = {}
  checkouts.value = []
  activeProjectId.value = ''
  activeWorkspaceId.value = ''
  projectMore.value = null
  projectError.value = checkoutError.value = formError.value = linkError.value = ''
  projectLoading.value = checkoutLoading.value = saving.value = false
  dialog.value = null
  mutationTarget.value = undefined
  draft.value = { repoKey: '', name: '', node: '', commit: '' }
  keyStore.clear()
}

watch(core, async route => {
  reset()
  const read = handoffRead = new AbortController()
  await restoreStagedInboxTicket(route, read.signal)
  if (!read.signal.aborted && core.value === route) void restoreWorkspaceLink()
}, { immediate: true, flush: 'sync' })
watch(showArchived, () => {
  for (const p of projects.value) void loadWorkspacesForProject(p.id)
})
watch([activeWorkspaceId, () => activeWorkspace.value?.generation, () => activeWorkspace.value?.status], () => {
  checkoutRead?.abort()
  checkouts.value = []
  checkoutLoading.value = false
  checkoutError.value = ''
  void loadCheckouts()
})
onBeforeUnmount(reset)

function showDialog(mode: DialogMode, projId?: string, targetWs?: DevWorkspace) {
  formError.value = ''
  dialogProjectId.value = projId ?? activeProjectId.value
  mutationTarget.value = mode === 'renew' || mode === 'archive' ? (targetWs ?? activeWorkspace.value) : undefined
  const hosts = dialogProject.value ? eligibleDevHosts(fleet.nodes, dialogProject.value, dialogRepo.value) : []
  draft.value = {
    repoKey: '',
    name: '',
    node: mutationTarget.value?.desiredNodeId ?? hosts[0]?.id ?? '',
    commit: mutationTarget.value?.desiredBaseSha ?? '',
  }
  if (mode === 'project') {
    const first = repos.value.find(item => !projects.value.some(row => row.repoKey === item.key))
    draft.value.repoKey = first?.key ?? ''
    draft.value.name = first?.name ?? ''
  }
  dialog.value = mode
}

function repoChanged() {
  draft.value.name = draftRepo.value?.name ?? ''
}

function closeDialog() {
  if (saving.value) return
  dialog.value = null
  mutationTarget.value = undefined
  formError.value = ''
}

function putWorkspace(row: DevWorkspace) {
  const prev = workspacesByProject.value[row.projectId] ?? []
  workspacesByProject.value = {
    ...workspacesByProject.value,
    [row.projectId]: mergeRows(prev, [row]),
  }
}

async function saveDialog() {
  const route = core.value
  const mode = dialog.value
  const target = mutationTarget.value
  const selectedProject = dialogProject.value
  if (!route || !mode || saving.value) return
  const pickedRepo = draftRepo.value
  const name = draft.value.name.trim()
  const commit = normalizedCommit(draft.value.commit)
  const node = chosenHost.value

  if (mode === 'project' && (!pickedRepo || !name)) {
    formError.value = '请选择一个 Fleet 已识别的仓库，并填写项目名称。'
    return
  }
  if (mode === 'new' && (!selectedProject || !name)) {
    formError.value = '请填写工作区名称。'
    return
  }
  if ((mode === 'new' || mode === 'renew') && (!node || !commit)) {
    formError.value = '请选择允许的节点，并填写完整的 40 或 64 位 Git 提交 SHA。'
    return
  }
  if ((mode === 'renew' || mode === 'archive') && !target) return

  const request = mutation = new AbortController()
  const current = () => core.value === route && mutation === request && !request.signal.aborted
  saving.value = true
  formError.value = ''
  try {
    if (mode === 'project' && pickedRepo) {
      const result = await createDevProject(route, { repoKey: pickedRepo.key, name }, request.signal)
      if (!current()) return
      projects.value = mergeRows(projects.value, [result])
      void loadWorkspacesForProject(result.id)
      emit('action', '项目已登记。')
    } else if (mode === 'new' && selectedProject && node && commit) {
      const clientKey = keyStore.key([selectedProject.id, node.id, commit, name])
      const result = await createDevWorkspace(route, {
        projectId: selectedProject.id,
        clientKey,
        name,
        desiredNodeId: node.id,
        desiredBaseSha: commit,
      }, request.signal)
      if (!current()) return
      keyStore.clear()
      putWorkspace(result)
      openWorkspace(result.projectId, result.id)
      emit('action', '工作区已登记，尚未创建实体工作树。')
    } else if (mode === 'renew' && target && node && commit) {
      const result = await renewDevWorkspace(route, target.id, target.generation, {
        desiredNodeId: node.id,
        desiredBaseSha: commit,
      }, request.signal)
      if (!current()) return
      putWorkspace(result)
      emit('action', `已开启第 ${result.generation} 代，旧工作树和可查证据仍保留。`)
    } else if (mode === 'archive' && target) {
      const result = await archiveDevWorkspace(route, target.id, target.generation, request.signal)
      if (!current()) return
      showArchived.value = true
      putWorkspace(result)
      emit('action', '工作区已归档。没有删除文件或停止已经运行的进程。')
    }
    dialog.value = null
    mutationTarget.value = undefined
  } catch (error) {
    if (!current()) return
    formError.value = devWorkspaceError(error)
    if (error instanceof ApiError && error.status === 409) {
      void loadProjects()
      if (target && error.message === 'stale_generation') {
        dialog.value = null
        emit('action', formError.value)
      }
    }
  } finally {
    if (current()) saving.value = false
  }
}
</script>

<template>
  <section class="dev-ws-root" aria-label="开发工作区">
    <div v-if="!core" class="dev-ws-gate">
      <FleetCoreSignIn v-if="fleet.coreSignInUrl" feature="开发工作区" />
      <div v-else class="dev-ws-empty mat">
        <h2>尚未连接 Core</h2>
        <p>开发项目、工作区和节点回执保存在 Core，连接后才会显示。</p>
        <button class="btn btn-ghost" type="button" @click="emit('navigate', 'Settings')">打开设置</button>
      </div>
    </div>

    <!-- View 2：工作区多 Agent 行动画布现场 -->
    <DevWorkspaceStage
      v-else-if="activeProject && activeWorkspace"
      :key="activeWorkspace.id"
      :project="activeProject"
      :workspace="activeWorkspace"
      :repo="activeRepo"
      :checkouts="checkouts"
      :checkout-loading="checkoutLoading"
      :checkout-error="checkoutError"
      :receipt-revision="sessionRevision"
      @back="backToHall"
      @action="emit('action', $event)"
      @evidence-changed="refreshRunEvidence"
      @refresh-checkouts="loadCheckouts"
      @renew="showDialog('renew', activeProject.id, activeWorkspace)"
      @archive="showDialog('archive', activeProject.id, activeWorkspace)"
    />

    <!-- View 1：按项目分块的工作区卡片大厅 -->
    <DevWorkspaceHall
      v-else
      :projects="projects"
      :workspaces-by-project="workspacesByProject"
      :workspace-more-by-project="workspaceMoreByProject"
      :workspace-loading-by-project="workspaceLoadingByProject"
      :repos="repos"
      :nodes="fleet.nodes"
      :show-archived="showArchived"
      :project-loading="projectLoading"
      :project-more="projectMore"
      :project-error="projectError"
      :link-error="linkError"
      :staged-ticket="stagedInboxTicket"
      @update:show-archived="showArchived = $event"
      @refresh="refreshAll"
      @create-project="showDialog('project')"
      @create-workspace="showDialog('new', $event)"
      @open-workspace="openWorkspace"
      @renew-workspace="(pid, ws) => showDialog('renew', pid, ws)"
      @archive-workspace="(pid, ws) => showDialog('archive', pid, ws)"
      @load-more-projects="loadProjects(projectMore)"
      @load-more-workspaces="pid => loadWorkspacesForProject(pid, workspaceMoreByProject[pid])"
      @dismiss-staged-ticket="clearStagedInboxTicket()"
    />

    <!-- 登记项目 / 新建工作区 / 开启新一代 / 归档 弹窗 -->
    <Modal :open="dialog !== null" :title="dialogTitle" @close="closeDialog">
      <form v-if="dialog" class="dev-form" @submit.prevent="saveDialog">
        <template v-if="dialog === 'project'">
          <template v-if="repos.length">
            <label>Fleet 已识别的仓库
              <select v-model="draft.repoKey" required data-initial-focus @change="repoChanged">
                <option value="" disabled>选择仓库</option>
                <option
                  v-for="item in repos"
                  :key="item.key"
                  :value="item.key"
                  :disabled="projects.some(known => known.repoKey === item.key)"
                >
                  {{ item.name }} · {{ item.hosts[0]?.directory }}{{ projects.some(known => known.repoKey === item.key) ? '（已登记）' : '' }}
                </option>
              </select>
            </label>
            <label>项目名称<input v-model="draft.name" required maxlength="120" :disabled="saving" /></label>
          </template>
          <div v-else class="dev-empty-note">
            <p>没有找到带有效 Git 身份的 Fleet 仓库。请在已连接节点的仓库目录打开一条对话，然后回来刷新。</p>
            <button type="button" class="btn btn-ghost" @click="closeDialog(); emit('navigate', 'Chat')">前往 Agent 对话</button>
          </div>
        </template>

        <template v-else-if="dialog === 'new' || dialog === 'renew'">
          <p v-if="dialog === 'renew' && mutationTarget" class="dev-empty-note">
            从第 {{ mutationTarget.generation }} 代开启新一代。旧代回执仍保留，不会删除文件或停止运行中的进程。
          </p>
          <label v-if="dialog === 'new'">工作区名称<input v-model="draft.name" required data-initial-focus maxlength="120" :disabled="saving" /></label>
          <label>期望节点
            <select
              v-model="draft.node"
              required
              :disabled="saving || !allowedNodes.length"
              :data-initial-focus="dialog === 'renew' ? '' : undefined"
            >
              <option value="" disabled>选择节点</option>
              <option v-for="n in allowedNodes" :key="n.id" :value="n.id">
                {{ n.name }} · {{ n.status === 'online' ? '在线' : '未在线' }}
              </option>
            </select>
          </label>
          <p v-if="!allowedNodes.length" class="dev-error">
            此项目暂无可登记的控制节点。
            <button class="btn btn-ghost" type="button" @click="closeDialog(); emit('navigate', 'Agents')">管理节点</button>
          </p>
          <p v-else-if="draft.node && !hostRecognized" class="dev-muted">该节点尚未上报此仓库，派工时仍须由节点核验。</p>
          <DevExecutionHostHint v-if="core && dialogProject && chosenHost" :core="core" :project-id="dialogProject.id" :node-id="chosenHost.id" />
          <label>固定基线提交
            <input
              v-model="draft.commit"
              required
              maxlength="64"
              spellcheck="false"
              autocomplete="off"
              autocapitalize="off"
              :disabled="saving"
            />
          </label>
        </template>

        <template v-else-if="mutationTarget">
          <p>归档「{{ mutationTarget.name }}」的第 {{ mutationTarget.generation }} 代，阻止这一代接收新派工。</p>
          <p class="dev-muted">会保留旧回执和未提交的文件，不会结束已经运行的进程。</p>
        </template>

        <p v-if="formError" class="dev-error" role="alert">{{ formError }}</p>
        <div class="dev-form-actions">
          <button type="button" class="btn btn-ghost" :disabled="saving" @click="closeDialog">取消</button>
          <button
            class="btn btn-primary"
            type="submit"
            :disabled="saving || (dialog === 'project' && !draftRepo) || ((dialog === 'new' || dialog === 'renew') && !chosenHost)"
          >
            {{ saving ? '正在保存…' : dialog === 'archive' ? '确认归档' : dialog === 'renew' ? '确认开启' : '创建' }}
          </button>
        </div>
      </form>
    </Modal>
  </section>
</template>

<style scoped>
.dev-ws-root {
  height: 100%;
  min-height: 0;
  width: 100%;
  color: var(--text);
}
.dev-ws-gate {
  height: 100%;
  display: grid;
  place-items: center;
  padding: 24px;
}
.dev-ws-empty {
  max-width: 420px;
  padding: 24px;
  border-radius: var(--r-lg);
  display: grid;
  gap: 10px;
  justify-items: start;
}
.dev-ws-empty h2, .dev-ws-empty p { margin: 0; }
.dev-ws-empty p { color: var(--text-2); font-size: calc(13px * var(--fs)); line-height: 1.6; }

.dev-form { display: grid; gap: 12px; min-width: 0; }
.dev-form p { margin: 0; line-height: 1.55; }
.dev-form label { display: grid; gap: 5px; font-weight: 600; font-size: calc(12.5px * var(--fs)); color: var(--text-2); }
.dev-form input, .dev-form select {
  width: 100%;
  min-width: 0;
  box-sizing: border-box;
  background: var(--surface-2);
  color: var(--text);
  border: 1px solid var(--line-strong);
  border-radius: var(--r-sm);
  font: inherit;
  padding: 8px 10px;
}
.dev-form option { color: var(--text); background: var(--solid); }
.dev-muted { color: var(--text-3); font-size: calc(12px * var(--fs)); }
.dev-empty-note { padding: 10px 12px; border-radius: var(--r-sm); background: var(--surface-2); border: 1px solid var(--line); display: grid; gap: 8px; justify-items: start; font-size: calc(12.5px * var(--fs)); color: var(--text-2); }
.dev-error { color: var(--danger); font-size: calc(12.5px * var(--fs)); }
.dev-form-actions { display: flex; justify-content: flex-end; gap: 8px; margin-top: 4px; }
</style>
