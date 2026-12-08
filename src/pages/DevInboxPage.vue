<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { ApiError } from '../api/client'
import FleetCoreSignIn from '../components/chat/FleetCoreSignIn.vue'
import { useFleetStore } from '../stores/fleet'
import {
  changeTicket, createTicket, listTickets, newKey, readEvents, readTicket, ticketHref, ticketLocation,
  type EventKind, type Summary, type Ticket, type TicketEvent, type TicketStatus,
} from '../services/devInbox'
import {
  composeTicketDescription, readCachedTicketMeta, rememberTicketMeta, splitTicketDescription,
  stageTicketForWorkspace, type DevTicketType,
} from '../services/devHandoff'

const props = defineProps<{ mobile?: boolean }>()
const emit = defineEmits<{ navigate: [page: string]; action: [message: string]; back: [] }>()

const fleet = useFleetStore()
const core = computed(() => fleet.coreWorkspaceRoute)

type RichSummary = Summary
type RichTicket = Ticket

const TYPE_META: Record<DevTicketType, { label: string; tone: string; defaultLabel: string }> = {
  bug: { label: 'Bug 反馈', tone: 'bug', defaultLabel: 'bug' },
  feature: { label: '功能设想', tone: 'feature', defaultLabel: 'feature' },
  improvement: { label: '体验优化', tone: 'improvement', defaultLabel: 'improvement' },
  other: { label: '其他需求', tone: '', defaultLabel: '' },
}

const ALL_LABELS = [
  { id: 'bug', tone: 'bug' },
  { id: 'feature', tone: 'feature' },
  { id: 'improvement', tone: 'improvement' },
  { id: 'ui', tone: 'feature' },
  { id: 'mobile', tone: 'warn' },
  { id: 'os:windows', tone: '' },
  { id: 'os:macos', tone: '' },
] as const

const filter = ref<TicketStatus>('pending')
const search = ref('')
const activeLabel = ref('')
const activeType = ref<DevTicketType | ''>('')
const structured = ref<boolean | null>(null)
const rows = ref<RichSummary[]>([])
const cursor = ref<string | null>(null)
const queueCounts = ref<Partial<Record<TicketStatus, number>>>({})

const selected = ref(ticketLocation())
const detail = ref<RichTicket | null>(null)
const events = ref<TicketEvent[]>([])
const before = ref<number | null>(null)
const mobileDetail = ref(Boolean(selected.value))

const note = ref('')
const composerTab = ref<'write' | 'preview'>('write')
const noteInputRef = ref<HTMLTextAreaElement | null>(null)
const listScrollRef = ref<HTMLElement | null>(null)

const openMenuId = ref<string | null>(null)
const copiedLink = ref(false)
const spinningRefresh = ref(false)
const newestEventId = ref<string | null>(null)

const listError = ref('')
const detailError = ref('')
const formError = ref('')
const actionError = ref('')
const blocked = ref(false)
const loading = ref(false)
const detailLoading = ref(false)
const busy = ref(false)

// 二步新建弹窗状态
const createDlgRef = ref<HTMLDialogElement | null>(null)
const createOpen = ref(false)
const createStep = ref<1 | 2>(1)
const createDir = ref<'fwd' | 'back'>('fwd')
const createType = ref<DevTicketType>('bug')
const createTitle = ref('')
const createRationale = ref('')
const createBody = ref('')
const createLabels = ref<string[]>([])
const createTitleInputRef = ref<HTMLInputElement | null>(null)
let dlgBackdropPressed = false

let listRead: AbortController | undefined
let detailRead: AbortController | undefined
let writeCtrl: AbortController | undefined
let pending: { signature: string; key: string } | null = null
let copyTimer: ReturnType<typeof setTimeout> | undefined
let spinTimer: ReturnType<typeof setTimeout> | undefined

function key(...args: (string | number)[]) {
  const signature = JSON.stringify(args)
  if (pending?.signature !== signature) pending = { signature, key: newKey() }
  return pending.key
}

function failure(e: unknown, missing = '这张工单不存在，或当前账号无权查看。') {
  if (e instanceof ApiError && e.status === 404) return missing
  if (e instanceof ApiError && e.status === 409) return '工单已变更。请刷新后核对再操作。'
  return e instanceof Error ? e.message : '请求失败，请稍后重试。'
}

function labelTone(name: string): string {
  const found = ALL_LABELS.find(item => item.id === name)
  if (found) return found.tone
  if (/bug|crash|error/i.test(name)) return 'bug'
  if (/feat|ui|design/i.test(name)) return 'feature'
  if (/improv|perf|opt/i.test(name)) return 'improvement'
  if (/mobile|warn|ios|android/i.test(name)) return 'warn'
  return ''
}

function ticketLabels(item: RichSummary | RichTicket): string[] {
  if (Array.isArray(item.labels)) return item.labels
  return readCachedTicketMeta(item.id)?.labels ?? []
}

function ticketType(item: RichSummary | RichTicket): DevTicketType {
  if (item.type && item.type in TYPE_META) return item.type
  const cached = readCachedTicketMeta(item.id)?.type
  if (cached) return cached
  const labels = ticketLabels(item)
  if (labels.includes('bug')) return 'bug'
  if (labels.includes('feature')) return 'feature'
  if (labels.includes('improvement')) return 'improvement'
  return 'other'
}

const availableFilterLabels = computed(() => {
  const used = new Set<string>()
  for (const row of rows.value) {
    for (const lbl of ticketLabels(row)) used.add(lbl)
  }
  const base = ['bug', 'feature', 'improvement', 'ui', 'mobile', 'os:windows', 'os:macos']
  for (const b of base) used.add(b)
  return [...used]
})

const filteredRows = computed(() => {
  if (structured.value === true) return rows.value
  const q = search.value.trim().toLowerCase()
  const lbl = activeLabel.value
  return rows.value.filter(row => {
    const labels = ticketLabels(row)
    if (lbl && !labels.includes(lbl)) return false
    if (activeType.value && ticketType(row) !== activeType.value) return false
    if (!q) return true
    return row.title.toLowerCase().includes(q)
      || row.id.toLowerCase().includes(q)
      || labels.some(x => x.toLowerCase().includes(q))
  })
})

const parsedDetail = computed(() => {
  if (!detail.value) return { rationale: '', body: '' }
  if (detail.value.rationale != null) return { rationale: detail.value.rationale, body: detail.value.description }
  return splitTicketDescription(detail.value.description)
})

const sortedEvents = computed(() => {
  return [...events.value].sort((a, b) => a.revision - b.revision)
})

function formatRelativeTime(value: string): string {
  const ts = Date.parse(value)
  if (Number.isNaN(ts)) return ''
  const diff = Date.now() - ts
  const sec = Math.floor(diff / 1000)
  if (sec < 60) return '刚刚'
  const min = Math.floor(sec / 60)
  if (min < 60) return `${min} 分钟前`
  const hour = Math.floor(min / 60)
  if (hour < 24) return `${hour} 小时前`
  const day = Math.floor(hour / 24)
  if (day < 30) return `${day} 天前`
  return new Date(ts).toLocaleDateString('zh-CN')
}

function formatFullTime(value: string): string {
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? '' : date.toLocaleString('zh-CN', { hour12: false })
}

function attemptHref(workspace: string, session: string, gen: number) {
  return '/dev-workspaces?' + new URLSearchParams({ workspace, session, generation: String(gen) })
}

function shortId(id: string): string {
  return id.length > 8 ? id.slice(0, 8) : id
}

function authorInitial(item: RichSummary | RichTicket): string {
  const name = item.authorName?.trim()
  if (name) return name.slice(0, 1).toUpperCase()
  return 'S'
}

async function loadList(after: string | null = null) {
  listRead?.abort()
  const c = core.value
  const state = filter.value
  if (!c) return
  const req = listRead = new AbortController()
  loading.value = true
  listError.value = ''
  blocked.value = false
  if (!after) {
    rows.value = []
    cursor.value = null
  }
  try {
    const p = await listTickets(c, state, after, req.signal, {
      label: activeLabel.value, type: activeType.value || undefined, q: search.value.trim(),
    })
    if (req.signal.aborted) return
    const merged = after ? [...rows.value, ...(p.items as RichSummary[])] : (p.items as RichSummary[])
    rows.value = merged
    cursor.value = p.nextCursor
    structured.value = p.counts !== undefined
    queueCounts.value = p.counts ?? {}
    if (!selected.value && merged.length && !props.mobile) {
      select(merged[0].id, false)
    }
  } catch (e) {
    if (!req.signal.aborted) {
      blocked.value = e instanceof ApiError && e.status === 404
      listError.value = failure(e, '当前 Core 尚未开放开发工单。')
    }
  } finally {
    if (!req.signal.aborted) loading.value = false
  }
}

async function loadDetail(older = false) {
  detailRead?.abort()
  const c = core.value
  const id = selected.value
  const req = detailRead = new AbortController()
  detailError.value = ''
  if (!older) {
    detail.value = null
    events.value = []
    before.value = null
  }
  if (!c || !id) {
    detailLoading.value = false
    return
  }
  detailLoading.value = true
  try {
    const ticket = older ? detail.value : (await readTicket(c, id, req.signal)) as RichTicket
    const p = await readEvents(c, id, older ? before.value : null, req.signal)
    if (req.signal.aborted || !ticket) return
    detail.value = ticket
    events.value = older ? [...events.value, ...p.items] : p.items
    before.value = p.nextBefore
  } catch (e) {
    if (!req.signal.aborted) detailError.value = failure(e)
  } finally {
    if (!req.signal.aborted) detailLoading.value = false
  }
}

