<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import FleetCoreSignIn from '../components/chat/FleetCoreSignIn.vue'
import DevExecutionHostHint from '../components/dev-workspaces/DevExecutionHostHint.vue'
import DevWorkspaceRunPanel from '../components/dev-workspaces/DevWorkspaceRunPanel.vue'
import DevWorkspaceSessions from '../components/dev-workspaces/DevWorkspaceSessions.vue'
import DevWorkspaceEvidenceLayout from '../components/dev-workspaces/DevWorkspaceEvidenceLayout.vue'
import Modal from '../components/ui/Modal.vue'
import OpusIcon from '../components/ui/OpusIcon.vue'
import { ApiError } from '../api/client'
import { createRequestId, useFleetStore } from '../stores/fleet'
import {
  archiveDevWorkspace, createDevProject, createDevWorkspace, devWorkspaceLocation, getDevProject, getDevWorkspace,
  listDevCheckouts, listDevProjects, listDevWorkspaces, renewDevWorkspace, setDevWorkspaceLocation,
  type DevCheckout, type DevProject, type DevWorkspace,
} from '../services/devWorkspaces'
import {
  checkoutEvidence, createWorkspaceDraftKeys, devWorkspaceError, eligibleDevHosts,
  normalizedCommit, observedFleetRepos,
} from '../services/devWorkspacePresentation'

const props = defineProps<{ mobile?: boolean }>()
const emit = defineEmits<{ navigate: [page: string]; action: [message: string]; back: [] }>()
const fleet = useFleetStore()
const core = computed(() => fleet.coreWorkspaceRoute)
const repos = computed(() => observedFleetRepos(fleet.allSessions, fleet.nodes))
const projects = ref<DevProject[]>([])
const workspaces = ref<DevWorkspace[]>([])
const checkouts = ref<DevCheckout[]>([])
const projectId = ref('')
const workspaceId = ref('')
const project = computed(() => projects.value.find(row => row.id === projectId.value))
const workspace = computed(() => workspaces.value.find(row => row.id === workspaceId.value))
const showArchived = ref(false)
const projectMore = ref<string | null>(null)
const workspaceMore = ref<string | null>(null)
const checkoutMore = ref<string | null>(null)
const projectLoading = ref(false)
const workspaceLoading = ref(false)
const checkoutLoading = ref(false)
const projectError = ref('')
const workspaceError = ref('')
const checkoutError = ref('')
const linkError = ref('')
const sessionRevision = ref(0)
let linkRead: AbortController | undefined
let projectRead: AbortController | undefined
let workspaceRead: AbortController | undefined
let checkoutRead: AbortController | undefined
let mutation: AbortController | undefined

