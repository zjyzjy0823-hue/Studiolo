import { mergeProcessOutcome } from './backgroundTasks.ts'
import type { ChatMessage, ProcessCompletion } from '../types/fleet'
import { buildThreadRenderItems, groupThreadTurns } from './messageSegments.ts'

export function finalProcessEvent(id?: string, status?: string, exitCode?: number): ProcessCompletion | undefined {
  if (!id || (typeof exitCode !== 'number' && !['exited', 'completed', 'done', 'failed', 'error', 'cancelled', 'canceled', 'stopped', 'killed', 'interrupted'].includes(status ?? ''))) return
  return { processId: id, status, exitCode }
}

interface JournalEvent {
  sessionId: string
  participantId: string
  epoch: string
  seq: number
  turnId?: string
  type: string
  payload: { processId?: string; processStatus?: string; exitCode?: number; ok?: boolean; name?: string; callId?: string }
}

export interface JournalPage {
  epoch: string
  events: JournalEvent[]
  hasMore: boolean
  snapshotRequired?: boolean
}

// Keep only boundaries and process identities while paging. Node and gateway
// sequence numbers belong to their own epoch, never to the WebSocket cursor.
export async function orderedProcessCompletions(messages: ChatMessage[], sessionId: string, epoch: string, head: number,
  read: (after: number) => Promise<JournalPage>) {
  const placements = new Map<ChatMessage, ProcessCompletion[]>()
  const outcomes = new Map<ChatMessage, Map<string, ProcessCompletion>>()
  const result = { placements, outcomes }
  type Range = { start: number; end: number }
  const content = new Map<string, Map<string, Range>>()
  const starts = new Map<string, number>()
  const ends = new Map<string, number>()
  const launches = new Map<string, { turn: string; seq: number; call?: string } | null>()
  const exits = new Map<string, { seq: number; event: ProcessCompletion }>()
  let cursor = 0
  while (cursor < head) {
    const page = await read(cursor)
    if (page.snapshotRequired || page.epoch !== epoch || !Array.isArray(page.events) || !page.events.length) return result
    for (const entry of page.events) {
      if (entry.sessionId !== sessionId || entry.epoch !== epoch || !Number.isSafeInteger(entry.seq) || entry.seq !== cursor + 1) return result
      cursor = entry.seq
      if (cursor > head) break
      if (entry.participantId !== 'hermes') continue
      const { turnId, type, payload } = entry
      if (turnId) {
        const field = type.startsWith('message.assistant.') ? 'text' : type.startsWith('thought.') ? 'thought' :
          type.startsWith('tool.call.') && payload.callId ? 'tool:' + payload.callId : undefined
        if (field) {
          const fields = content.get(turnId) ?? new Map<string, Range>()
          const span = fields.get(field)
          if (span) span.end = cursor
          else fields.set(field, { start: cursor, end: cursor })
          content.set(turnId, fields)
        }
      }
      if (turnId && type === 'turn.started') starts.set(turnId, cursor)
      if (turnId && type === 'turn.ended') ends.set(turnId, cursor)
      if (turnId && type === 'tool.call.completed' && payload.ok && payload.name === 'terminal' && payload.processId) {
        const prev = launches.get(payload.processId)
        if (prev === undefined) launches.set(payload.processId, { turn: turnId, seq: cursor, call: payload.callId })
        else if (prev?.turn !== turnId || prev.call !== payload.callId) launches.set(payload.processId, null)
      }
      if (type === 'process.updated') {
        const event = finalProcessEvent(payload.processId, payload.processStatus, payload.exitCode)
        if (event) {
          const first = exits.get(event.processId)
          if (first) first.event = mergeProcessOutcome(first.event, event)
          else exits.set(event.processId, { seq: cursor, event })
        }
      }
    }
    if (cursor < head && !page.hasMore) return result
  }

  for (const row of groupThreadTurns(messages)) {
    const members = row.members ?? [row.msg]
    const ranges = members.map(member => {
      const ids = new Set<string>()
      if (member.runId && starts.has(member.runId)) ids.add(member.runId)
      for (const tool of member.toolCalls ?? []) {
        const launch = tool.processId && launches.get(tool.processId)
        if (launch && launch.call === (tool.callId ?? tool.id)) ids.add(launch.turn)
      }
      if (ids.size !== 1) return undefined
      const [id] = ids
      return { start: starts.get(id), end: ends.get(id), fields: content.get(id) }
    })
    for (const [id, { seq, event }] of exits) {
      const launch = launches.get(id)
      if (!launch || launch.seq >= seq) continue
      const owner = members.find(m => m.toolCalls?.some(tool => tool.name === 'terminal' && tool.processId === id && (tool.callId ?? tool.id) === launch.call))
      if (!owner) continue
      const states = outcomes.get(owner) ?? new Map<string, ProcessCompletion>()
      states.set(id, event)
      outcomes.set(owner, states)
      if (members.some(m => m.causedByProcessId === id)) continue
      const boundary = ranges.findIndex(range => range?.start !== undefined && range.start > seq)
      const at = boundary === -1 ? members.length : boundary
      if (!at || !ranges.slice(at).every(r => r?.start !== undefined && r.start > seq)
        || !ranges.slice(0, at - 1).every(r => r?.end !== undefined && r.end < seq)) continue
      const range = ranges[at - 1]
      const anchor = members[at - 1]
      let placement = event
      if (!range?.end || range.end >= seq) {
        // Inside a turn, compare the actual displayed work/text spans. If a
        // single folded item straddles the event, its interior order is lost.
        if (!range?.fields || range.start === undefined || range.start >= seq) continue
        const items = buildThreadRenderItems(anchor)
        const spans = items.map(item => {
          const keys = item.type === 'text' ? ['text'] : item.type === 'work-log'
            ? item.steps.map(step => step.type === 'tool' ? 'tool:' + step.callId : 'thought') : []
          const fields = keys.map(key => range.fields!.get(key))
          if (!fields.length || fields.some(f => !f)) return undefined
          return { start: Math.min(...fields.map(f => f!.start)), end: Math.max(...fields.map(f => f!.end)) }
        })
        const next = spans.findIndex(span => span && span.start > seq)
        const split = next === -1 ? spans.length : next
        if (!spans.length || !spans.slice(0, split).every(span => span && span.end < seq) ||
          !spans.slice(split).every(span => span && span.start > seq)) continue
        if (next !== -1) placement = { ...event, beforeItem: items[next].id }
        else if (!range.end) continue
      }
      const list = placements.get(anchor) ?? []
      list.push(placement)
      placements.set(anchor, list)
    }
  }
  return result
}