function select(id: string, openMobilePane = true) {
  openMenuId.value = null
  window.history.replaceState(window.history.state, '', ticketHref(id))
  selected.value = id
  if (openMobilePane) mobileDetail.value = true
}

function switchFilter(next: TicketStatus) {
  if (filter.value === next) return
  openMenuId.value = null
  filter.value = next
}

function toggleLabelFilter(lbl: string) {
  activeLabel.value = activeLabel.value === lbl ? '' : lbl
}

function onListScroll() {
  const el = listScrollRef.value
  if (!el || loading.value || !cursor.value) return
  if (el.scrollHeight - el.scrollTop - el.clientHeight < 140) {
    void loadList(cursor.value)
  }
}

function locationChanged() {
  selected.value = ticketLocation()
  mobileDetail.value = Boolean(selected.value)
}

async function openCreateModal() {
  openMenuId.value = null
  formError.value = ''
  createStep.value = 1
  createDir.value = 'fwd'
  createTitle.value = ''
  createRationale.value = ''
  createBody.value = ''
  createLabels.value = []
  createOpen.value = true
  await nextTick()
  const dlg = createDlgRef.value
  if (dlg && !dlg.open) dlg.showModal()
}

function closeCreateModal() {
  if (busy.value) return
  dismissCreateModal()
}

function dismissCreateModal() {
  createOpen.value = false
  const dlg = createDlgRef.value
  if (dlg?.open) dlg.close()
}

async function pickCreateType(type: DevTicketType) {
  createType.value = type
  createDir.value = 'fwd'
  createStep.value = 2
  const def = TYPE_META[type].defaultLabel
  createLabels.value = def ? [def] : []
  formError.value = ''
  await nextTick()
  createTitleInputRef.value?.focus()
}

function backToTypeStep() {
  createDir.value = 'back'
  createStep.value = 1
  formError.value = ''
}

function toggleCreateLabel(lbl: string) {
  if (createLabels.value.includes(lbl)) {
    createLabels.value = createLabels.value.filter(x => x !== lbl)
  } else {
    createLabels.value = [...createLabels.value, lbl]
  }
}

function onDialogPointerDown(e: PointerEvent) {
  dlgBackdropPressed = e.target === createDlgRef.value
}
function onDialogClick(e: MouseEvent) {
  if (dlgBackdropPressed && e.target === createDlgRef.value) closeCreateModal()
  dlgBackdropPressed = false
}
function onDialogCancel(e: Event) {
  e.preventDefault()
  closeCreateModal()
}

async function submitCreate() {
  const c = core.value
  const cleanTitle = createTitle.value.trim()
  if (!c || busy.value || !cleanTitle || structured.value === null) return
  // Old Core accepts legacy prose only. Never silently retry a failed structured write as legacy.
  const fields = structured.value ? {
    type: createType.value, labels: [...createLabels.value].sort(), rationale: createRationale.value.trim(),
  } : undefined
  const composed = fields ? createBody.value.trim() : composeTicketDescription(createRationale.value, createBody.value)
  const req = writeCtrl = new AbortController()
  busy.value = true
  formError.value = ''
  try {
    const ticket = await createTicket(c, key('create', cleanTitle, composed, JSON.stringify(fields ?? null)), cleanTitle, composed, req.signal, fields)
    if (req.signal.aborted) return
    pending = null
    if (!fields) rememberTicketMeta(ticket.id, {
      type: createType.value,
      labels: createLabels.value,
      rationale: createRationale.value.trim(),
    })
    dismissCreateModal()
    select(ticket.id)
    filter.value = 'pending'
    void loadList()
    emit('action', '工单已创建（未启动 Agent）')
  } catch (e) {
    if (!req.signal.aborted) formError.value = failure(e, '当前 Core 尚未开放开发工单。')
  } finally {
    if (!req.signal.aborted) busy.value = false
  }
}

async function act(kind: EventKind, explicitTarget?: RichTicket) {
  const c = core.value
  const t = explicitTarget ?? detail.value
  if (!c || !t || busy.value || (kind === 'note' && !note.value.trim())) return
  const req = writeCtrl = new AbortController()
  busy.value = true
  actionError.value = ''
  try {
    const ev = await changeTicket(
      c,
      t,
      key(t.id, t.revision, kind, kind === 'note' ? note.value.trim() : ''),
      kind,
      note.value.trim(),
      req.signal,
    )
    if (req.signal.aborted) return
    pending = null
    newestEventId.value = ev.id
    if (selected.value === t.id) {
      if (kind === 'note') {
        note.value = ''
        composerTab.value = 'write'
      }
      void loadDetail()
    }
    void loadList()
    if (kind === 'resolve') emit('action', '已标记为已处理')
    else if (kind === 'reopen') emit('action', '已重新打开工单')
    else if (kind === 'start') emit('action', '已标为处理中（未启动 Agent）')
    else if (kind === 'defer') emit('action', '已退回待处理')
    else emit('action', '已添加跟进备注')
  } catch (e) {
    if (!req.signal.aborted && selected.value === t.id) actionError.value = failure(e)
    else if (!req.signal.aborted) emit('action', failure(e))
  } finally {
    if (!req.signal.aborted) busy.value = false
  }
}

async function rowTransition(row: RichSummary, kind: 'resolve' | 'reopen') {
  openMenuId.value = null
  const c = core.value
  if (!c || busy.value) return
  if (detail.value && detail.value.id === row.id) {
    await act(kind, detail.value)
    return
  }
  try {
    const full = await readTicket(c, row.id, new AbortController().signal)
    await act(kind, full as RichTicket)
  } catch (e) {
    emit('action', failure(e))
  }
}

async function handoffToWorkspace(row: RichSummary) {
  openMenuId.value = null
  const c = core.value
  if (!c) return
  let full: RichTicket | null = detail.value && detail.value.id === row.id ? detail.value : null
  if (!full && c) {
    try {
      full = (await readTicket(c, row.id, new AbortController().signal)) as RichTicket
    } catch (e) {
      emit('action', failure(e)); return
    }
  }
  if (!full || core.value !== c) return
  const split = full.rationale != null ? { rationale: full.rationale, body: full.description } : splitTicketDescription(full.description)
  stageTicketForWorkspace({
    id: row.id,
    title: full?.title ?? row.title,
    description: split.body,
    rationale: (full?.rationale ?? '') || split.rationale,
    labels: ticketLabels(full ?? row),
    type: ticketType(full ?? row),
    href: ticketHref(row.id),
  }, c)
  emit('action', '已带入工作区草稿（未启动 Agent）')
  emit('navigate', 'DevWorkspaces')
}

async function copyPermalink() {
  if (!detail.value) return
  const href = `${window.location.origin}${ticketHref(detail.value.id)}`
  try {
    await navigator.clipboard.writeText(href)
  } catch {
    emit('action', '无法访问剪贴板，请复制地址栏中的工单链接。')
    return
  }
  copiedLink.value = true
  if (copyTimer) clearTimeout(copyTimer)
  copyTimer = setTimeout(() => { copiedLink.value = false }, 1800)
  emit('action', '已复制工单固定链接')
}

function insertMarkdown(kind: 'bold' | 'code' | 'fence' | 'list') {
  const el = noteInputRef.value
  const val = note.value
  const start = el?.selectionStart ?? val.length
  const end = el?.selectionEnd ?? val.length
  const sel = val.slice(start, end)
  let insert = ''
  if (kind === 'bold') insert = `**${sel || '加粗文本'}**`
  else if (kind === 'code') insert = `\`${sel || 'code'}\``
  else if (kind === 'fence') insert = `\n\`\`\`\n${sel || ''}\n\`\`\`\n`
  else insert = `\n- ${sel || ''}`
  note.value = val.slice(0, start) + insert + val.slice(end)
  composerTab.value = 'write'
  void nextTick(() => {
    el?.focus()
    const pos = start + insert.length
    el?.setSelectionRange(pos, pos)
  })
}

function refresh() {
  actionError.value = ''
  spinningRefresh.value = false
  void nextTick(() => { spinningRefresh.value = true })
  if (spinTimer) clearTimeout(spinTimer)
  spinTimer = setTimeout(() => { spinningRefresh.value = false }, 520)
  void loadList()
  void loadDetail()
}

function stop() {
  listRead?.abort()
  detailRead?.abort()
  writeCtrl?.abort()
}

function closeMenusOnOutsideClick(e: MouseEvent) {
  if (!openMenuId.value) return
  const target = e.target as Element | null
  if (!target?.closest('.gh-row-more-wrap')) openMenuId.value = null
}

function onGlobalKeydown(e: KeyboardEvent) {
  if (e.key === 'Escape' && openMenuId.value) openMenuId.value = null
}

watch(core, () => {
  stop()
  pending = null
  busy.value = false
  blocked.value = false
  note.value = ''
  formError.value = ''
  actionError.value = ''
  rows.value = []
  cursor.value = null
  queueCounts.value = {}
  structured.value = null
  filter.value = 'pending'
  search.value = ''; activeLabel.value = ''; activeType.value = ''
  refresh()
}, { immediate: true, flush: 'sync' })

