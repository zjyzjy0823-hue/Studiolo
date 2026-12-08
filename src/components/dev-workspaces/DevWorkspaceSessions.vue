<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { desktopPlatform } from '../../desktop/platform'
import { useFleetStore } from '../../stores/fleet'
import DevWorkspaceTerminal from './DevWorkspaceTerminal.vue'
import {
  devWorkspaceLocation, getWorkspaceSession, listWorkspaceSessions, readWorkspaceSession, setDevWorkspaceLocation,
  type DevWorkspace, type WorkspaceSession, type WorkspaceSessionRead,
} from '../../services/devWorkspaces'
import { devWorkspaceError } from '../../services/devWorkspacePresentation'

const props = defineProps<{ workspace: DevWorkspace; receiptRevision: number }>()
const fleet = useFleetStore()
const showWebTerminal = desktopPlatform() === 'web'
const core = computed(() => fleet.coreWorkspaceRoute)
const items = ref<WorkspaceSession[]>([])
const selectedId = ref('')
const selected = ref<WorkspaceSession>()
const terminalSession = computed(() => selected.value ?? items.value.find(item => item.dispatchId === selectedId.value))
const result = ref<WorkspaceSessionRead>()
const cursor = ref<string | null>(null)
const listError = ref('')
const readError = ref('')
const listLoading = ref(false)
const readLoading = ref(false)
const readFrom = ref<'node' | 'archive'>('node')
const linked = devWorkspaceLocation()
let listing: AbortController | undefined
let opening: AbortController | undefined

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

function merge(a: WorkspaceSession[], b: WorkspaceSession[]) {
  return [...new Map([...a, ...b].map(item => [item.dispatchId, item])).values()]
}

async function load(next: string | null = null) {
  const route = core.value
  if (!route) return
  listing?.abort()
  const request = listing = new AbortController()
  const workspaceId = props.workspace.id
  const active = () => listing === request && !request.signal.aborted && core.value === route && props.workspace.id === workspaceId
  listLoading.value = true
  listError.value = ''
  try {
    const page = await listWorkspaceSessions(route, workspaceId, { cursor: next, signal: request.signal })
    if (!active()) return
    const pinned = selected.value
    items.value = next ? merge(items.value, page.items)
      : pinned && !page.items.some(item => item.dispatchId === pinned.dispatchId)
        ? [...page.items, pinned] : page.items
    cursor.value = page.nextCursor
  } catch (error) {
    if (active()) listError.value = devWorkspaceError(error)
  } finally {
    if (active()) listLoading.value = false
  }
}

function select(id: string) {
  setDevWorkspaceLocation(props.workspace.id, id)
  if (selectedId.value === id) refreshExcerpt('node')
  else {
    readFrom.value = 'node'
    selectedId.value = id
  }
}

function refreshExcerpt(source: 'node' | 'archive') {
  readFrom.value = source
  void recover()
}

async function recover() {
  opening?.abort()
  const route = core.value
  const source = readFrom.value
  const id = selectedId.value
  const workspaceId = props.workspace.id
  const fence = [props.workspace.generation, props.workspace.status]
  selected.value = undefined
  result.value = undefined
  readError.value = ''
  readLoading.value = false
  if (!route || !id) return
  const request = opening = new AbortController()
  const active = () => opening === request && !request.signal.aborted && core.value === route && selectedId.value === id
    && props.workspace.id === workspaceId && props.workspace.generation === fence[0] && props.workspace.status === fence[1]
  readLoading.value = true
  try {
    const ref = await getWorkspaceSession(route, workspaceId, id, request.signal)
    if (!active()) return
    selected.value = ref
    const read = await readWorkspaceSession(route, workspaceId, ref, source, request.signal)
    if (!active()) return
    selected.value = read.session
    result.value = read
    items.value = merge(items.value, [read.session])
  } catch (error) {
    if (active()) readError.value = devWorkspaceError(error)
  } finally {
    if (active()) readLoading.value = false
  }
}

watch(core, route => {
  listing?.abort()
  opening?.abort()
  items.value = []
  cursor.value = null
  selected.value = undefined
  result.value = undefined
  readFrom.value = 'node'
  selectedId.value = route && linked.workspaceId === props.workspace.id ? linked.dispatchId : ''
  void load()
}, { immediate: true })

watch([core, selectedId, () => props.workspace.generation, () => props.workspace.status], () => {
  void recover()
}, { immediate: true })
watch(() => props.receiptRevision, () => { void load() })

// Same ID can re-authenticate with a new socket without a visible offline frame.
watch([
  () => fleet.wsState,
  () => fleet.nodePresenceRevision[props.workspace.desiredNodeId] ?? 0,
], () => {
  if (readFrom.value === 'node' && selectedId.value && !selected.value?.archiveOnlyReason) void recover()
})

onBeforeUnmount(() => { listing?.abort(); opening?.abort() })
</script>