export function applyLiveProcessCompletion(rows: ChatMessage[], event: ProcessCompletion, stream?: string, sequence?: number) {
  const owners = rows.filter(row => row.toolCalls?.some(tool => tool.name === 'terminal' && tool.processId === event.processId))
  if (owners.length !== 1) return rows
  const owner = owners[0]
  const tool = owner.toolCalls!.find(call => call.processId === event.processId)!
  const outcome = mergeProcessOutcome({ processId: event.processId, status: tool.processFinalStatus, exitCode: tool.processExitCode }, event)
  const episode = owner.episodeId ?? owner.runId
  const family = episode ? rows.filter(row => row.role === 'assistant' && (row.episodeId ?? row.runId) === episode) : [owner]
  const last = family.at(-1)
  const anchor = last?.settledStream && last.settledStream.id === stream && sequence !== undefined &&
    last.settledStream.sequence < sequence && !last.streaming && !family.some(row =>
      row.causedByProcessId === event.processId || row.processCompletionsAfter?.some(item => item.processId === event.processId))
    ? last : undefined
  return rows.map(row => {
    if (row !== owner && row !== anchor) return row
    return {
      ...row,
      ...(row === owner ? { toolCalls: row.toolCalls?.map(tool => tool.processId === event.processId
        ? { ...tool, processExitCode: outcome.exitCode, processFinalStatus: outcome.status }
        : tool) } : {}),
      ...(row === anchor ? { processCompletionsAfter: [...(row.processCompletionsAfter ?? []), event] } : {}),
    }
  })
}