watch([filter, search, activeLabel, activeType], () => { void loadList() })
watch(selected, () => {
  note.value = ''
  actionError.value = ''
  composerTab.value = 'write'
  void loadDetail()
}, { flush: 'sync' })

onMounted(() => {
  window.addEventListener('popstate', locationChanged)
  document.addEventListener('click', closeMenusOnOutsideClick)
  document.addEventListener('keydown', onGlobalKeydown)
})

onBeforeUnmount(() => {
  stop()
  if (copyTimer) clearTimeout(copyTimer)
  if (spinTimer) clearTimeout(spinTimer)
  window.removeEventListener('popstate', locationChanged)
  document.removeEventListener('click', closeMenusOnOutsideClick)
  document.removeEventListener('keydown', onGlobalKeydown)
})

function handleMobileBack() {
  if (props.mobile && mobileDetail.value) {
    mobileDetail.value = false
    return true
  }
  return false
}

defineExpose({ openCreate: openCreateModal, handleMobileBack })
</script>

<template>
  <section class="inbox-root" aria-label="开发工单">
    <div v-if="!core" class="inbox-gate">
      <FleetCoreSignIn v-if="fleet.coreSignInUrl" feature="开发工单" />
      <div v-else class="inbox-empty-card mat">
        <h2>尚未连接 Core</h2>
        <p>开发工单保存在 Studiolo Core，连接后即可查阅与新建。</p>
        <button class="ibtn ibtn-ghost" type="button" @click="emit('navigate', 'Settings')">打开设置</button>
      </div>
    </div>

    <div v-else-if="blocked" class="inbox-gate">
      <div class="inbox-empty-card mat" role="alert">
        <h2>开发工单暂不可用</h2>
        <p>{{ listError }}</p>
        <button class="ibtn ibtn-ghost" type="button" @click="refresh">重新检查</button>
      </div>
    </div>

    <div v-else class="inbox-shell" :class="{ 'mobile-detail': mobileDetail }">
      <!-- 左栏：极简单行顶栏 + 搜索标签 + 统一高度队列（无底栏） -->
      <aside class="col-list" aria-label="工单队列">
        <div class="list-toolbar">
          <div class="state-icons" role="group" aria-label="状态筛选">
            <button
              type="button"
              class="state-icon-btn"
              :aria-pressed="filter === 'pending'"
              aria-label="待处理"
              data-tip="Open · 待处理"
              @click="switchFilter('pending')"
            >
              <svg class="st-ic open" viewBox="0 0 16 16" fill="none" aria-hidden="true">
                <circle cx="8" cy="8" r="6.1" stroke="currentColor" stroke-width="1.55" />
                <circle class="ic-core" cx="8" cy="8" r="2.1" fill="currentColor" />
              </svg>
              <span v-if="queueCounts.pending !== undefined" class="mini-cnt num">{{ queueCounts.pending }}</span>
            </button>
            <button v-if="structured" type="button" class="state-icon-btn" :aria-pressed="filter === 'active'"
              aria-label="处理中" data-tip="Active · 处理中" @click="switchFilter('active')">
              <span aria-hidden="true">◐</span><span class="mini-cnt num">{{ queueCounts.active }}</span>
            </button>
            <button
              type="button"
              class="state-icon-btn"
              :aria-pressed="filter === 'resolved'"
              aria-label="已处理"
              data-tip="Closed · 已处理"
              @click="switchFilter('resolved')"
            >
              <svg class="st-ic closed" viewBox="0 0 16 16" fill="none" aria-hidden="true">
                <circle cx="8" cy="8" r="6.1" stroke="currentColor" stroke-width="1.55" />
                <path class="ic-check" d="M5.2 8.2 7.1 10.1 10.9 6.1" stroke="currentColor" stroke-width="1.55" stroke-linecap="round" stroke-linejoin="round" />
              </svg>
              <span v-if="queueCounts.resolved !== undefined" class="mini-cnt num">{{ queueCounts.resolved }}</span>
            </button>
          </div>

          <div class="toolbar-right">
            <button
              type="button"
              class="iicon-btn"
              :class="{ 'is-spinning': spinningRefresh }"
              :disabled="loading"
              aria-label="刷新工单"
              data-tip="刷新"
              @click="refresh"
            >
              <svg class="ic" viewBox="0 0 24 24" aria-hidden="true">
                <path d="M20.5 12a8.5 8.5 0 1 1-2.5-6" />
                <path d="M20.5 4v5h-5" />
              </svg>
            </button>
            <button type="button" class="ibtn ibtn-create" @click="openCreateModal">
              <svg class="ic" viewBox="0 0 24 24" aria-hidden="true"><path d="M12 5v14M5 12h14" /></svg>
              <span>新建工单</span>
            </button>
          </div>
        </div>

        <div class="filter-strip">
          <div class="search-box">
            <svg class="ic" viewBox="0 0 24 24" aria-hidden="true">
              <circle cx="11" cy="11" r="7" /><path d="m20 20-3.5-3.5" />
            </svg>
            <input v-model="search" type="search" aria-label="筛选工单" maxlength="160" autocomplete="off" />
          </div>
          <div class="label-filters" role="group" aria-label="标签筛选">
            <select v-model="activeType" aria-label="工单类型筛选" class="lf-btn">
              <option value="">全部类型</option>
              <option v-for="(value, name) in TYPE_META" :key="name" :value="name">{{ value.label }}</option>
            </select>
            <button
              v-for="lbl in availableFilterLabels"
              :key="lbl"
              type="button"
              class="lf-btn"
              :aria-pressed="activeLabel === lbl"
              @click="toggleLabelFilter(lbl)"
            >
              {{ lbl }}
            </button>
          </div>
        </div>

        <div ref="listScrollRef" class="list-scroll" @scroll.passive="onListScroll">
          <p v-if="listError" class="inline-alert" role="alert">{{ listError }}</p>
          <p v-else-if="loading && !rows.length" class="list-empty" role="status">正在读取…</p>
          <p v-else-if="!filteredRows.length" class="list-empty">当前筛选下没有工单</p>

          <ul v-else class="gh-list">
            <li
              v-for="r in filteredRows"
              :key="r.id"
              class="gh-row"
              :class="{ 'is-selected': r.id === selected, 'menu-open': openMenuId === r.id }"
            >
              <a
                class="gh-row-main"
                :href="ticketHref(r.id)"
                :aria-current="r.id === selected ? 'page' : undefined"
                @click.prevent="select(r.id)"
              >
                <span class="gh-row-ic">
                  <svg v-if="r.status === 'pending'" class="st-ic open" viewBox="0 0 16 16" fill="none" aria-hidden="true">
                    <circle cx="8" cy="8" r="6.1" stroke="currentColor" stroke-width="1.55" />
                    <circle class="ic-core" cx="8" cy="8" r="2.1" fill="currentColor" />
                  </svg>
                  <span v-else-if="r.status === 'active'" aria-label="处理中">◐</span>
                  <svg v-else class="st-ic closed" viewBox="0 0 16 16" fill="none" aria-hidden="true">
                    <circle cx="8" cy="8" r="6.1" stroke="currentColor" stroke-width="1.55" />
                    <path class="ic-check" d="M5.2 8.2 7.1 10.1 10.9 6.1" stroke="currentColor" stroke-width="1.55" stroke-linecap="round" stroke-linejoin="round" />
                  </svg>
                </span>
                <span class="gh-row-body">
                  <span class="gh-row-title-text">{{ r.title }}</span>
                  <span class="gh-row-labels">
                    <span v-if="r.type" class="lbl" :class="TYPE_META[r.type].tone">{{ TYPE_META[r.type].label }}</span>
                    <span
                      v-for="lbl in ticketLabels(r).filter(l => l !== r.type).slice(0, 3)"
                      :key="lbl"
                      class="lbl"
                      :class="labelTone(lbl)"
                    >{{ lbl }}</span>
                  </span>
                  <span class="gh-row-meta">
                    <span class="mono num">{{ r.number ? `#${r.number}` : `#${shortId(r.id)}` }}</span>
                    <span class="meta-author">{{ r.authorName || 'Studiolo 自建' }} · {{ formatRelativeTime(r.createdAt) }}</span>
                    <span class="mini-stat num">{{ r.commentCount != null ? r.commentCount + ' 备注' : 'v' + r.revision }}</span>
                  </span>
                </span>
              </a>

              <div class="gh-row-more-wrap">
                <button
                  type="button"
                  class="gh-more-btn"
                  aria-label="工单操作"
                  :aria-expanded="openMenuId === r.id"
                  @click.stop="openMenuId = openMenuId === r.id ? null : r.id"
                >
                  <svg class="ic" viewBox="0 0 24 24" aria-hidden="true">
                    <circle cx="12" cy="5.5" r="1.55" fill="currentColor" stroke="none" />
                    <circle cx="12" cy="12" r="1.55" fill="currentColor" stroke="none" />
                    <circle cx="12" cy="18.5" r="1.55" fill="currentColor" stroke="none" />
                  </svg>
                </button>
                <div v-if="openMenuId === r.id" class="row-menu" role="menu">
                  <button
                    v-if="r.status !== 'resolved'"
                    type="button"
                    role="menuitem"
                    :disabled="busy"
                    @click="rowTransition(r, 'resolve')"
                  >
                    <svg class="st-ic closed" viewBox="0 0 16 16" fill="none" aria-hidden="true">
                      <circle cx="8" cy="8" r="6.1" stroke="currentColor" stroke-width="1.55" />
                      <path d="M5.2 8.2 7.1 10.1 10.9 6.1" stroke="currentColor" stroke-width="1.55" stroke-linecap="round" stroke-linejoin="round" />
                    </svg>
                    <span>标记已处理</span>
                  </button>
                  <button
                    v-else
                    type="button"
                    role="menuitem"
                    :disabled="busy"
                    @click="rowTransition(r, 'reopen')"
                  >
                    <svg class="st-ic open" viewBox="0 0 16 16" fill="none" aria-hidden="true">
                      <circle cx="8" cy="8" r="6.1" stroke="currentColor" stroke-width="1.55" />
                      <circle cx="8" cy="8" r="2.1" fill="currentColor" />
                    </svg>
                    <span>重新打开</span>
                  </button>
                  <div class="m-sep" role="separator" />
                  <button type="button" role="menuitem" class="accent" @click="handoffToWorkspace(r)">
                    <svg class="ic" viewBox="0 0 24 24" aria-hidden="true">
                      <path d="M7 17 17 7M9 7h8v8" />
                    </svg>
                    <span>带到工作区</span>
                  </button>
                </div>
              </div>
            </li>
          </ul>
          <p v-if="loading && rows.length" class="list-loading-more" role="status">正在加载…</p>
        </div>
      </aside>

      <!-- 右栏：直接呈现正文、时间轴与备注输入 -->
      <section class="col-detail" aria-label="工单详情">
        <div class="mobile-back-bar">
          <button type="button" class="ibtn ibtn-subtle" @click="mobileDetail = false">
            <svg class="ic" viewBox="0 0 24 24" aria-hidden="true"><path d="M19 12H5M10.5 6.5 5 12l5.5 5.5" /></svg>
            <span>返回列表</span>
          </button>
        </div>

        <div class="detail-scroll">
          <p v-if="detailError" class="inline-alert" role="alert">{{ detailError }}</p>
          <p v-else-if="detailLoading && !detail" class="detail-empty" role="status">正在读取记录…</p>
          <div v-else-if="!detail" class="detail-empty">选择一张工单查看详情</div>

          <div v-else :key="detail.id" class="detail-inner enter">
            <header class="issue-hero">
              <h2>
                {{ detail.title }}
                <span class="issue-num mono num">{{ detail.number ? `#${detail.number}` : `#${shortId(detail.id)}` }}</span>
              </h2>
              <div class="issue-hero-meta">
                <span class="state-pill animate-pop" :class="detail.status !== 'resolved' ? 'open' : 'closed'">
                  <svg v-if="detail.status === 'pending'" class="st-ic open" viewBox="0 0 16 16" fill="none" aria-hidden="true">
                    <circle cx="8" cy="8" r="6.1" stroke="currentColor" stroke-width="1.55" />
                    <circle class="ic-core" cx="8" cy="8" r="2.1" fill="currentColor" />
                  </svg>
                  <span v-else-if="detail.status === 'active'" aria-hidden="true">◐</span>
                  <svg v-else class="st-ic closed animate-draw" viewBox="0 0 16 16" fill="none" aria-hidden="true">
                    <circle cx="8" cy="8" r="6.1" stroke="currentColor" stroke-width="1.55" />
                    <path class="ic-check" d="M5.2 8.2 7.1 10.1 10.9 6.1" stroke="currentColor" stroke-width="1.55" stroke-linecap="round" stroke-linejoin="round" />
                  </svg>
                  <span>{{ {pending:'待处理',active:'处理中',resolved:'已处理'}[detail.status] }}</span>
                </span>
                <span>{{ detail.authorName || 'Studiolo 自建' }} · 第 {{ detail.revision }} 版 · {{ formatFullTime(detail.createdAt) }}</span>
                <span v-if="detail.type" class="lbl" :class="TYPE_META[detail.type].tone">{{ TYPE_META[detail.type].label }}</span>
                <span
                  v-for="lbl in ticketLabels(detail).filter(l => l !== detail?.type)"
                  :key="lbl"
                  class="lbl"
                  :class="labelTone(lbl)"
                >{{ lbl }}</span>
              </div>
            </header>

            <!-- OP 正文卡 -->
            <article class="op-card">
              <div class="op-card-head">
                <div class="op-author">
                  <span class="op-avatar">{{ authorInitial(detail) }}</span>
                  <strong>{{ detail.authorName || 'Studiolo 自建' }}</strong>
                  <span>创建于 {{ formatRelativeTime(detail.createdAt) }}</span>
                </div>
                <button
                  type="button"
                  class="permalink-chip"
                  :class="{ copied: copiedLink, 'animate-draw': copiedLink }"
                  @click="copyPermalink"
                >
                  <svg v-if="copiedLink" class="ic" viewBox="0 0 24 24" aria-hidden="true">
                    <path class="draw-stroke" d="M5 12.8 9.8 17.5 19.2 7.5" />
                  </svg>
                  <svg v-else class="ic" viewBox="0 0 24 24" aria-hidden="true">
                    <path d="M10 13a5 5 0 0 0 7.54.54l3-3a5 5 0 0 0-7.07-7.07l-1.72 1.71" />
                    <path d="M14 11a5 5 0 0 0-7.54-.54l-3 3a5 5 0 0 0 7.07 7.07l1.71-1.71" />
                  </svg>
                  <span>/dev-inbox?ticket={{ shortId(detail.id) }}</span>
                </button>
              </div>
              <div class="op-body">
                <div v-if="parsedDetail.rationale" class="why-box" :class="{ bug: ticketType(detail) === 'bug' }">
                  <div class="why-title">为什么要开这个工单</div>
                  <p>{{ parsedDetail.rationale }}</p>
                </div>
                <div v-if="parsedDetail.body" class="desc-prose">{{ parsedDetail.body }}</div>
                <div v-else-if="!parsedDetail.rationale" class="desc-prose faint">没有补充说明。</div>
              </div>
            </article>

            <!-- 垂直时间轴 -->
            <div v-if="sortedEvents.length || before" class="tl-wrap">
              <div v-if="before" class="tl-event">
                <span class="tl-badge">
                  <svg class="ic" viewBox="0 0 24 24" aria-hidden="true"><path d="M12 5v14M5 12h14" /></svg>
                </span>
                <button type="button" class="ibtn ibtn-ghost ibtn-xs" :disabled="detailLoading" @click="loadDetail(true)">
                  读取更早记录
                </button>
              </div>

              <template v-for="e in sortedEvents" :key="e.id">
                <article v-if="e.kind === 'note'" class="comment-card" :class="{ 'is-new': e.id === newestEventId }">
                  <div class="comment-card-head">
                    <div class="op-author">
                      <span class="op-avatar">{{ e.authorName?.slice(0,1) || 'S' }}</span>
                      <strong>{{ e.authorName || 'Studiolo' }} · 跟进备注</strong>
                      <span class="mono num">#{{ e.revision }}</span>
                    </div>
                    <span>{{ formatFullTime(e.createdAt) }}</span>
                  </div>
                  <div class="comment-card-body">{{ e.note }}</div>
                </article>

                <div v-else class="tl-event">
                  <span class="tl-badge" :class="e.kind === 'resolve' ? 'closed' : 'open'">
                    <svg v-if="e.kind === 'resolve'" viewBox="0 0 16 16" fill="none" aria-hidden="true">
                      <path d="M4 8.3 6.7 11 12.2 5.2" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" />
                    </svg>
                    <svg v-else viewBox="0 0 16 16" fill="none" aria-hidden="true">
                      <circle cx="8" cy="8" r="5.5" stroke="currentColor" stroke-width="1.55" />
                      <circle cx="8" cy="8" r="2" fill="currentColor" />
                    </svg>
                  </span>
                  <div class="tl-event-text">
                    <b>{{ {resolve:'标记已处理',reopen:'重新打开',start:'开始处理',defer:'退回待处理',set_labels:'更新标签'}[e.kind] }} · {{ e.authorName || 'Studiolo' }}</b>
                    <span v-if="e.kind === 'set_labels'">{{ e.previousLabels?.join('、') || '无标签' }} → {{ e.labels?.join('、') || '无标签' }}</span>
                    <span class="mono num">#{{ e.revision }}</span>
                    <span class="faint">{{ formatFullTime(e.createdAt) }}</span>
                  </div>
                </div>
              </template>
            </div>

            <section v-if="detail.linkedRuns?.length" aria-label="工作区执行记录" class="tl-wrap">
              <strong>关联工作区执行（最近 100 项）</strong>
              <article v-for="run in detail.linkedRuns" :key="run.runId" class="comment-card">
                <div class="comment-card-head">{{ run.title }} · {{ run.workspaceName }} · 第 {{ run.generation }} 代</div>
                <div class="comment-card-body">
                  <span v-if="!run.attempts.length">已登记，暂无派工回执</span>
                  <p v-for="attempt in run.attempts" :key="attempt.dispatchId">
                    <a :href="attemptHref(run.workspaceId, attempt.dispatchId, run.generation)">
                      第 {{ attempt.attempt }} 次派工 · {{ attempt.receiptReceived ? '已收到执行回执' : '暂无执行回执' }}
                    </a>
                    <span v-if="attempt.headSha"> · 观测到 HEAD {{ attempt.headSha.slice(0, 12) }}</span>
                  </p>
                </div>
              </article>
            </section>
            <!-- 底部备注编辑器 -->
            <form class="composer-box" @submit.prevent="act('note')">
              <div class="composer-tabs">
                <div class="ctab-group" role="tablist" aria-label="编辑视图">
                  <button type="button" class="ctab" :aria-pressed="composerTab === 'write'" @click="composerTab = 'write'">编写备注</button>
                  <button type="button" class="ctab" :aria-pressed="composerTab === 'preview'" @click="composerTab = 'preview'">预览</button>
                </div>
                <div class="md-tools">
                  <button type="button" aria-label="加粗" title="加粗" @click="insertMarkdown('bold')">
                    <svg class="ic" viewBox="0 0 24 24" aria-hidden="true"><path d="M7 5h6a3.5 3.5 0 0 1 0 7H7zM7 12h7a3.5 3.5 0 0 1 0 7H7z" /></svg>
                  </button>
                  <button type="button" aria-label="行内代码" title="行内代码" @click="insertMarkdown('code')">
                    <svg class="ic" viewBox="0 0 24 24" aria-hidden="true"><path d="m8 9-3 3 3 3M16 9l3 3-3 3M13.5 7l-3 10" /></svg>
                  </button>
                  <button type="button" aria-label="代码块" title="代码块" @click="insertMarkdown('fence')">
                    <svg class="ic" viewBox="0 0 24 24" aria-hidden="true"><rect x="3.5" y="4.5" width="17" height="15" rx="2" /><path d="M8 10h8M8 14h5" /></svg>
                  </button>
                  <button type="button" aria-label="列表" title="列表" @click="insertMarkdown('list')">
                    <svg class="ic" viewBox="0 0 24 24" aria-hidden="true"><path d="M9 6h11M9 12h11M9 18h11M4.5 6h.01M4.5 12h.01M4.5 18h.01" /></svg>
                  </button>
                </div>
              </div>

              <div class="composer-body">
                <textarea
                  v-if="composerTab === 'write'"
                  ref="noteInputRef"
                  v-model="note"
                  maxlength="4000"
                  aria-label="跟进备注"
                  :disabled="busy || detailLoading"
                />
                <div v-else class="composer-preview">{{ note.trim() || '暂无内容' }}</div>
                <p v-if="actionError" class="inline-alert composer-alert" role="alert">{{ actionError }}</p>
              </div>

              <div class="composer-foot">
                <button v-if="structured && detail.status !== 'resolved'" type="button" class="ibtn ibtn-ghost" :disabled="busy || detailLoading" @click="act(detail.status === 'pending' ? 'start' : 'defer')">{{ detail.status === 'pending' ? '开始处理' : '退回待处理' }}</button>
                <button
                  type="button"
                  class="ibtn ibtn-ghost"
                  :disabled="busy || detailLoading"
                  @click="act(detail.status !== 'resolved' ? 'resolve' : 'reopen')"
                >
                  {{ detail.status !== 'resolved' ? '标记已处理' : '重新打开' }}
                </button>
                <button type="submit" class="ibtn ibtn-create" :disabled="busy || detailLoading || !note.trim()">
                  添加备注
                </button>
              </div>
            </form>
          </div>
        </div>
      </section>
    </div>

    <!-- 新建工单二步弹窗（Step 1 正方形 2×2 磁贴 → Step 2 极简表单） -->
    <Teleport to="body">
      <dialog
        ref="createDlgRef"
        class="inbox-dlg"
        :class="{ 'is-square': createStep === 1 }"
        aria-label="新建工单"
        closedby="any"
        @pointerdown="onDialogPointerDown"
        @click="onDialogClick"
        @cancel="onDialogCancel"
      >
        <div v-if="createOpen" class="dlg-inner">
          <div v-if="createStep === 1" class="type-square-wrap" :class="createDir === 'back' ? 'dlg-step-back' : ''">
            <div class="type-square-top">
              <button type="button" class="iicon-btn" aria-label="关闭" @click="closeCreateModal">
                <svg class="ic" viewBox="0 0 24 24" aria-hidden="true"><path d="M6.5 6.5 17.5 17.5M17.5 6.5 6.5 17.5" /></svg>
              </button>
            </div>
            <div class="type-grid">
              <button type="button" class="type-tile" @click="pickCreateType('bug')">
                <span class="type-opt-ic bug">
                  <svg class="ic" viewBox="0 0 24 24" aria-hidden="true">
                    <path d="M9 9.5a3 3 0 0 1 6 0v5a3 3 0 0 1-6 0z" />
                    <path d="M9.5 6.5 8 5M14.5 6.5 16 5M5 10h4M15 10h4M4.5 14h4.5M15 14h4.5M6 17.5l3-1.5M18 17.5l-3-1.5" />
                  </svg>
                </span>
                <b>Bug 反馈</b>
              </button>
              <button type="button" class="type-tile" @click="pickCreateType('feature')">
                <span class="type-opt-ic feature">
                  <svg class="ic" viewBox="0 0 24 24" aria-hidden="true">
                    <path d="m12 3 2.1 5.6L20 10.5l-5.9 2L12 18.5l-2.1-6-5.9-2 5.9-1.9z" />
                    <path d="M18.5 16.5v3M17 18h3" />
                  </svg>
                </span>
                <b>功能设想</b>
              </button>
              <button type="button" class="type-tile" @click="pickCreateType('improvement')">
                <span class="type-opt-ic improvement">
                  <svg class="ic" viewBox="0 0 24 24" aria-hidden="true">
                    <path d="M12 19V5M6.5 10.5 12 5l5.5 5.5" />
                  </svg>
                </span>
                <b>体验优化</b>
              </button>
              <button type="button" class="type-tile" @click="pickCreateType('other')">
                <span class="type-opt-ic">
                  <svg class="ic" viewBox="0 0 24 24" aria-hidden="true">
                    <rect x="4" y="4" width="16" height="16" rx="3" />
                    <path d="M8.5 10h7M8.5 14h4.5" />
                  </svg>
                </span>
                <b>其他需求</b>
              </button>
            </div>
          </div>

          <form v-else class="dlg-form dlg-step-fwd" @submit.prevent="submitCreate">
            <div class="dlg-head">
              <div class="dlg-head-left">
                <button type="button" class="iicon-btn" aria-label="返回选择类型" @click="backToTypeStep">
                  <svg class="ic" viewBox="0 0 24 24" aria-hidden="true"><path d="M19 12H5M10.5 6.5 5 12l5.5 5.5" /></svg>
                </button>
                <span class="lbl" :class="TYPE_META[createType].tone">{{ TYPE_META[createType].label }}</span>
              </div>
              <button type="button" class="iicon-btn" aria-label="关闭" @click="closeCreateModal">
                <svg class="ic" viewBox="0 0 24 24" aria-hidden="true"><path d="M6.5 6.5 17.5 17.5M17.5 6.5 6.5 17.5" /></svg>
              </button>
            </div>

            <label class="ifield">
              <span>工单标题</span>
              <input ref="createTitleInputRef" v-model="createTitle" class="iinput" required maxlength="160" :disabled="busy" />
            </label>

            <label class="ifield">
              <span>为什么要开这个工单</span>
              <textarea v-model="createRationale" class="itextarea" rows="2" maxlength="1000" :disabled="busy" />
            </label>

            <label class="ifield">
              <span>详细说明</span>
              <textarea v-model="createBody" class="itextarea" rows="4" maxlength="3000" :disabled="busy" />
            </label>

            <div class="ifield">
              <span>标签</span>
              <div class="lbl-picker" role="group" aria-label="选择标签">
                <button
                  v-for="lbl in ALL_LABELS"
                  :key="lbl.id"
                  type="button"
                  class="lbl-toggle"
                  :aria-pressed="createLabels.includes(lbl.id)"
                  @click="toggleCreateLabel(lbl.id)"
                >
                  {{ lbl.id }}
                </button>
              </div>
            </div>

            <p v-if="structured === false" class="inline-alert">当前为旧版 Core，类型和标签仅在本次会话显示，正文与动机会保存。</p>
            <p v-if="formError" class="inline-alert" role="alert">{{ formError }}</p>

            <div class="dlg-foot">
              <button type="button" class="ibtn ibtn-ghost" :disabled="busy" @click="closeCreateModal">取消</button>
              <button type="submit" class="ibtn ibtn-create" :disabled="busy || structured === null || !createTitle.trim()">
                <svg class="ic" viewBox="0 0 24 24" aria-hidden="true"><path d="M12 5v14M5 12h14" /></svg>
                <span>{{ busy ? '创建中…' : '创建工单' }}</span>
              </button>
            </div>
          </form>
        </div>
      </dialog>
    </Teleport>
  </section>
