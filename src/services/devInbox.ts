import { apiRequest } from '../api/client'
import type { DevWorkspaceCore } from './devWorkspaces'
import type { DevTicketType } from './devHandoff'

const base = '/api/v1/fleet/dev/inbox/tickets'
export type TicketStatus = 'pending' | 'active' | 'resolved'
export type EventKind = 'note' | 'resolve' | 'reopen' | 'start' | 'defer'
export type TicketSearch = { type?: DevTicketType; label?: string; q?: string }
export type TicketFields = {type: DevTicketType; labels: string[]; rationale: string}
export type TicketLink = {
  workspaceId: string; workspaceName: string; generation: number; actionNodeId: string
  runId: string; taskId: string; title: string; state: string
  attempts: Array<{dispatchId: string; checkoutId: string | null; attempt: number; state: string;
    startedAt: string | null; receiptReceived: boolean; headSha: string | null}>
}
type Attribution = { authorKind?: 'user' | 'agent'; authorName?: string }
export type Summary = Attribution & { id: string; title: string; source: string; status: TicketStatus; revision: number; createdAt: string; type?: DevTicketType; labels?: string[]; number?: number; commentCount?: number; updatedAt?: string }
export type Ticket = Summary & { description: string; rationale?: string | null; linkedRuns?: TicketLink[] }
export type TicketEvent = Attribution & { id: string; ticketId: string; kind: EventKind | 'set_labels'; note: string | null; previousLabels?: string[] | null; labels?: string[] | null; revision: number; status: TicketStatus; createdAt: string }

function get<T>(core: DevWorkspaceCore, path: string, signal: AbortSignal) {
  return apiRequest<T>(base + path, { signal, cache: 'no-store' }, core.token, core.origin)
}
function post<T>(core: DevWorkspaceCore, path: string, body: object, signal: AbortSignal) {
  return apiRequest<T>(base + path, { method: 'POST', body: JSON.stringify(body), signal }, core.token, core.origin)
}
export function listTickets(c: DevWorkspaceCore, filter: TicketStatus, cursor: string | null, signal: AbortSignal, search: TicketSearch = {}) {
  const q = new URLSearchParams({ status: filter })
  if (cursor) q.set('cursor', cursor)
  for (const [k, v] of Object.entries(search)) if (v) q.set(k, v)
  return get<{ items: Summary[]; nextCursor: string | null; counts?: Record<TicketStatus, number> }>(c, '?' + q, signal)
}
export const readTicket = (c: DevWorkspaceCore, id: string, signal: AbortSignal) =>
  get<Ticket>(c, '/' + encodeURIComponent(id), signal)
export const readEvents = (c: DevWorkspaceCore, id: string, before: number | null, signal: AbortSignal) =>
  get<{ items: TicketEvent[]; nextBefore: number | null }>(c, '/' + encodeURIComponent(id) + '/events' + (before ? '?before=' + before : ''), signal)
export const createTicket = (c: DevWorkspaceCore, key: string, title: string, description: string, signal: AbortSignal, fields?: TicketFields) =>
  post<Ticket>(c, '', { requestKey: key, title, description, ...fields }, signal)
export const changeTicket = (c: DevWorkspaceCore, t: Ticket, key: string, kind: EventKind, note: string, signal: AbortSignal) =>
  post<TicketEvent>(c, '/' + encodeURIComponent(t.id) + '/events', {
    requestKey: key, kind, expectedRevision: t.revision, ...(kind === 'note' ? { note } : {}),
  }, signal)

export function ticketLocation() {
  const raw = new URLSearchParams(window.location.search).get('ticket')
  return raw && /^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i.test(raw) ? raw.toLowerCase() : ''
}
export function ticketHref(id: string) { return '/dev-inbox?ticket=' + encodeURIComponent(id) }

export function newKey() {
  const bytes = crypto.getRandomValues(new Uint8Array(16))
  bytes[6] = (bytes[6] & 0x0f) | 0x40
  bytes[8] = (bytes[8] & 0x3f) | 0x80
  const s = [...bytes].map(x => x.toString(16).padStart(2, '0')).join('')
  return [s.slice(0, 8), s.slice(8, 12), s.slice(12, 16), s.slice(16, 20), s.slice(20)].join('-')
}
