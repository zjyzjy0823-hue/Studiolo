<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { ApiError } from '../api/client'
import FleetCoreSignIn from '../components/chat/FleetCoreSignIn.vue'
import { useFleetStore } from '../stores/fleet'
import { changeTicket, createTicket, listTickets, newKey, readEvents, readTicket, ticketHref, ticketLocation,
  type EventKind, type Summary, type Ticket, type TicketEvent, type TicketStatus } from '../services/devInbox'

defineProps<{ mobile?: boolean }>()
const emit = defineEmits<{ navigate: [page: string]; back: [] }>()
const fleet = useFleetStore()
const core = computed(() => fleet.coreWorkspaceRoute)
const filter = ref<TicketStatus>('pending')
const rows = ref<Summary[]>([])
const cursor = ref<string | null>(null)
const selected = ref(ticketLocation())
const detail = ref<Ticket | null>(null)
const events = ref<TicketEvent[]>([])
const before = ref<number | null>(null)
const title = ref(''), body = ref(''), note = ref('')
const listError = ref(''), detailError = ref(''), formError = ref(''), actionError = ref('')
const blocked = ref(false), loading = ref(false), detailLoading = ref(false), busy = ref(false)
let listRead: AbortController | undefined, detailRead: AbortController | undefined, write: AbortController | undefined
let pending: { signature: string; key: string } | null = null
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
async function loadList(after: string | null = null) {
  listRead?.abort()
  const c = core.value, state = filter.value
  if (!c) return
  const req = listRead = new AbortController()
  loading.value = true; listError.value = ''; blocked.value = false
  if (!after) { rows.value = []; cursor.value = null }
  try {
    const p = await listTickets(c, state, after, req.signal)
    if (req.signal.aborted) return
    rows.value = after ? [...rows.value, ...p.items] : p.items; cursor.value = p.nextCursor
  } catch (e) {
    if (!req.signal.aborted) {
      blocked.value = e instanceof ApiError && e.status === 404
      listError.value = failure(e, '当前 Core 尚未开放开发工单。')
    }
  } finally { if (!req.signal.aborted) loading.value = false }
}
async function loadDetail(older = false) {
  detailRead?.abort()
  const c = core.value, id = selected.value
  const req = detailRead = new AbortController()
  detailError.value = ''
  if (!older) { detail.value = null; events.value = []; before.value = null }
  if (!c || !id) { detailLoading.value = false; return }
  detailLoading.value = true
  try {
    const ticket = older ? detail.value : await readTicket(c, id, req.signal)
    const p = await readEvents(c, id, older ? before.value : null, req.signal)
    if (req.signal.aborted || !ticket) return
    detail.value = ticket
    events.value = older ? [...events.value, ...p.items] : p.items; before.value = p.nextBefore
  } catch (e) { if (!req.signal.aborted) detailError.value = failure(e) }
  finally { if (!req.signal.aborted) detailLoading.value = false }
}
function select(id: string) {
  window.history.replaceState(window.history.state, '', ticketHref(id))
  selected.value = id
}
function locationChanged() { selected.value = ticketLocation() }
async function submit() {
  const c = core.value
  if (!c || busy.value || !title.value.trim()) return
  const req = write = new AbortController()
  busy.value = true; formError.value = ''
  try {
    const ticket = await createTicket(c, key('create', title.value.trim(), body.value.trim()), title.value.trim(), body.value.trim(), req.signal)
    if (req.signal.aborted) return
    pending = null; title.value = ''; body.value = ''
    select(ticket.id); filter.value = 'pending'; void loadList()
  } catch (e) { if (!req.signal.aborted) formError.value = failure(e, '当前 Core 尚未开放开发工单。') }
  finally { if (!req.signal.aborted) busy.value = false }
}
async function act(kind: EventKind) {
  const c = core.value, t = detail.value
  if (!c || !t || busy.value || (kind === 'note' && !note.value.trim())) return
  const req = write = new AbortController()
  busy.value = true; actionError.value = ''
  try {
    await changeTicket(c, t, key(t.id, t.revision, kind, kind === 'note' ? note.value.trim() : ''), kind, note.value.trim(), req.signal)
    if (req.signal.aborted) return
    pending = null
    if (selected.value === t.id) { if (kind === 'note') note.value = ''; void loadDetail() }
    void loadList()
  } catch (e) {
    if (!req.signal.aborted && selected.value === t.id) actionError.value = failure(e)
  } finally { if (!req.signal.aborted) busy.value = false }
}
function refresh() { actionError.value = ''; void loadList(); void loadDetail() }
function stop() { listRead?.abort(); detailRead?.abort(); write?.abort() }
watch(core, () => {
  stop(); pending = null; busy.value = false; blocked.value = false
  title.value = ''; body.value = ''; note.value = ''; formError.value = ''; actionError.value = ''
  rows.value = []; cursor.value = null
  refresh()
}, { immediate: true, flush: 'sync' })
watch(filter, () => { void loadList() })
watch(selected, () => { note.value = ''; actionError.value = ''; void loadDetail() }, { flush: 'sync' })
onMounted(() => window.addEventListener('popstate', locationChanged))
onBeforeUnmount(() => { stop(); window.removeEventListener('popstate', locationChanged) })
</script>