</template>

<style scoped>
.inbox-root {
  --st-open: #1a7f37;
  --st-open-bg: rgba(26, 127, 55, .10);
  --st-closed: #8250df;
  --st-closed-bg: rgba(130, 80, 223, .10);
  --lbl-bug-bg: #f2d7d9;
  --lbl-bug-fg: #7a2026;
  --lbl-feat-bg: #d9e6fb;
  --lbl-feat-fg: #1d4b91;
  --lbl-impr-bg: #dcf1e3;
  --lbl-impr-fg: #176135;
  --lbl-warn-bg: #f6e6c8;
  --lbl-warn-fg: #7d4e08;
  --lbl-gray-bg: #e1e3e8;
  --lbl-gray-fg: #2f343d;
  --pane-bg: var(--surface-2);

  height: 100%;
  min-height: 0;
  width: 100%;
  color: var(--text);
  container-type: inline-size;
}
:global([data-mode="dark"]) .inbox-root {
  --st-open: #3fb950;
  --st-open-bg: rgba(63, 185, 80, .14);
  --st-closed: #a371f7;
  --st-closed-bg: rgba(163, 113, 247, .15);
  --lbl-bug-bg: rgba(248, 81, 73, .18);
  --lbl-bug-fg: #ff938a;
  --lbl-feat-bg: rgba(88, 166, 255, .18);
  --lbl-feat-fg: #8bc4ff;
  --lbl-impr-bg: rgba(63, 185, 80, .16);
  --lbl-impr-fg: #7ee787;
  --lbl-warn-bg: rgba(210, 153, 34, .18);
  --lbl-warn-fg: #f2cc60;
  --lbl-gray-bg: rgba(177, 186, 196, .16);
  --lbl-gray-fg: #c9d1d9;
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
.num { font-variant-numeric: tabular-nums; }
.faint { color: var(--text-3); }

@keyframes spinOnce { from { rotate: 0deg; } to { rotate: 360deg; } }
@keyframes openPulse { 0%, 100% { transform: scale(1); opacity: 1; } 50% { transform: scale(1.26); opacity: .72; } }
@keyframes drawPath { from { stroke-dashoffset: 24; } to { stroke-dashoffset: 0; } }
@keyframes popSpring { 0% { transform: scale(.86); opacity: .5; } 65% { transform: scale(1.06); opacity: 1; } 100% { transform: scale(1); opacity: 1; } }
@keyframes fadeUp { from { opacity: 0; translate: 0 6px; } to { opacity: 1; translate: 0 0; } }
@keyframes menuIn { from { opacity: 0; transform: translateY(-4px) scale(.96); } to { opacity: 1; transform: translateY(0) scale(1); } }
@keyframes barGrow { from { transform: scaleY(.25); opacity: .3; } to { transform: scaleY(1); opacity: 1; } }
@keyframes cardFlash { 0% { box-shadow: 0 0 0 2px var(--accent-line); } 100% { box-shadow: none; } }
@keyframes slideStepIn { from { opacity: 0; translate: 14px 0; } to { opacity: 1; translate: 0 0; } }
@keyframes slideStepBack { from { opacity: 0; translate: -14px 0; } to { opacity: 1; translate: 0 0; } }
@keyframes bugWiggle { 0%, 100% { rotate: 0deg; } 25% { rotate: -10deg; } 75% { rotate: 10deg; } }
@keyframes sparkTwinkle { 0%, 100% { transform: scale(1) rotate(0deg); } 50% { transform: scale(1.16) rotate(18deg); } }

.st-ic { width: 16px; height: 16px; flex: none; overflow: visible; }
.st-ic.open { color: var(--st-open); }
.st-ic.open .ic-core { transform-origin: 8px 8px; animation: openPulse 2.8s ease-in-out infinite; }
.st-ic.closed { color: var(--st-closed); }
.st-ic.closed .ic-check { stroke-dasharray: 24; stroke-dashoffset: 0; }
.animate-draw .ic-check,
.animate-draw .draw-stroke { stroke-dasharray: 24; animation: drawPath 340ms var(--ease-out) both; }
.animate-pop { animation: popSpring 300ms var(--ease-spring) both; }
.is-spinning .ic { animation: spinOnce 480ms var(--ease-out); }

/* 门禁 / 空态 */
.inbox-gate {
  height: 100%;
  display: grid;
  place-items: center;
  padding: 24px;
}
.inbox-empty-card {
  max-width: 420px;
  padding: 24px;
  border-radius: var(--r-lg);
  display: grid;
  gap: 10px;
  justify-items: start;
}
.inbox-empty-card h2, .inbox-empty-card p { margin: 0; }
.inbox-empty-card p { color: var(--text-2); font-size: calc(13px * var(--fs)); line-height: 1.6; }

/* 按钮 */
.ibtn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 5px;
  height: 30px;
  padding: 0 11px;
  border-radius: var(--r-sm);
  font-size: calc(12.5px * var(--fs));
  font-weight: 560;
  white-space: nowrap;
  cursor: pointer;
  transition: background-color var(--dur-1), color var(--dur-1), box-shadow var(--dur-1), transform var(--dur-1);
}
.ibtn:active:not(:disabled) { transform: scale(.97); }
.ibtn:disabled { opacity: .45; cursor: not-allowed; }
.ibtn-xs { height: 26px; padding: 0 9px; font-size: calc(12px * var(--fs)); }
.ibtn-create { background: var(--st-open); color: #fff; }
.ibtn-create:hover:not(:disabled) { filter: brightness(1.06); }
.ibtn-create .ic { transition: rotate 220ms var(--ease-spring); }
.ibtn-create:hover .ic { rotate: 90deg; }
.ibtn-ghost { background: var(--solid); color: var(--text); box-shadow: inset 0 0 0 1px var(--line-strong); }
.ibtn-ghost:hover:not(:disabled) { background: var(--surface-2); }
.ibtn-subtle { color: var(--text-2); }
.ibtn-subtle:hover:not(:disabled) { background: var(--surface-3); color: var(--text); }

.iicon-btn {
  position: relative;
  width: 28px;
  height: 28px;
  border-radius: var(--r-sm);
  display: inline-grid;
  place-items: center;
  color: var(--text-2);
  cursor: pointer;
  transition: background-color var(--dur-1), color var(--dur-1), transform var(--dur-1);
}
.iicon-btn:hover { background: var(--surface-3); color: var(--text); }
.iicon-btn:active { transform: scale(.93); }

/* 悬停文字提示 */
.state-icon-btn::after,
.iicon-btn[data-tip]::after {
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
  z-index: 40;
  box-shadow: var(--shadow-2);
  transition: opacity 150ms var(--ease-out), transform 180ms var(--ease-spring);
}
.state-icon-btn:hover::after,
.state-icon-btn:focus-visible::after,
.iicon-btn[data-tip]:hover::after,
.iicon-btn[data-tip]:focus-visible::after {
  opacity: 1;
  transform: translateX(-50%) translateY(0);
}

.lbl {
  display: inline-flex;
  align-items: center;
  height: 20px;
  padding: 0 8px;
  border-radius: var(--r-pill);
  font-size: calc(11px * var(--fs));
  font-weight: 580;
  line-height: 1;
  white-space: nowrap;
  background: var(--lbl-gray-bg);
  color: var(--lbl-gray-fg);
}
.lbl.bug { background: var(--lbl-bug-bg); color: var(--lbl-bug-fg); }
.lbl.feature { background: var(--lbl-feat-bg); color: var(--lbl-feat-fg); }
.lbl.improvement { background: var(--lbl-impr-bg); color: var(--lbl-impr-fg); }
.lbl.warn { background: var(--lbl-warn-bg); color: var(--lbl-warn-fg); }

.state-pill {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 24px;
  padding: 0 10px;
  border-radius: var(--r-pill);
  font-size: calc(12px * var(--fs));
  font-weight: 600;
  white-space: nowrap;
}
.state-pill.open { background: var(--st-open-bg); color: var(--st-open); }
.state-pill.closed { background: var(--st-closed-bg); color: var(--st-closed); }

/* 主双栏 */
.inbox-shell {
  display: grid;
  grid-template-columns: 396px minmax(0, 1fr);
  height: 100%;
  min-height: 0;
}
@container (max-width: 780px) {
  .inbox-shell { grid-template-columns: minmax(0, 1fr); }
  .inbox-shell.mobile-detail .col-list { display: none; }
  .inbox-shell:not(.mobile-detail) .col-detail { display: none; }
}

/* 左栏 */
.col-list {
  display: grid;
  grid-template-rows: auto auto minmax(0, 1fr);
  min-height: 0;
  border-right: 1px solid var(--line);
  background: var(--pane-bg);
  backdrop-filter: var(--material-filter);
}
.list-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 10px 14px;
  border-bottom: 1px solid var(--line);
  background: var(--surface-2);
  position: relative;
  z-index: 15;
}
.toolbar-right { display: inline-flex; align-items: center; gap: 6px; }