<template>
  <section class="ws-session" aria-label="已登记会话">
    <div class="ws-head">
      <h3>已登记会话</h3>
      <button type="button" class="btn btn-ghost" :disabled="listLoading" @click="load()">刷新会话</button>
    </div>
    <p class="ws-muted">返回同一个任务尝试。不新建对话，也不重发任务；终端控制需要单独取得。</p>
    <p v-if="listError" role="alert">{{ listError }}</p>
    <p v-else-if="listLoading && !items.length" role="status">正在核对会话回执…</p>
    <p v-else-if="!items.length" class="ws-muted">还没有已登记的会话回执。</p>
    <ul v-else class="ws-list">
      <li v-for="item in items" :key="item.dispatchId">
        <button type="button" class="ws-row" :aria-pressed="selectedId === item.dispatchId" @click="select(item.dispatchId)">
          <strong>{{ item.taskTitle }}</strong>
          <span>{{ item.provider }} · 第 {{ item.workspaceGeneration }} 代 · 尝试 {{ item.attempt }}{{ item.archiveOnlyReason ? ' · 仅查历史' : '' }}</span>
        </button>
      </li>
    </ul>
    <button v-if="cursor" type="button" class="btn btn-ghost" :disabled="listLoading" @click="load(cursor)">加载更多会话</button>
    <div v-if="selectedId" class="ws-result">
      <div class="ws-head">
        <strong>会话摘录</strong>
        <div class="ws-actions">
          <button type="button" class="btn btn-ghost" :disabled="readLoading" @click="refreshExcerpt('node')">重新读取</button>
          <button v-if="!selected?.archiveOnlyReason" type="button" class="btn btn-ghost" :disabled="readLoading" @click="refreshExcerpt('archive')">只看 Core 历史</button>
        </div>
      </div>
      <p v-if="readLoading" role="status">正在核对原节点和会话…</p>
      <p v-if="readError" role="alert">{{ readError }}</p>
      <template v-if="result">
        <p class="ws-source" role="status">{{ result.source === 'node' ? '原节点快照 · 只读' : result.source === 'core' ? 'Core 保留的历史 · 只读' : '无法读取会话正文' }}</p>
        <p class="ws-muted" v-if="result.reason">{{ reasonText[result.reason] ?? '当前无法核验。' }}</p>
        <p class="ws-muted" v-if="result.source === 'node'">快照不是进程仍在运行的证明。</p>
        <ul v-if="result.messages.length" class="ws-list">
          <li v-for="(message, index) in result.messages" :key="index" class="ws-message">
            <small>{{ message.role === 'assistant' ? 'Agent' : message.role === 'user' ? '用户' : '系统' }}</small>
            <p>{{ message.text }}</p>
          </li>
        </ul>
        <p v-else-if="result.source === 'node'" class="ws-muted">已确认会话归属，尚未记录可展示的正文。</p>
        <details><summary>会话凭据</summary>
          <dl>
            <dt>尝试 ID</dt><dd>{{ result.session.dispatchId }}</dd>
            <dt>工作树回执 ID</dt><dd>{{ result.session.checkoutId }}</dd>
            <dt>节点 ID</dt><dd>{{ result.session.nodeId }}</dd>
            <dt>提供方会话 ID</dt><dd>{{ result.session.sessionId }}</dd>
            <template v-if="result.epoch">
              <dt>节点日志游标</dt><dd>{{ result.epoch }} / {{ result.lastSeq }}</dd>
            </template>
          </dl>
        </details>
      </template>
      <DevWorkspaceTerminal v-if="showWebTerminal && terminalSession" :key="terminalSession.dispatchId"
        :workspace="workspace" :session="terminalSession" :archive-only="readFrom === 'archive'" />
    </div>
  </section>
</template>

<style scoped>
.ws-session { margin-top: 14px; border-top: 1px solid var(--line); padding-top: 12px; min-width: 0; }
.ws-head, .ws-actions { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.ws-head { justify-content: space-between; }
.ws-muted, small { color: var(--text-2); font-size: calc(12px * var(--fs)); }
.ws-list { display: grid; gap: 5px; padding: 0; list-style: none; }
.ws-row, .ws-message, .ws-result { border: 1px solid var(--line); border-radius: var(--r-sm); padding: 8px 10px; }
.ws-row { width: 100%; display: flex; gap: 5px 12px; flex-wrap: wrap; text-align: left; justify-content: space-between; background: var(--surface-2); }
.ws-row[aria-pressed="true"] { border-color: var(--accent); }
.ws-row span { font-size: calc(12px * var(--fs)); }
.ws-result { margin: 8px 0; }
.ws-source { font-weight: 700; }
.ws-message p { white-space: pre-wrap; overflow-wrap: anywhere; margin: 4px 0 0; font-size: calc(13px * var(--fs)); }
details { margin-top: 6px; font-size: calc(12px * var(--fs)); overflow-wrap: anywhere; }
dt { color: var(--text-2); font-weight: 600; }
dd { margin: 0 0 4px; }
</style>
