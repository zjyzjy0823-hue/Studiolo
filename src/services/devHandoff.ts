import { ref } from 'vue'
import { sha256 } from '@noble/hashes/sha2.js'
import { bytesToHex } from '@noble/hashes/utils.js'
import { readTicket, ticketHref } from './devInbox'
import type { DevWorkspaceCore } from './devWorkspaces'

export type DevTicketType = 'bug' | 'feature' | 'improvement' | 'other'

export interface DevTicketVisualMeta {
  type?: DevTicketType
  labels?: string[]
  rationale?: string
}

export interface StagedInboxTicket {
  id: string
  title: string
  description: string
  rationale: string
  labels: string[]
  type: DevTicketType
  href: string
  stagedAt: number
}

// 仅在前端暂存从「开发工单」带入「开发工作区」的预填草稿；绝不自动派工或改写工单状态。
export const stagedInboxTicket = ref<StagedInboxTicket | null>(null)

// 本地轻缓存：在后端尚未落库 type/labels 字段前，保留当前会话内新建工单的视觉分类元数据。
const localTicketMeta = new Map<string, DevTicketVisualMeta>()

const handoffKey = 'studiolo:dev-inbox-handoff:v2'
let currentScope = ''
function scopeFor(core: DevWorkspaceCore) {
  // Fingerprint the exact credential, never store it or trust the fingerprint for authorization.
  return bytesToHex(sha256(new TextEncoder().encode(JSON.stringify([core.origin, core.token]))))
}
export function stageTicketForWorkspace(ticket: Omit<StagedInboxTicket, 'stagedAt'>, core?: DevWorkspaceCore | null) {
  currentScope = core ? scopeFor(core) : ''
  try {
    if (currentScope) sessionStorage.setItem(handoffKey, JSON.stringify([currentScope, ticket.id]))
    else sessionStorage.removeItem(handoffKey)
  } catch { /* In-memory handoff still works in the same authorized session. */ }
  stagedInboxTicket.value = {
    ...ticket,
    labels: [...ticket.labels],
    stagedAt: Date.now(),
  }
}

export function clearStagedInboxTicket() {
  stagedInboxTicket.value = null
  currentScope = ''
  try { sessionStorage.removeItem(handoffKey) } catch { /* storage unavailable */ }
}

/** On a refresh restore only an ID, then authorize and read its content again in Core. */
export async function restoreStagedInboxTicket(core: DevWorkspaceCore | null, signal: AbortSignal) {
  if (!core) { stagedInboxTicket.value = null; currentScope = ''; return }
  const scope = scopeFor(core)
  if (currentScope === scope && stagedInboxTicket.value) return
  stagedInboxTicket.value = null
  currentScope = scope
  let id = ''
  try {
    const [saved, ref] = JSON.parse(sessionStorage.getItem(handoffKey) || '[]')
    if (scope === saved && typeof ref === 'string' && /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i.test(ref)) id = ref
  } catch { return }
  if (!id) return
  try {
    const t = await readTicket(core, id, signal) as Awaited<ReturnType<typeof readTicket>> & DevTicketVisualMeta
    if (signal.aborted || currentScope !== scope || t.id !== id) return
    const body = t.rationale == null ? splitTicketDescription(t.description) : { body: t.description, rationale: t.rationale }
    stagedInboxTicket.value = { id, title: t.title, description: body.body, rationale: body.rationale,
      type: t.type ?? 'other', labels: t.labels ?? [], href: ticketHref(id), stagedAt: Date.now() }
  } catch { /* No authorization or unavailable: never display stale private ticket body. */ }
}

export function rememberTicketMeta(ticketId: string, meta: DevTicketVisualMeta) {
  localTicketMeta.set(ticketId, {
    type: meta.type,
    labels: meta.labels ? [...meta.labels] : undefined,
    rationale: meta.rationale,
  })
}

export function readCachedTicketMeta(ticketId: string): DevTicketVisualMeta | undefined {
  return localTicketMeta.get(ticketId)
}

const RATIONALE_HEADING = '### 为什么要开这个工单'
const DETAIL_HEADING = '### 详细说明'

/**
 * 将「为什么要开这个工单」与「详细说明」合成为干净可读的纯文本/Markdown，
 * 以兼容当前后端仅存储单个 `description` 字段的契约。
 */
export function composeTicketDescription(rationale: string, detail: string): string {
  const why = rationale.trim()
  const body = detail.trim()
  if (!why) return body
  if (!body) return `${RATIONALE_HEADING}\n${why}`
  return `${RATIONALE_HEADING}\n${why}\n\n${DETAIL_HEADING}\n${body}`
}

/**
 * 从后端返回的 `description` 中拆分出动机与详细说明；
 * 若为普通工单纯文本，则完整保留为详细说明，不凭空捏造。
 */
export function splitTicketDescription(rawDescription: string): { rationale: string; body: string } {
  const text = (rawDescription || '').replace(/\r\n/g, '\n').trim()
  if (!text) return { rationale: '', body: '' }
  if (!text.startsWith(RATIONALE_HEADING)) {
    return { rationale: '', body: text }
  }
  const rest = text.slice(RATIONALE_HEADING.length).trimStart()
  const detailIdx = rest.indexOf(DETAIL_HEADING)
  if (detailIdx === -1) {
    return { rationale: rest.trim(), body: '' }
  }
  const rationale = rest.slice(0, detailIdx).trim()
  const body = rest.slice(detailIdx + DETAIL_HEADING.length).trim()
  return { rationale, body }
}