.state-icons { display: inline-flex; align-items: center; gap: 4px; }
.state-icon-btn {
  position: relative;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 4px;
  height: 30px;
  min-width: 34px;
  padding: 0 7px;
  border-radius: var(--r-sm);
  color: var(--text-2);
  cursor: pointer;
  transition: background-color var(--dur-1), box-shadow var(--dur-2), transform var(--dur-1);
}
.state-icon-btn:hover { background: var(--surface-3); }
.state-icon-btn:active { transform: scale(.94); }
.state-icon-btn[aria-pressed="true"] { background: var(--solid); box-shadow: var(--shadow-1); }
.state-icon-btn .mini-cnt { font-size: calc(10.5px * var(--fs)); font-weight: 650; color: var(--text-3); line-height: 1; }
.state-icon-btn[aria-pressed="true"] .mini-cnt { color: var(--text); }

.filter-strip {
  padding: 8px 14px;
  border-bottom: 1px solid var(--line);
  display: grid;
  gap: 7px;
  background: var(--pane-bg);
}
.search-box { position: relative; display: flex; align-items: center; }
.search-box .ic {
  position: absolute;
  left: 9px;
  color: var(--text-3);
  width: 14px;
  height: 14px;
  pointer-events: none;
  transition: color var(--dur-1);
}
.search-box:focus-within .ic { color: var(--accent); }
.search-box input {
  width: 100%;
  height: 30px;
  padding: 0 10px 0 30px;
  border-radius: var(--r-sm);
  background: var(--solid);
  border: 1px solid var(--line-strong);
  font-size: calc(12.5px * var(--fs));
  color: var(--text);
  outline: none;
}
.search-box input:focus { border-color: var(--accent); box-shadow: 0 0 0 3px var(--accent-soft); }