type Dialog = 'project' | 'new' | 'renew' | 'archive'
const dialog = ref<Dialog | null>(null)
const mutationTarget = ref<DevWorkspace>()
const saving = ref(false)
const formError = ref('')
const draft = ref({ repoKey: '', name: '', node: '', commit: '' })
const keyStore = createWorkspaceDraftKeys(createRequestId)
const repo = computed(() => repos.value.find(row => row.key === project.value?.repoKey))
const draftRepo = computed(() => repos.value.find(row => row.key === draft.value.repoKey))
const allowedNodes = computed(() => project.value ? eligibleDevHosts(fleet.nodes, project.value, repo.value) : [])
const chosenHost = computed(() => allowedNodes.value.find(node => node.id === draft.value.node))
const hostRecognized = computed(() => repo.value?.hosts.some(host => host.nodeId === draft.value.node))
const selectedNode = computed(() => fleet.nodes.find(node => node.id === workspace.value?.desiredNodeId))
const dialogTitle = computed(() => ({
  project: '从 Fleet 仓库新建项目',
  new: '新建开发工作区',
  renew: '开启工作区的新一代',
  archive: '归档开发工作区',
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
    // Keep the selected project if it is older than this first page or was just created.
    const selected = project.value
    projects.value = mergeRows(cursor ? projects.value : (selected ? [selected] : []), page.items)
    projectMore.value = page.nextCursor
    if (!project.value && projects.value.length) projectId.value = projects.value[0].id
  } catch (error) {
    if (current()) projectError.value = devWorkspaceError(error)
  } finally {
    if (current()) projectLoading.value = false
  }
}

async function loadWorkspaces(cursor: string | null = null) {
  const route = core.value
  const id = projectId.value
  if (!route || !id) return
  workspaceRead?.abort()
  const read = workspaceRead = new AbortController()
  const includeArchived = showArchived.value
  const current = () => core.value === route && workspaceRead === read && !read.signal.aborted
    && projectId.value === id && showArchived.value === includeArchived
  workspaceError.value = ''
  workspaceLoading.value = true
  try {
    const page = await listDevWorkspaces(route, id, includeArchived, { cursor, signal: read.signal })
    if (!current()) return
    if (cursor) {
      workspaces.value = mergeRows(workspaces.value, page.items)
    } else {
      const selected = workspace.value
      // The selected record may be on a later page. Refresh it rather than claiming stale state.
      if (selected && selected.projectId === id && !page.items.some(row => row.id === selected.id)) {
        try {
          const updated = await getDevWorkspace(route, selected.id, read.signal)
          if (!current()) return
          if (updated.projectId === id && (includeArchived || updated.status === 'active')) page.items.unshift(updated)
        } catch (error) {
          if (!current()) return
          if (!(error instanceof ApiError) || error.status !== 404) throw error
        }
      }
      workspaces.value = page.items
      if (!workspace.value) workspaceId.value = page.items[0]?.id ?? ''
    }
    workspaceMore.value = page.nextCursor
  } catch (error) {
    if (current()) workspaceError.value = devWorkspaceError(error)
  } finally {
    if (current()) workspaceLoading.value = false
  }
}

async function loadCheckouts(cursor: string | null = null) {
  const route = core.value
  const id = workspaceId.value
  if (!route || !id) return
  checkoutRead?.abort()
  const read = checkoutRead = new AbortController()
  const current = () => core.value === route && checkoutRead === read && !read.signal.aborted && workspaceId.value === id
  checkoutError.value = ''
  checkoutLoading.value = true
  try {
    const page = await listDevCheckouts(route, id, { cursor, signal: read.signal })
    if (!current()) return
    checkouts.value = cursor ? mergeRows(checkouts.value, page.items) : page.items
    checkoutMore.value = page.nextCursor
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

function refresh() {
  sessionRevision.value++
  refreshFleet()
  void loadProjects()
  void loadWorkspaces()
  void loadCheckouts()
}

async function restoreWorkspaceLink() {
  const route = core.value
  if (!route) return
  const requested = devWorkspaceLocation()
  if (!requested.workspaceId) { refresh(); return }
  const read = linkRead = new AbortController()
  const active = () => core.value === route && linkRead === read && !read.signal.aborted
  refreshFleet()
  try {
    const item = await getDevWorkspace(route, requested.workspaceId, read.signal)
    const owner = await getDevProject(route, item.projectId, read.signal)
    if (!active()) return
    projects.value = mergeRows(projects.value, [owner])
    projectId.value = owner.id
    if (item.status === 'archived') showArchived.value = true
    workspaces.value = [item]
    workspaceId.value = item.id
  } catch (error) {
    if (active()) linkError.value = error instanceof ApiError && error.status === 404
      ? '无法打开此链接的工作区。请确认当前登录的 Core 账号。' : devWorkspaceError(error)
  } finally {
    if (active()) void loadProjects()
  }
}

function selectProject(id: string) {
  if (id === projectId.value) return
  setDevWorkspaceLocation('')
  linkError.value = ''
  projectId.value = id
}

function selectWorkspace(id: string) {
  if (id !== workspaceId.value) setDevWorkspaceLocation(id)
  linkError.value = ''
  workspaceId.value = id
}

function refreshRunEvidence() {
  void loadCheckouts()
  sessionRevision.value++
}

function reset() {
  linkRead?.abort()
  linkError.value = ''
  projectRead?.abort()
  workspaceRead?.abort()
  checkoutRead?.abort()
  mutation?.abort()
  projects.value = []
  workspaces.value = []
  checkouts.value = []
  projectId.value = workspaceId.value = ''
  projectMore.value = workspaceMore.value = checkoutMore.value = null
  projectError.value = workspaceError.value = checkoutError.value = formError.value = ''
  projectLoading.value = workspaceLoading.value = checkoutLoading.value = saving.value = false
  dialog.value = null
  mutationTarget.value = undefined
  draft.value = { repoKey: '', name: '', node: '', commit: '' }
  keyStore.clear()
}

watch(core, () => { reset(); void restoreWorkspaceLink() }, { immediate: true, flush: 'sync' })
watch(projectId, id => {
  workspaceRead?.abort()
  // A restored link can set a project and exact workspace in the same tick.
  if (!workspace.value || workspace.value.projectId !== id) {
    workspaces.value = []
    workspaceId.value = ''
  }
  workspaceMore.value = null
  workspaceLoading.value = false
  workspaceError.value = ''
  void loadWorkspaces()
})
watch(showArchived, () => { void loadWorkspaces() })
watch([workspaceId, () => workspace.value?.generation, () => workspace.value?.status], () => {
  checkoutRead?.abort()
  checkouts.value = []
  checkoutMore.value = null
  checkoutLoading.value = false
  checkoutError.value = ''
  void loadCheckouts()
})
onBeforeUnmount(reset)

function showDialog(mode: Dialog) {
  formError.value = ''
  mutationTarget.value = mode === 'renew' || mode === 'archive' ? workspace.value : undefined
  draft.value = {
    repoKey: '', name: '',
    node: mutationTarget.value?.desiredNodeId ?? allowedNodes.value[0]?.id ?? '',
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
  if (row.projectId === projectId.value) {
    workspaces.value = mergeRows(workspaces.value, [row])
    workspaceId.value = row.id
  }
}

async function save() {
  const route = core.value
  const mode = dialog.value
  const target = mutationTarget.value
  if (!route || !mode || saving.value) return
  const selectedProject = project.value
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
      projectId.value = result.id
      emit('action', '项目已登记。')
    } else if (mode === 'new' && selectedProject && node && commit) {
      const clientKey = keyStore.key([selectedProject.id, node.id, commit, name])
      const result = await createDevWorkspace(route, {
        projectId: selectedProject.id, clientKey, name, desiredNodeId: node.id, desiredBaseSha: commit,
      }, request.signal)
      if (!current()) return
      keyStore.clear()
      putWorkspace(result)
      emit('action', '工作区已登记，尚未创建实体工作树。')
    } else if (mode === 'renew' && target && node && commit) {
      const result = await renewDevWorkspace(route, target.id, target.generation, {
        desiredNodeId: node.id, desiredBaseSha: commit,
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
      void loadWorkspaces()
      if (target && error.message === 'stale_generation') {
        dialog.value = null
        workspaceError.value = formError.value
        emit('action', formError.value)
      }
    }
  } finally {
    if (current()) saving.value = false
  }
}

function checkoutHistoryRow(item: DevCheckout) {
  return workspace.value ? checkoutEvidence(item, workspace.value) : null
}
function nodeLabel(nodeId: string) {
  const node = fleet.nodes.find(item => item.id === nodeId)
  return node ? node.name : '节点已移除或不可见'
}
function displayTime(value: string) {
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? '未知时间' : date.toLocaleString('zh-CN', { hour12: false })
}
</script>

<template>
  <section class="dev-page" aria-labelledby="dev-workspaces-title">
    <header class="dev-header">
      <div>
        <button v-if="props.mobile" type="button" class="btn btn-ghost dev-back" @click="emit('back')">
          返回
        </button>
        <div class="dev-eyebrow"><OpusIcon name="layers" /> 开发控制面</div>
        <h1 id="dev-workspaces-title">开发工作区</h1>
        <p>按仓库管理开发现场。期望设置和节点实际回执分开显示。</p>
      </div>
      <div v-if="core" class="dev-actions">
        <button class="btn btn-ghost" type="button" :disabled="projectLoading || workspaceLoading" @click="refresh">
          <OpusIcon name="sync" /> 刷新
        </button>
        <button class="btn btn-primary" type="button" :disabled="!!projectError && !projects.length" @click="showDialog('project')">
          <OpusIcon name="plus" /> 新建项目
        </button>
      </div>
    </header>

    <FleetCoreSignIn v-if="!core && fleet.coreSignInUrl" />
    <section v-else-if="!core" class="mat dev-panel dev-empty">
      <h2>尚未连接 Core</h2>
      <p>开发项目、工作区和节点回执保存在 Core，连接后才会显示。</p>
      <button class="btn btn-ghost" type="button" @click="emit('navigate', 'Settings')">打开设置</button>
    </section>
    <div v-else class="dev-grid">
      <section class="mat dev-panel" aria-labelledby="dev-projects-title">
        <div class="dev-section-head"><h2 id="dev-projects-title">项目</h2><span>{{ projects.length }}</span></div>
        <p v-if="projectError" class="dev-error" role="alert">{{ projectError }}</p>
        <p v-else-if="projectLoading && !projects.length" role="status">正在加载项目…</p>
        <p v-else-if="!projects.length" class="dev-muted">没有项目。添加 Fleet 已识别的 Git 仓库开始。</p>
        <ul v-if="projects.length" class="dev-list">
          <li v-for="item in projects" :key="item.id">
            <button class="dev-row" type="button" :aria-pressed="item.id === projectId" @click="selectProject(item.id)">
              <strong>{{ item.name }}</strong>
              <span>{{ repos.some(known => known.key === item.repoKey) ? 'Fleet 已识别' : '未见近期仓库回报' }}</span>
            </button>
          </li>
        </ul>
        <button v-if="projectMore" class="btn btn-ghost dev-more" type="button" :disabled="projectLoading" @click="loadProjects(projectMore)">加载更多项目</button>
      </section>

      <div class="dev-body">
        <section class="mat dev-panel" aria-labelledby="dev-project-workspaces-title">
          <div class="dev-section-head">
            <h2 id="dev-project-workspaces-title">{{ project?.name || '工作区' }}</h2>
            <button v-if="project" class="btn btn-ghost" type="button" @click="showDialog('new')"><OpusIcon name="plus" /> 新建工作区</button>
          </div>
          <div v-if="project" class="dev-toolbar">
            <span>项目下的工作区</span>
            <label><input v-model="showArchived" type="checkbox"> 显示已归档</label>
          </div>
          <p v-if="linkError" class="dev-error" role="alert">{{ linkError }}</p>
          <p v-if="workspaceError" class="dev-error" role="alert">{{ workspaceError }}</p>
          <p v-else-if="workspaceLoading && !workspaces.length" role="status">正在加载工作区…</p>
          <p v-else-if="!workspaces.length" class="dev-muted">{{ project ? '没有符合条件的工作区。' : '先选择或创建一个项目。' }}</p>
          <ul v-if="workspaces.length" class="dev-list dev-workspace-list">
            <li v-for="item in workspaces" :key="item.id">
              <button class="dev-row" type="button" :aria-pressed="item.id === workspaceId" @click="selectWorkspace(item.id)">
                <strong>{{ item.name }}</strong>
                <span>第 {{ item.generation }} 代 · {{ item.status === 'archived' ? '已归档' : '已登记' }}</span>
              </button>
            </li>
          </ul>
          <button v-if="workspaceMore" class="btn btn-ghost dev-more" type="button" :disabled="workspaceLoading" @click="loadWorkspaces(workspaceMore)">加载更多工作区</button>
        </section>

        <section v-if="workspace" class="mat dev-panel" aria-labelledby="dev-workspace-detail-title">
          <div class="dev-section-head">
            <div class="dev-detail-title">
              <div class="dev-eyebrow">期望设置 · 第 {{ workspace.generation }} 代</div>
              <h2 id="dev-workspace-detail-title">{{ workspace.name }}</h2>
            </div>
            <div class="dev-actions">
              <button class="btn btn-ghost" type="button" @click="showDialog('renew')">{{ workspace.status === 'archived' ? '重新启用' : '开启新一代' }}</button>
              <button v-if="workspace.status === 'active'" class="btn btn-ghost" type="button" @click="showDialog('archive')">归档</button>
            </div>
          </div>
          <dl class="dev-evidence">
            <div><dt>期望节点</dt><dd>{{ selectedNode?.name ?? '节点已移除或不可见' }}</dd></div>
            <div><dt>固定基线</dt><dd><code v-if="workspace.desiredBaseSha">{{ workspace.desiredBaseSha }}</code><span v-else>未固定提交</span></dd></div>
            <div v-if="workspace.desiredBaseRef"><dt>分支或引用</dt><dd><code>{{ workspace.desiredBaseRef }}</code></dd></div>
            <div v-if="workspace.archivedAt"><dt>归档时间</dt><dd>{{ displayTime(workspace.archivedAt) }}</dd></div>
          </dl>

          <DevWorkspaceRunPanel v-if="project" :key="workspace.id" :workspace="workspace" :project="project" :repo="repo"
            @action="emit('action', $event)" @evidence-changed="refreshRunEvidence" />
          <DevWorkspaceEvidenceLayout :core-origin="core.origin" :tenant-id="workspace.workspaceId" :workspace-id="workspace.id">
            <template #sessions>
              <DevWorkspaceSessions :key="workspace.id" :workspace="workspace" :receipt-revision="sessionRevision" />
            </template>
            <template #receipts>
              <div class="dev-section-head dev-checkout-head">
                <h3>实际工作树回执</h3>
                <button type="button" class="btn btn-ghost" :disabled="checkoutLoading" @click="loadCheckouts()">刷新回执</button>
              </div>
              <p class="dev-muted">收到工作树回执不代表 Agent 已开始。旧代记录只供查阅。</p>
              <p v-if="checkoutError" class="dev-error" role="alert">{{ checkoutError }}</p>
              <p v-else-if="checkoutLoading && !checkouts.length" role="status">正在加载实际回执…</p>
              <p v-else-if="!checkouts.length" class="dev-empty-note">未有工作树回执。登记工作区本身不会创建工作树或启动任务。</p>
              <ol v-else class="dev-list">
                <li v-for="item in checkouts" :key="item.id" class="dev-checkout">
                  <div class="dev-checkout-title">
                    <strong>{{ checkoutHistoryRow(item)?.label }}</strong>
                    <span class="dev-chip" :class="{ 'is-current': checkoutHistoryRow(item)?.current }">
                      第 {{ item.workspaceGeneration }} 代 · {{ checkoutHistoryRow(item)?.current ? '当前代' : '历史' }}
                    </span>
                  </div>
                  <dl class="dev-evidence">
                    <div><dt>实际节点</dt><dd>{{ nodeLabel(item.nodeId) }}</dd></div>
                    <div><dt>实际基线</dt><dd><code v-if="item.baseSha">{{ item.baseSha }}</code><span v-else>未回报</span></dd></div>
                    <div v-if="item.headSha"><dt>观测提交</dt><dd><code>{{ item.headSha }}</code></dd></div>
                    <div v-if="item.worktreePath"><dt>目录回执</dt><dd><code>{{ item.worktreePath }}</code></dd></div>
                    <div v-if="item.cwd && item.cwd !== item.worktreePath"><dt>启动目录</dt><dd><code>{{ item.cwd }}</code></dd></div>
                    <div><dt>工作树改动</dt><dd>{{ checkoutHistoryRow(item)?.dirty }}</dd></div>
                    <div v-if="item.observedAt"><dt>观测时间</dt><dd>{{ displayTime(item.observedAt) }}</dd></div>
                  </dl>
                </li>
              </ol>
              <button v-if="checkoutMore" class="btn btn-ghost dev-more" type="button" :disabled="checkoutLoading" @click="loadCheckouts(checkoutMore)">加载更多回执</button>
            </template>
          </DevWorkspaceEvidenceLayout>
        </section>
      </div>
    </div>

    <Modal :open="dialog !== null" :title="dialogTitle" @close="closeDialog">
      <form v-if="dialog" class="dev-form" @submit.prevent="save">
        <template v-if="dialog === 'project'">
          <template v-if="repos.length">
            <label>Fleet 已识别的仓库
              <select v-model="draft.repoKey" required data-initial-focus @change="repoChanged">
                <option value="" disabled>请选择仓库</option>
                <option v-for="item in repos" :key="item.key" :value="item.key"
                  :disabled="projects.some(known => known.repoKey === item.key)">
                  {{ item.name }} · {{ item.hosts[0]?.directory }}{{ projects.some(known => known.repoKey === item.key) ? '（已登记）' : '' }}
                </option>
              </select>
            </label>
            <label>项目名称<input v-model="draft.name" required maxlength="120" :disabled="saving"></label>
            <p class="dev-muted">使用节点上报的 Git 仓库身份，不需要输入仓库哈希。</p>
          </template>
          <div v-else class="dev-empty-note">
            <p>没有找到带有效 Git 身份的 Fleet 仓库。请在已连接节点的仓库目录打开一条对话，然后回来刷新。</p>
            <button type="button" class="btn btn-ghost" @click="closeDialog(); emit('navigate', 'Chat')">前往 Agent 对话</button>
          </div>
        </template>
        <template v-else-if="dialog === 'new' || dialog === 'renew'">
          <p v-if="dialog === 'renew' && mutationTarget" class="dev-empty-note">
            这里会从第 {{ mutationTarget.generation }} 代开启新一代。旧代回执仍可查，但不能为新任务授予运行权限。
            不会迁移或删除文件，也不会停止已运行的进程。
          </p>
          <label v-if="dialog === 'new'">工作区名称<input v-model="draft.name" required data-initial-focus maxlength="120" :disabled="saving"></label>
          <label>期望节点
            <select v-model="draft.node" required :disabled="saving || !allowedNodes.length"
              :data-initial-focus="dialog === 'renew' ? '' : undefined">
              <option value="" disabled>请选择节点</option>
              <option v-for="node in allowedNodes" :key="node.id" :value="node.id">{{ node.name }} · {{ node.status === 'online' ? '在线' : '未在线' }}</option>
            </select>
          </label>
          <p v-if="!allowedNodes.length" class="dev-error">此项目暂无可登记的控制节点。请先 <button class="btn btn-ghost" type="button" @click="closeDialog(); emit('navigate', 'Agents')">管理节点</button>。</p>
          <p v-else-if="draft.node && !hostRecognized" class="dev-muted">该节点尚未上报此仓库。可以登记，派工时仍须由节点核验。</p>
          <DevExecutionHostHint v-if="core && project && chosenHost" :core="core" :project-id="project.id" :node-id="chosenHost.id" />
          <label>固定基线提交
            <input v-model="draft.commit" required maxlength="64" spellcheck="false" autocomplete="off" autocapitalize="off"
              placeholder="完整 Git SHA，不是分支名" :disabled="saving">
          </label>
          <p class="dev-muted">从源仓库复制完整提交 SHA。打开新工作区不会立刻运行 Agent。</p>
        </template>
        <template v-else-if="mutationTarget">
          <p>归档「{{ mutationTarget.name }}」的第 {{ mutationTarget.generation }} 代，阻止这一代接收新派工。</p>
          <p class="dev-muted">会保留旧回执和未提交的文件，不会结束已经运行的进程。需要继续时，可以显式开启新一代。</p>
        </template>
        <p v-if="formError" class="dev-error" role="alert">{{ formError }}</p>
        <div class="dev-actions dev-form-actions">
          <button type="button" class="btn btn-ghost" :disabled="saving" @click="closeDialog">取消</button>
          <button class="btn btn-primary" type="submit" :disabled="saving || (dialog === 'project' && !draftRepo)
            || ((dialog === 'new' || dialog === 'renew') && !chosenHost)">
            {{ saving ? '正在保存…' : dialog === 'archive' ? '确认归档' : dialog === 'renew' ? '确认开启' : '创建' }}
          </button>
        </div>
      </form>
    </Modal>
  </section>
</template>

<style scoped>
.dev-page { width: min(100%, 1180px); margin-inline: auto; padding: 28px max(12px, 1.6vw) 40px; display: grid; gap: 18px; }
.dev-header, .dev-section-head, .dev-toolbar, .dev-actions, .dev-checkout-title { display: flex; justify-content: space-between; align-items: center; gap: 10px; flex-wrap: wrap; }
.dev-header { align-items: end; }
.dev-header h1 { margin: 6px 0 8px; font-size: calc(30px * var(--fs)); }
.dev-header p, .dev-panel p, .dev-form p { margin: 0; line-height: 1.6; }
.dev-header p, .dev-muted, .dev-toolbar, .dev-eyebrow, dt, .dev-row span, .dev-section-head > span { color: var(--muted, var(--text-2)); }
.dev-eyebrow { display: flex; align-items: center; gap: 5px; font-size: calc(12px * var(--fs)); font-weight: 650; letter-spacing: .035em; }
.dev-eyebrow .i { width: 15px; height: 15px; }
.dev-back { margin-bottom: 8px; }
.dev-actions { justify-content: flex-end; gap: 7px; }
.dev-grid { display: grid; grid-template-columns: minmax(174px, 235px) minmax(0, 1fr); align-items: start; gap: 14px; }
.dev-body { display: grid; gap: 14px; min-width: 0; }
.dev-panel { padding: 16px; border-radius: var(--r-lg); min-width: 0; }
.dev-panel h2, .dev-panel h3 { margin: 0; line-height: 1.35; word-break: break-word; }
.dev-panel h2 { font-size: calc(17px * var(--fs)); }
.dev-panel h3 { font-size: calc(15px * var(--fs)); }
.dev-section-head { margin-bottom: 12px; }
.dev-checkout-head { margin: 15px 0 4px; padding-top: 12px; border-top: 1px solid var(--line); }
.dev-detail-title { flex: 1; min-width: 120px; }
.dev-toolbar { margin-bottom: 10px; font-size: calc(13px * var(--fs)); }
.dev-toolbar input { accent-color: var(--accent, currentColor); vertical-align: middle; }
.dev-list { display: grid; gap: 7px; list-style: none; padding: 0; margin: 0; }
.dev-workspace-list { grid-template-columns: repeat(auto-fit, minmax(min(100%, 190px), 1fr)); }
.dev-row { display: grid; gap: 3px; text-align: start; width: 100%; min-width: 0; padding: 8px 10px; color: var(--text); background: var(--surface-2); border: 1px solid var(--line); border-radius: var(--r-sm); cursor: pointer; overflow-wrap: anywhere; }
.dev-row[aria-pressed="true"] { outline: 1px solid var(--accent, currentColor); background: var(--surface-3); }
.dev-row span, .dev-muted { font-size: calc(12.5px * var(--fs)); }
.dev-chip, .dev-empty-note, .dev-checkout { padding: 7px 9px; background: var(--surface-2); border: 1px solid var(--line); border-radius: var(--r-sm); }
.dev-chip { display: inline-block; padding: 2px 7px; font-size: calc(11.5px * var(--fs)); }
.dev-chip.is-current { border-color: var(--accent, currentColor); }
.dev-panel .dev-empty-note, .dev-checkout, .dev-more { margin-top: 8px; }
.dev-checkout-title { margin-bottom: 7px; }
.dev-evidence { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 120px), 1fr)); gap: 8px 13px; margin: 0; }
.dev-evidence div:has(code) { grid-column: 1 / -1; }
.dev-evidence dt { font-size: calc(12px * var(--fs)); }
.dev-evidence dd { margin: 2px 0 0; font-size: calc(13px * var(--fs)); overflow-wrap: anywhere; }
.dev-evidence code { font-size: inherit; }
.dev-empty { display: grid; justify-items: start; gap: 8px; }
.dev-error { color: var(--danger, #c75257); }
.dev-form { display: grid; gap: 12px; min-width: 0; }
.dev-form label { display: grid; gap: 5px; font-weight: 600; }
.dev-form input, .dev-form select { width: 100%; min-width: 0; box-sizing: border-box; background: var(--surface-2); color: var(--text); border: 1px solid var(--line); border-radius: var(--r-sm); font: inherit; padding: 8px; }
.dev-form option { color: var(--text); background: var(--solid); }
.dev-form-actions { margin-top: 4px; }
@media (max-width: 700px) {
  .dev-page { padding: 15px 12px 24px; }
  .dev-grid { grid-template-columns: minmax(0, 1fr); }
  .dev-panel { padding: 12px; }
}
</style>
