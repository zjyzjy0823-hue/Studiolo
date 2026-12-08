import { ref } from 'vue'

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

export function stageTicketForWorkspace(ticket: Omit<StagedInboxTicket, 'stagedAt'>) {
  stagedInboxTicket.value = {
    ...ticket,
    labels: [...ticket.labels],
    stagedAt: Date.now(),
  }
}

export function clearStagedInboxTicket() {
  stagedInboxTicket.value = null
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