.label-filters { display: flex; align-items: center; gap: 5px; flex-wrap: wrap; }
.lf-btn {
  height: 22px;
  padding: 0 8px;
  border-radius: 999px;
  font-size: calc(11px * var(--fs));
  font-weight: 550;
  color: var(--text-2);
  background: var(--surface-3);
  white-space: nowrap;
  cursor: pointer;
  transition: background-color var(--dur-1), color var(--dur-1), transform var(--dur-1);
}
.lf-btn:hover { color: var(--text); }
.lf-btn:active { transform: scale(.94); }
.lf-btn[aria-pressed="true"] { background: var(--text); color: var(--inv); }

.list-scroll { overflow: auto; min-height: 0; padding-bottom: 16px; }
.gh-list { list-style: none; margin: 0; padding: 0; }
.list-empty, .list-loading-more {
  margin: 0;
  padding: 28px 16px;
  text-align: center;
  color: var(--text-3);
  font-size: calc(12.5px * var(--fs));
}
.inline-alert {
  margin: 12px 14px;
  padding: 10px 12px;
  border-radius: var(--r-sm);
  background: var(--danger-soft);
  color: var(--danger);
  font-size: calc(12.5px * var(--fs));
}

.gh-row {
  position: relative;
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  align-items: start;
  gap: 4px;
  border-bottom: 1px solid var(--line);
  transition: background-color var(--dur-1);
}
.gh-row:hover { background: var(--surface-3); }
.gh-row.is-selected { background: var(--solid); }
.gh-row.is-selected::before {
  content: "";
  position: absolute;
  left: 0;
  top: 0;
  bottom: 0;
  width: 3px;
  background: var(--accent);
  transform-origin: center;
  animation: barGrow 200ms var(--ease-out) both;
}
.gh-row.menu-open { z-index: 30; background: var(--surface-3); }