<template>
  <section class="inbox">
    <header><button v-if="mobile" class="btn btn-ghost" @click="emit('back')">返回</button>
      <p>开发控制面</p><h1>开发工单</h1><p>先把要做的事记下来。创建工单不会启动 Agent。</p></header>
    <FleetCoreSignIn v-if="!core && fleet.coreSignInUrl" feature="开发工单" />
    <p v-else-if="!core">请先连接 Core。<button class="btn" @click="emit('navigate', 'Settings')">打开设置</button></p>
    <template v-else>
      <div class="tools"><button class="btn" @click="refresh">刷新工单</button>
        <label>队列 <select v-model="filter"><option value="pending">待处理</option><option value="resolved">已处理</option></select></label></div>
      <p v-if="listError" role="alert">{{ listError }}</p>
      <div v-if="!blocked" class="columns">
        <section class="mat card"><h2>工单队列</h2>
          <p v-if="loading">正在读取…</p><p v-else-if="!listError && !rows.length">这个队列没有工单。</p>
          <ul><li v-for="r in rows" :key="r.id"><a :aria-current="r.id === selected ? 'page' : undefined" :href="ticketHref(r.id)" @click.prevent="select(r.id)">{{ r.title }}</a></li></ul>
          <button v-if="cursor" :disabled="loading" class="btn" @click="loadList(cursor)">加载更多工单</button>
          <form @submit.prevent="submit"><h3>新建工单</h3>
            <label>标题<input v-model="title" required maxlength="160" class="input" /></label>
            <label>说明<textarea v-model="body" maxlength="4000" class="input" /></label>
            <p v-if="formError" role="alert">{{ formError }}</p>
            <button class="btn btn-primary" :disabled="busy || !title.trim()">创建工单</button></form>
        </section>
        <section class="mat card"><p v-if="detailError" role="alert">{{ detailError }}</p>
          <p v-if="detailLoading">正在读取记录…</p>
          <template v-if="detail"><h2>{{ detail.title }}</h2><p>Studiolo 自建 · {{ detail.status === 'pending' ? '待处理' : '已处理' }} · 第 {{ detail.revision }} 版</p>
            <p class="prose">{{ detail.description || '没有补充说明。' }}</p>
            <a :href="ticketHref(detail.id)">本工单固定链接</a>
            <div><button class="btn" :disabled="busy || detailLoading" @click="act(detail.status === 'pending' ? 'resolve' : 'reopen')">{{ detail.status === 'pending' ? '标记已处理' : '重新打开' }}</button></div>
            <form @submit.prevent="act('note')"><label>跟进备注<textarea v-model="note" maxlength="4000" class="input" /></label>
              <button class="btn" :disabled="busy || detailLoading || !note.trim()">添加备注</button></form>
            <p v-if="actionError" role="alert">{{ actionError }}</p>
            <h3>工单记录</h3><ul><li v-for="e in events" :key="e.id">#{{ e.revision }} · <span class="prose">{{ e.kind === 'note' ? e.note : e.kind === 'resolve' ? '标记已处理' : '重新打开' }}</span></li></ul>
            <button v-if="before" class="btn" :disabled="detailLoading" @click="loadDetail(true)">读取更早记录</button>
          </template>
          <p v-else-if="!detailLoading && !detailError">选择一张工单，查看详情和跟进记录。</p>
        </section>
      </div>
    </template>
  </section>
</template>
<style scoped>
.inbox { max-width:1050px; padding: clamp(12px,3vw,30px); margin:0 auto; color:var(--text); }
.inbox h1,.inbox h2,.inbox h3,.inbox p { margin:0; overflow-wrap:anywhere; }
.inbox header,.inbox form,.card,.inbox label { display:grid; gap:10px; align-content:start; }
.inbox form { margin-top:14px; } .tools { display:flex; flex-wrap:wrap; gap:12px; margin:18px 0; align-items:center; }
.columns { display:grid; grid-template-columns:minmax(0,1fr) minmax(0,1.4fr); gap:16px; }
.card { padding:18px; min-width:0; } .inbox li,.prose { overflow-wrap:anywhere; white-space:pre-wrap; }
.inbox ul { margin:0; padding-inline-start:1.2em; } a { color:inherit; } a[aria-current] { font-weight:bold; }
.inbox textarea { resize:vertical; min-height:4em; } .inbox [role=alert] { color:var(--danger); }
@media(max-width:700px){ .columns { grid-template-columns:1fr; } }
</style>