.gh-row-main {
  width: 100%;
  text-align: left;
  text-decoration: none;
  color: inherit;
  padding: 12px 4px 12px 14px;
  display: grid;
  grid-template-columns: 18px minmax(0, 1fr);
  gap: 10px;
  height: 112px;
  align-content: start;
}
.gh-row-ic { padding-top: 2px; }
.gh-row-body {
  display: grid;
  grid-template-rows: 39px 20px 18px;
  gap: 6px;
  min-width: 0;
  align-items: start;
}
.gh-row-title-text {
  font-size: calc(13.5px * var(--fs));
  font-weight: 600;
  color: var(--text);
  line-height: 1.44;
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
  overflow-wrap: anywhere;
}
.gh-row-labels {
  display: flex;
  align-items: center;
  gap: 5px;
  overflow: hidden;
  height: 20px;
}
.gh-row-meta {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: nowrap;
  font-size: calc(11.5px * var(--fs));
  color: var(--text-3);
  height: 18px;
  overflow: hidden;
}
.gh-row-meta .meta-author { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.gh-row-meta .mini-stat { margin-left: auto; flex: none; }

.gh-row-more-wrap { position: relative; padding: 10px 8px 0 0; }
.gh-more-btn {
  width: 26px;
  height: 26px;
  border-radius: 6px;
  display: grid;
  place-items: center;
  color: var(--text-3);
  opacity: .55;
  cursor: pointer;
  transition: opacity var(--dur-1), background-color var(--dur-1), color var(--dur-1);
}
.gh-row:hover .gh-more-btn,
.gh-row.is-selected .gh-more-btn,
.gh-row.menu-open .gh-more-btn,
.gh-more-btn:focus-visible { opacity: 1; }
.gh-more-btn:hover,
.gh-row.menu-open .gh-more-btn { background: var(--surface-3); color: var(--text); }

.row-menu {
  position: absolute;
  right: 8px;
  top: calc(100% + 2px);
  width: 162px;
  padding: 5px;
  border-radius: var(--r-md);
  background: var(--solid);
  box-shadow: var(--shadow-2);
  z-index: 40;
  display: grid;
  gap: 2px;
  transform-origin: top right;
  animation: menuIn 160ms var(--ease-spring) both;
}
.row-menu button {
  width: 100%;
  display: flex;
  align-items: center;
  gap: 8px;
  height: 31px;
  padding: 0 9px;
  border-radius: 6px;
  font-size: calc(12.5px * var(--fs));
  font-weight: 540;
  color: var(--text);
  text-align: left;
  cursor: pointer;
}
.row-menu button:hover { background: var(--surface-2); }
.row-menu button.accent { color: var(--accent); }
.row-menu button.accent:hover { background: var(--accent-soft); }
.row-menu button.accent .ic { transition: translate 180ms var(--ease-spring); }
.row-menu button.accent:hover .ic { translate: 2px -2px; }
.row-menu .m-sep { height: 1px; background: var(--line); margin: 3px 4px; }

/* 右栏 */
.col-detail {
  display: grid;
  grid-template-rows: minmax(0, 1fr);
  min-height: 0;
  background: var(--solid);
  backdrop-filter: var(--material-filter);
}
.mobile-back-bar {
  display: none;
  align-items: center;
  gap: 8px;
  padding: 8px 14px;
  border-bottom: 1px solid var(--line);
  background: var(--surface-2);
}
@container (max-width: 780px) {
  .col-detail { grid-template-rows: auto minmax(0, 1fr); }
  .mobile-back-bar { display: flex; }
}

.detail-scroll { overflow: auto; min-height: 0; padding: 26px 28px 36px; }
.detail-empty {
  height: 100%;
  min-height: 240px;
  display: grid;
  place-items: center;
  color: var(--text-3);
  font-size: calc(13px * var(--fs));
}
.detail-inner { max-width: 820px; margin: 0 auto; display: grid; gap: 20px; }
.detail-inner.enter { animation: fadeUp 220ms var(--ease-out) both; }

.issue-hero { display: grid; gap: 10px; padding-bottom: 16px; border-bottom: 1px solid var(--line); }
.issue-hero h2 {
  margin: 0;
  font-size: calc(21px * var(--fs));
  font-weight: 680;
  letter-spacing: -.015em;
  line-height: 1.32;
  overflow-wrap: anywhere;
}
.issue-hero .issue-num { font-weight: 420; color: var(--text-3); margin-left: 6px; font-size: .78em; }
.issue-hero-meta {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  font-size: calc(12.5px * var(--fs));
  color: var(--text-2);
}

.op-card {
  border: 1px solid var(--line-strong);
  border-radius: var(--r-md);
  overflow: hidden;
  background: var(--solid);
}
.op-card-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
  padding: 9px 14px;
  background: var(--surface-2);
  border-bottom: 1px solid var(--line);
  font-size: calc(12px * var(--fs));
  color: var(--text-2);
}
.op-author { display: inline-flex; align-items: center; gap: 8px; }
.op-author strong { color: var(--text); font-weight: 620; }
.op-avatar {
  width: 22px;
  height: 22px;
  border-radius: 50%;
  display: inline-grid;
  place-items: center;
  font-size: calc(11px * var(--fs));
  font-weight: 700;
  background: var(--accent-soft);
  color: var(--accent);
  flex: none;
}
.permalink-chip {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 24px;
  padding: 0 8px;
  border-radius: 6px;
  color: var(--text-3);
  font-family: var(--font-mono);
  font-size: calc(11.5px * var(--fs));
  cursor: pointer;
  transition: background-color var(--dur-1), color var(--dur-1);
}
.permalink-chip:hover { background: var(--surface-3); color: var(--text); }
.permalink-chip.copied { color: var(--st-open); background: var(--st-open-bg); }
.permalink-chip .ic { width: 13px; height: 13px; }

.op-body { padding: 16px 18px; display: grid; gap: 16px; }
.why-box {
  padding: 12px 14px;
  border-radius: var(--r-sm);
  background: var(--surface-2);
  border-left: 3px solid var(--accent);
  display: grid;
  gap: 5px;
}
.why-box.bug { border-left-color: var(--lbl-bug-fg); }
.why-title { font-size: calc(11.5px * var(--fs)); font-weight: 680; color: var(--text-2); letter-spacing: .02em; }
.why-box p { margin: 0; font-size: calc(13.5px * var(--fs)); line-height: 1.65; color: var(--text); white-space: pre-wrap; overflow-wrap: anywhere; }
.desc-prose { font-size: calc(13.5px * var(--fs)); line-height: 1.72; color: var(--text); white-space: pre-wrap; overflow-wrap: anywhere; }

/* 时间轴 */
.tl-wrap { position: relative; display: grid; gap: 16px; }
.tl-wrap::before { content: ""; position: absolute; left: 23px; top: 0; bottom: 0; width: 2px; background: var(--line); z-index: 0; }
.tl-event {
  position: relative;
  z-index: 1;
  display: flex;
  align-items: flex-start;
  gap: 12px;
  padding: 2px 0 2px 11px;
  font-size: calc(12.5px * var(--fs));
  color: var(--text-2);
}
.tl-badge {
  width: 26px;
  height: 26px;
  border-radius: 50%;
  flex: none;
  display: grid;
  place-items: center;
  background: var(--surface-2);
  color: var(--text-2);
  border: 2px solid var(--solid);
  box-shadow: 0 0 0 1px var(--line);
}
.tl-badge svg { width: 13.5px; height: 13.5px; }
.tl-badge.closed { background: var(--st-closed-bg); color: var(--st-closed); }
.tl-badge.open { background: var(--st-open-bg); color: var(--st-open); }
.tl-event-text { padding-top: 4px; display: flex; align-items: center; gap: 6px; flex-wrap: wrap; line-height: 1.5; }
.tl-event-text b { color: var(--text); font-weight: 600; }

.comment-card {
  position: relative;
  z-index: 1;
  border: 1px solid var(--line-strong);
  border-radius: var(--r-md);
  background: var(--solid);
  overflow: hidden;
}
.comment-card.is-new { animation: fadeUp 260ms var(--ease-out) both, cardFlash 1100ms var(--ease-out) both; }
.comment-card-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 8px 14px;
  background: var(--surface-2);
  border-bottom: 1px solid var(--line);
  font-size: calc(12px * var(--fs));
  color: var(--text-2);
}
.comment-card-body { padding: 13px 16px; font-size: calc(13.5px * var(--fs)); line-height: 1.68; white-space: pre-wrap; overflow-wrap: anywhere; }

/* 底部备注编辑器 */
.composer-box {
  border: 1px solid var(--line-strong);
  border-radius: var(--r-md);
  background: var(--solid);
  overflow: hidden;
  margin-top: 4px;
}
.composer-tabs {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
  padding: 6px 10px 0;
  background: var(--surface-2);
  border-bottom: 1px solid var(--line);
}
.ctab-group { display: flex; gap: 2px; }
.ctab {
  height: 30px;
  padding: 0 12px;
  font-size: calc(12.5px * var(--fs));
  font-weight: 550;
  color: var(--text-2);
  border-radius: 6px 6px 0 0;
  border: 1px solid transparent;
  border-bottom: 0;
  margin-bottom: -1px;
  cursor: pointer;
}
.ctab[aria-pressed="true"] { background: var(--solid); color: var(--text); border-color: var(--line); }
.md-tools { display: flex; align-items: center; gap: 3px; padding-bottom: 5px; }
.md-tools button { width: 26px; height: 24px; border-radius: 5px; color: var(--text-2); display: inline-grid; place-items: center; cursor: pointer; }
.md-tools button:hover { background: var(--surface-3); color: var(--text); }
.md-tools .ic { width: 14px; height: 14px; }
.composer-body { padding: 10px 12px; }
.composer-body textarea {
  width: 100%;
  min-height: 92px;
  resize: vertical;
  border: 1px solid var(--line);
  border-radius: var(--r-sm);
  background: var(--surface-2);
  color: var(--text);
  padding: 9px 11px;
  font-size: calc(13.5px * var(--fs));
  line-height: 1.6;
  outline: none;
  box-sizing: border-box;
}
.composer-body textarea:focus { border-color: var(--accent); box-shadow: 0 0 0 3px var(--accent-soft); background: var(--solid); }
.composer-preview {
  min-height: 92px;
  padding: 10px 12px;
  border-radius: var(--r-sm);
  background: var(--surface-2);
  border: 1px dashed var(--line-strong);
  font-size: calc(13.5px * var(--fs));
  line-height: 1.65;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}
.composer-alert { margin: 8px 0 0; }
.composer-foot {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 8px;
  flex-wrap: wrap;
  padding: 8px 12px 10px;
  border-top: 1px solid var(--line);
  background: var(--surface-2);
}

/* 二步新建弹窗（全局 Teleport） */
.inbox-dlg {
  --st-open: #1a7f37;
  --lbl-bug-bg: #f2d7d9; --lbl-bug-fg: #7a2026;
  --lbl-feat-bg: #d9e6fb; --lbl-feat-fg: #1d4b91;
  --lbl-impr-bg: #dcf1e3; --lbl-impr-fg: #176135;
  width: min(520px, calc(100vw - 24px));
  max-height: min(88dvh, 760px);
  padding: 0;
  border: 0;
  border-radius: var(--r-lg);
  background: var(--solid);
  color: var(--text);
  box-shadow: var(--shadow-pop);
  overflow: auto;
  margin: auto;
}
:global([data-mode="dark"]) .inbox-dlg {
  --st-open: #3fb950;
  --lbl-bug-bg: rgba(248, 81, 73, .18); --lbl-bug-fg: #ff938a;
  --lbl-feat-bg: rgba(88, 166, 255, .18); --lbl-feat-fg: #8bc4ff;
  --lbl-impr-bg: rgba(63, 185, 80, .16); --lbl-impr-fg: #7ee787;
}
.inbox-dlg.is-square {
  width: min(336px, calc(100vw - 24px));
  aspect-ratio: 1 / 1;
  overflow: hidden;
}
.inbox-dlg:modal { overscroll-behavior: contain; }
.inbox-dlg::backdrop {
  background: var(--scrim);
  backdrop-filter: blur(4px);
  overflow: hidden;
  overscroll-behavior: contain;
}
.dlg-inner { padding: 18px 20px 20px; display: grid; gap: 14px; height: 100%; box-sizing: border-box; }
.inbox-dlg.is-square .dlg-inner { padding: 16px; }
.dlg-step-fwd { animation: slideStepIn 220ms var(--ease-out) both; }
.dlg-step-back { animation: slideStepBack 220ms var(--ease-out) both; }

.type-square-wrap { height: 100%; display: grid; grid-template-rows: auto minmax(0, 1fr); gap: 8px; }
.type-square-top { display: flex; justify-content: flex-end; }
.type-grid { display: grid; grid-template-columns: 1fr 1fr; grid-template-rows: 1fr 1fr; gap: 10px; min-height: 0; }
.type-tile {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 11px;
  border-radius: var(--r-md);
  background: var(--surface-2);
  border: 1px solid var(--line-strong);
  padding: 12px;
  text-align: center;
  cursor: pointer;
  transition: background-color var(--dur-1), border-color var(--dur-1), transform 180ms var(--ease-spring), box-shadow var(--dur-1);
}
.type-tile:hover { background: var(--surface-3); border-color: var(--accent-line); transform: translateY(-2px); box-shadow: var(--shadow-1); }
.type-tile:active { transform: scale(.96); }
.type-tile b { font-size: calc(13.5px * var(--fs)); font-weight: 620; color: var(--text); }
.type-opt-ic {
  width: 42px;
  height: 42px;
  border-radius: 12px;
  flex: none;
  display: grid;
  place-items: center;
  background: var(--surface-3);
  color: var(--text-2);
  transition: transform 220ms var(--ease-spring);
}
.type-opt-ic .ic { width: 20px; height: 20px; }
.type-opt-ic.bug { background: var(--lbl-bug-bg); color: var(--lbl-bug-fg); }
.type-opt-ic.feature { background: var(--lbl-feat-bg); color: var(--lbl-feat-fg); }
.type-opt-ic.improvement { background: var(--lbl-impr-bg); color: var(--lbl-impr-fg); }
.type-tile:hover .type-opt-ic { transform: scale(1.08); }
.type-tile:hover .type-opt-ic.bug .ic { animation: bugWiggle 420ms var(--ease-out); }
.type-tile:hover .type-opt-ic.feature .ic { animation: sparkTwinkle 520ms var(--ease-out); }

.dlg-form { display: grid; gap: 13px; }
.dlg-head { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
.dlg-head-left { display: inline-flex; align-items: center; gap: 8px; }
.ifield { display: grid; gap: 5px; }
.ifield > span { font-size: calc(12px * var(--fs)); font-weight: 620; color: var(--text-2); }
.iinput, .itextarea {
  width: 100%;
  box-sizing: border-box;
  border-radius: var(--r-sm);
  background: var(--surface-2);
  color: var(--text);
  border: 1px solid var(--line-strong);
  padding: 8px 10px;
  outline: none;
  font: inherit;
}
.iinput { height: 35px; }
.itextarea { resize: vertical; line-height: 1.58; }
.iinput:focus, .itextarea:focus { border-color: var(--accent); box-shadow: 0 0 0 3px var(--accent-soft); background: var(--solid); }

.lbl-picker { display: flex; flex-wrap: wrap; gap: 6px; }
.lbl-toggle {
  height: 24px;
  padding: 0 10px;
  border-radius: 999px;
  font-size: calc(11.5px * var(--fs));
  font-weight: 560;
  border: 1px solid var(--line-strong);
  color: var(--text-2);
  background: var(--surface-2);
  cursor: pointer;
}
.lbl-toggle[aria-pressed="true"] { border-color: var(--accent); background: var(--accent-soft); color: var(--accent); }
.dlg-foot { display: flex; align-items: center; justify-content: flex-end; gap: 8px; padding-top: 10px; border-top: 1px solid var(--line); }

@media (prefers-reduced-motion: reduce) {
  *, *::before, *::after { animation-duration: .01ms !important; animation-iteration-count: 1 !important; transition-duration: .01ms !important; }
}
</style>
