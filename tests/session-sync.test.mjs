import assert from 'node:assert/strict'
import test from 'node:test'
import vue from '@vitejs/plugin-vue'
import { createPinia, disposePinia } from 'pinia'
import { createServer } from 'vite'
import { createSSRApp } from 'vue'
import { renderToString } from 'vue/server-renderer'
import { formatWorkLogDuration, readTurnTestResult } from '../src/services/chatHelpers.ts'
import { mapEpochSnapshotMessage } from '../src/services/epochSnapshot.ts'
import { buildThreadRenderItems } from '../src/services/messageSegments.ts'
import { createSessionSync, fetchOlder, readSyncMode } from '../src/services/sessionSync.ts'

const snapshot = {
  messages: [{ role: 'assistant', text: '回答' }],
  pendingForms: [],
  pendingApprovals: [],
  todos: [],
}
const event = (seq, text = String(seq)) => ({ seq, text })
const opened = (epoch = 'one', lastSeq = 2) => ({ epoch, lastSeq, snapshot })
const page = (events, hasMore = false, epoch = 'one') => ({ epoch, events, hasMore })
const openRequest = sessionKey => ['session.snapshot', { sessionKey }]
const since = (sessionKey, lastSeq, epoch = 'one') => ['session.events.since', { sessionKey, epoch, lastSeq, limit: 500 }]

test('epoch snapshots preserve every tool in the existing work log with client statuses', () => {
  const toolCalls = [
    { callId: 'one', name: 'bash', status: 'completed', durationMs: 1234, input: 'node --test', output: '# pass 2\n# fail 0' },
    { callId: 'two', name: 'write', status: 'error', durationMs: null, output: 'permission denied' },
    { callId: 'three', name: 'read', status: 'failed' },
    { callId: 'four', name: 'bash', status: 'running' },
    { callId: 'five', name: 'search', status: 'queued' },
  ]
  const context = { session: { nodeId: 'node', provider: 'hermes' }, fallbackId: 'history-1', fallbackCreatedAt: 123 }
  const row = { role: 'assistant', text: '回答', turnId: 'turn', durationMs: null, toolCalls }
  for (const parts of [undefined, [{ type: 'tool', callId: 'one' }, { type: 'text', text: row.text }]]) {
    const message = mapEpochSnapshotMessage({ ...row, parts }, context)
    assert.equal(message.epochSnapshot, true)
    assert.equal(message.runId, 'turn')
    assert.equal(Object.hasOwn(message, 'durationMs'), false)
    assert.equal(message.toolCalls.length, toolCalls.length)
    assert.deepEqual(message.toolCalls.map(tool => tool.status), ['success', 'error', 'error', 'running', 'running'])
    assert.equal(message.toolCalls[0].durationMs, 1234)
    assert.equal(message.toolCalls[1].output, 'permission denied')
    assert.equal(Object.hasOwn(message.toolCalls[1], 'durationMs'), false)
    assert.deepEqual(readTurnTestResult(message.toolCalls), { passed: 2, failed: 0, successful: true })
    const steps = buildThreadRenderItems(message).flatMap(item => item.type === 'work-log' ? item.steps : [])
    assert.deepEqual(steps.filter(step => step.type === 'tool').map(step => step.callId), toolCalls.map(tool => tool.callId))
  }
  assert.equal(mapEpochSnapshotMessage({ ...row, durationMs: 1234 }, context).durationMs, 1234)
})

test('Fleet filters empty assistant turns at epoch projection', async t => {
  const server = await createServer({
    configFile: false,
    server: { middlewareMode: true, ws: false, watch: null },
    optimizeDeps: { noDiscovery: true },
  })
  t.after(() => server.close())
  const { useFleetStore, sessionKey } = await server.ssrLoadModule('/src/stores/fleet.ts')
  const previousStorage = Object.getOwnPropertyDescriptor(globalThis, 'localStorage')
  Object.defineProperty(globalThis, 'localStorage', { configurable: true, value: {
    getItem: key => ({ 'studiolo:access-token': 'token', 'studiolo.syncMode': 'epoch' })[key] ?? null,
    removeItem() {},
  } })
  t.after(() => {
    if (previousStorage) Object.defineProperty(globalThis, 'localStorage', previousStorage)
    else delete globalThis.localStorage
  })
  const pinia = createPinia()
  t.after(() => disposePinia(pinia))
  const fleet = useFleetStore(pinia)
  const session = { nodeId: 'node', provider: 'codex', sessionId: 'empty', title: '测试', cwd: '' }
  const key = sessionKey(session.nodeId, session.provider, session.sessionId)
  fleet.sessionsByKey = { [key]: session }
  fleet.wsState = 'online'
  t.mock.method(globalThis, 'fetch', async () => Response.json({ ...opened(), snapshot: {
    lastSeq: 2,
    messages: [
      { role: 'assistant', turnId: 'empty', text: '', toolCalls: [], thought: '' },
      { role: 'assistant', turnId: 'whitespace', text: ' ', parts: [{ type: 'thought', text: '\n ' }] },
    ],
  } }))
  assert.equal(fleet.subscribeSession(key), true)
  await new Promise(resolve => setImmediate(resolve))
  assert.deepEqual(fleet.messagesBySession[key], [])
  assert.equal(fleet.historyStateBySession[key]?.state, 'empty')
})

test('epoch message duration omits missing or nonpositive values and keeps the existing format', () => {
  for (const durationMs of [undefined, null, 0, -1, NaN, Infinity]) {
    assert.equal(formatWorkLogDuration(durationMs), '')
  }
  assert.equal(formatWorkLogDuration(300), '用时 300 毫秒')
  assert.equal(formatWorkLogDuration(1234), '用时 1.2 秒')
  assert.equal(formatWorkLogDuration(60_000), '用时 1 分钟')
  assert.equal(formatWorkLogDuration(62_000), '用时 1 分钟 2 秒')
})

function fixture(responses, mode = 'epoch') {
  const calls = []
  const applied = []
  const appended = []
  const sync = createSessionSync({
    mode,
    async rpc(method, params) {
      calls.push([method, params])
      assert.ok(responses.length, 'unexpected RPC')
      const response = responses.shift()
      if (response instanceof Error) throw response
      return response
    },
    apply: (key, value) => applied.push([key, value]),
    append: (key, events) => appended.push([key, events]),
  })
  return { sync, calls, applied, appended }
}

test('open projects the snapshot and records its cursor', async () => {
  const { sync, calls, applied, appended } = fixture([opened()])
  await sync.open('a')
  assert.deepEqual(calls, [openRequest('a')])
  assert.deepEqual(applied, [['a', snapshot]])
  assert.deepEqual(appended, [])
})

test('resume projects only events above lastSeq in ascending order', async () => {
  const { sync, calls, appended } = fixture([opened(), page([event(5), event(2), event(1), event(3)])])
  await sync.open('a')
  await sync.resume('a')
  assert.deepEqual(calls, [openRequest('a'), since('a', 2)])
  assert.deepEqual(appended, [['a', [event(3), event(5)]]])
})

test('resume reads every page using the last projected sequence', async () => {
  const { sync, calls, appended } = fixture([opened(), page([event(3), event(4)], true), page([event(4), event(6)])])
  await sync.open('a')
  await sync.resume('a')
  assert.deepEqual(calls, [openRequest('a'), since('a', 2), since('a', 4)])
  assert.deepEqual(appended, [['a', [event(3), event(4)]], ['a', [event(6)]]])
})

test('a new epoch replaces the projection and resets the previous sequence', async () => {
  const { sync, calls, applied, appended } = fixture([
    opened('one', 93), page([event(94)], false, 'two'), opened('two', 0), page([event(1)], false, 'two'),
  ])
  await sync.open('a')
  await sync.resume('a')
  await sync.resume('a')
  assert.deepEqual(calls, [openRequest('a'), since('a', 93), openRequest('a'), since('a', 0, 'two')])
  assert.deepEqual(applied, [['a', snapshot], ['a', snapshot]])
  assert.deepEqual(appended, [['a', [event(1)]]])
})

test('an incomplete snapshot rejects with a per-session fallback hint', async () => {
  const { sync, applied, appended } = fixture([{ code: 'replay_incomplete' }, opened(), page([event(3)])])
  await assert.rejects(sync.open('a'), /replay_incomplete.*legacy/)
  await sync.open('b')
  await sync.syncAll()
  assert.deepEqual(applied, [['b', snapshot]])
  assert.deepEqual(appended, [['b', [event(3)]]])
})

test('duplicate events within a page and later requests are dropped', async () => {
  const { sync, calls, appended } = fixture([
    opened(), page([event(3, 'first'), event(3, 'duplicate')]), page([event(3), event(4)]),
  ])
  await sync.open('a')
  await Promise.all([sync.resume('a'), sync.resume('a')])
  assert.deepEqual(calls, [openRequest('a'), since('a', 2), since('a', 3)])
  assert.deepEqual(appended, [['a', [event(3, 'first')]], ['a', [event(4)]]])
})

test('failed RPCs reject and retry from the last successfully applied page', async () => {
  const offline = new Error('network offline')
  const { sync, calls, appended } = fixture([
    opened(), page([event(3)], true), offline, { ok: false, code: 'node_offline' }, page([event(4)]),
  ])
  await sync.open('a')
  await assert.rejects(sync.resume('a'), error => error === offline)
  await assert.rejects(sync.resume('a'), /node_offline/)
  await sync.resume('a')
  assert.deepEqual(calls, [openRequest('a'), since('a', 2), since('a', 3), since('a', 3), since('a', 3)])
  assert.deepEqual(appended, [['a', [event(3)]], ['a', [event(4)]]])
})

test('legacy mode never calls the replay RPCs', async () => {
  const { sync, calls } = fixture([], 'legacy')
  await sync.open('a')
  await sync.resume('a')
  await sync.syncAll()
  assert.deepEqual(calls, [])
})

test('the sync mode defaults to legacy and accepts explicit storage or URL opt-in', t => {
  let stored = 'unknown'
  const url = { search: '' }
  for (const [name, value] of Object.entries({ localStorage: { getItem: () => stored }, location: url })) {
    const descriptor = Object.getOwnPropertyDescriptor(globalThis, name)
    Object.defineProperty(globalThis, name, { configurable: true, value })
    t.after(() => {
      if (descriptor) Object.defineProperty(globalThis, name, descriptor)
      else delete globalThis[name]
    })
  }
  assert.equal(readSyncMode(), 'legacy')
  stored = 'epoch'
  assert.equal(readSyncMode(), 'epoch')
  stored = 'legacy'
  url.search = '?syncMode=epoch'
  assert.equal(readSyncMode(), 'epoch')
})

test('Fleet opts in on its auth frame and falls back for only the incomplete session', async t => {
  const server = await createServer({
    configFile: false,
    plugins: [vue()],
    server: { middlewareMode: true, ws: false, watch: null },
    optimizeDeps: { noDiscovery: true },
  })
  t.after(() => server.close())
  const { useFleetStore, sessionKey } = await server.ssrLoadModule('/src/stores/fleet.ts')
  const { default: WorkLog } = await server.ssrLoadModule('/src/components/chat/WorkLog.vue')
  const pinia = createPinia()
  const requests = []
  const sent = []
  let socket
  class MockSocket {
    static OPEN = 1
    readyState = MockSocket.OPEN
    constructor() { socket = this }
    send(raw) { sent.push(JSON.parse(raw)) }
    close() {}
  }
  t.mock.method(globalThis, 'fetch', async (url, { body }) => {
    const params = JSON.parse(body)
    requests.push([url, params])
    if (params.sessionId === 'incomplete') return Response.json({ code: 'replay_incomplete' })
    return Response.json({ ...opened('one', 0), snapshot: { lastSeq: 0, messages: [{
      ...snapshot.messages[0], durationMs: null,
      toolCalls: [
        { callId: 'one', name: 'bash', status: 'completed', output: 'fixture output', durationMs: null },
        { callId: 'two', name: 'bash', status: 'failed', output: 'fixture error', durationMs: 1234 },
      ],
    }] } })
  })
  for (const [name, value] of Object.entries({
    WebSocket: MockSocket,
    localStorage: {
      getItem: key => ({ 'studiolo:access-token': 'token', 'studiolo.syncMode': 'epoch' })[key] ?? null,
      removeItem() {},
    },
  })) {
    const descriptor = Object.getOwnPropertyDescriptor(globalThis, name)
    Object.defineProperty(globalThis, name, { configurable: true, value })
    t.after(() => {
      if (descriptor) Object.defineProperty(globalThis, name, descriptor)
      else delete globalThis[name]
    })
  }
  const fleet = useFleetStore(pinia)
  t.after(() => { fleet.disconnectSocket(); disposePinia(pinia) })
  const session = sessionId => ({ nodeId: 'node', provider: 'hermes', sessionId, title: '测试', cwd: '' })
  const incomplete = sessionKey('node', 'hermes', 'incomplete')
  const complete = sessionKey('node', 'hermes', 'complete')
  fleet.sessionsByKey = { [incomplete]: session('incomplete'), [complete]: session('complete') }
  fleet.connectSocket()
  socket.onopen()
  assert.deepEqual(sent, [{ type: 'auth', token: 'token', capabilities: ['session.events.v1'] }])
  fleet.handleWsEvent({ type: 'FleetSnapshot', nodes: [] })
  fleet.handleWsEvent({ type: 'Ready', serverCapabilities: ['session.events.v1'] })
  assert.equal(fleet.subscribeSession(incomplete), true)
  assert.equal(fleet.subscribeSession(complete), true)
  await new Promise(resolve => setImmediate(resolve))

  assert.deepEqual(requests, ['incomplete', 'complete'].map(sessionId => [
    '/api/v1/fleet/nodes/node/session/snapshot', { sessionId, provider: 'hermes' },
  ]))
  const [message] = fleet.messagesBySession[complete]
  assert.equal(message.text, '回答')
  assert.equal(message.durationMs, undefined)
  assert.deepEqual(message.toolCalls.map(tool => [tool.status, tool.durationMs]), [['success', undefined], ['error', 1234]])
  const log = buildThreadRenderItems(message).find(item => item.type === 'work-log')
  const renderLog = (durationMs, reveal) => renderToString(createSSRApp(WorkLog, {
    steps: log.steps, epochSnapshot: message.epochSnapshot, durationMs, reveal,
  }).use(pinia))
  const html = await renderLog(message.durationMs)
  assert.equal((html.match(/class="tool-card is-/g) ?? []).length, 2)
  assert.match(html, /工作步骤/)
  assert.doesNotMatch(html, /用时/)
  const renderTransition = syncMode => renderToString(createSSRApp(WorkLog, {
    steps: [{ type: 'thought', text: '有思考', id: 'thought' }], epochSnapshot: false, syncMode,
  }).use(pinia))
  const transition = await renderTransition('epoch')
  assert.match(transition, /工作步骤/)
  assert.doesNotMatch(transition, /用时未记录/)
  assert.match(await renderTransition('legacy'), /用时未记录/)
  const withoutToolDuration = await renderLog(undefined, { stepId: log.steps[0].id })
  assert.match(withoutToolDuration, /fixture output/)
  assert.doesNotMatch(withoutToolDuration, /class="num"/)
  const withDurations = await renderLog(1500, { stepId: log.steps[1].id })
  assert.match(withDurations, /用时 1\.5 秒/)
  assert.match(withDurations, /1\.2s/)
  assert.deepEqual(sent.filter(frame => frame.type === 'session.subscribe'), [])
  const history = sent.find(frame => frame.type === 'session.history')
  assert.equal(history.sessionId, 'incomplete')
  fleet.handleWsEvent({ type: 'SessionHistory', ...session('incomplete'), requestId: history.requestId,
    messages: [{ id: 'legacy', role: 'assistant', text: '旧历史' }] })
  assert.equal(fleet.messagesBySession[incomplete][0].text, '旧历史')
  fleet.subscribeSession(incomplete)
  assert.equal(requests.length, 2)
  assert.equal(sent.filter(frame => frame.type === 'session.history').length, 2)
})

test('fetchOlder calls session.older with aligned params and parses snapshot or flat responses', async () => {
  const calls = []
  const olderMessages = [
    { id: 'm1', role: 'user', text: 'older 1' },
    { id: 'm2', role: 'assistant', text: 'older 2' },
  ]
  const responses = [
    {
      epoch: 'one',
      lastSeq: 120,
      snapshot: { messages: olderMessages, lastSeq: 120 },
      hasMoreBefore: true,
      beforeCursor: 'id:m1',
    },
    {
      messages: [{ id: 'm0', role: 'user', text: 'earliest' }],
      hasMoreBefore: false,
      beforeCursor: null,
    },
    { code: 'invalid_cursor', error: 'Cursor not found' },
  ]
  const rpc = async (method, params) => {
    calls.push([method, params])
    return responses.shift()
  }

  const first = await fetchOlder({ rpc, sessionKey: 'sess-1', beforeCursor: 'id:m3', limit: 60 })
  assert.deepEqual(first, { messages: olderMessages, hasMoreBefore: true, beforeCursor: 'id:m1' })

  const second = await fetchOlder({ rpc, sessionKey: 'sess-1', beforeCursor: 'id:m1' })
  assert.deepEqual(second, {
    messages: [{ id: 'm0', role: 'user', text: 'earliest' }],
    hasMoreBefore: false,
  })
  assert.equal(second.beforeCursor, undefined)

  await assert.rejects(
    fetchOlder({ rpc, sessionKey: 'sess-1', beforeCursor: 'bad' }),
    /invalid_cursor: Cursor not found/,
  )

  assert.deepEqual(calls, [
    ['session.older', { sessionKey: 'sess-1', beforeCursor: 'id:m3', limit: 60 }],
    ['session.older', { sessionKey: 'sess-1', beforeCursor: 'id:m1' }],
    ['session.older', { sessionKey: 'sess-1', beforeCursor: 'bad' }],
  ])
})

async function createFleetOlderFixture(t, { syncMode = 'epoch', withVue = false, onFetch } = {}) {
  const server = await createServer({
    configFile: false,
    ...(withVue ? { plugins: [vue()] } : {}),
    server: { middlewareMode: true, ws: false, watch: null },
    optimizeDeps: { noDiscovery: true },
  })
  t.after(() => server.close())
  const { useFleetStore, sessionKey } = await server.ssrLoadModule('/src/stores/fleet.ts')
  const AgentChatThread = withVue
    ? (await server.ssrLoadModule('/src/components/chat/AgentChatThread.vue')).default
    : null
  const sent = []
  let socket
  class MockSocket {
    static OPEN = 1
    readyState = MockSocket.OPEN
    constructor() { socket = this }
    send(raw) { sent.push(JSON.parse(raw)) }
    close() {}
  }
  const fetchCalls = []
  t.mock.method(globalThis, 'fetch', async (url, init = {}) => {
    const body = typeof init.body === 'string' ? JSON.parse(init.body) : undefined
    fetchCalls.push([url, body])
    if (onFetch) return onFetch(url, body)
    return Response.json({})
  })
  const storeMap = new Map([
    ['studiolo:access-token', 'token'],
    ['studiolo.syncMode', syncMode],
  ])
  for (const [name, value] of Object.entries({
    WebSocket: MockSocket,
    localStorage: {
      getItem: key => (storeMap.has(key) ? storeMap.get(key) : null),
      setItem: (key, val) => { storeMap.set(key, String(val)) },
      removeItem: key => { storeMap.delete(key) },
    },
  })) {
    const descriptor = Object.getOwnPropertyDescriptor(globalThis, name)
    Object.defineProperty(globalThis, name, { configurable: true, value })
    t.after(() => {
      if (descriptor) Object.defineProperty(globalThis, name, descriptor)
      else delete globalThis[name]
    })
  }
  const pinia = createPinia()
  const fleet = useFleetStore(pinia)
  t.after(() => { fleet.disconnectSocket(); disposePinia(pinia) })
  const session = { nodeId: 'node', provider: 'hermes', sessionId: 'sess-older', title: '测试', cwd: '' }
  const key = sessionKey(session.nodeId, session.provider, session.sessionId)
  fleet.sessionsByKey = { [key]: session }
  fleet.connectSocket()
  socket.onopen()
  fleet.handleWsEvent({ type: 'FleetSnapshot', nodes: [] })
  fleet.handleWsEvent({ type: 'Ready', serverCapabilities: ['session.events.v1'] })
  return { fleet, pinia, session, key, sent, fetchCalls, AgentChatThread }
}

const makeRawMessages = (start, count) => Array.from({ length: count }, (_, idx) => {
  const num = start + idx
  return {
    id: `m${num}`,
    role: num % 2 === 1 ? 'user' : 'assistant',
    text: `message-${num}`,
    createdAt: num * 1000,
  }
})

test('epoch mode requestOlderHistory prepends and deduplicates by id in chronological order', async t => {
  const initial20 = makeRawMessages(26, 20) // m26..m45
  const older30With5Overlap = makeRawMessages(1, 30) // m1..m30 (m26..m30 overlap)
  const { fleet, key, fetchCalls } = await createFleetOlderFixture(t, {
    syncMode: 'epoch',
    onFetch: async url => {
      if (url.endsWith('/session/snapshot')) {
        return Response.json({
          ...opened('one', 45),
          snapshot: { lastSeq: 45, messages: initial20 },
          hasMoreBefore: true,
          beforeCursor: 'id:m26',
        })
      }
      if (url.endsWith('/session/older')) {
        return Response.json({
          ...opened('one', 45),
          snapshot: { lastSeq: 45, messages: older30With5Overlap },
          hasMoreBefore: true,
          beforeCursor: 'id:m1',
        })
      }
      throw new Error(`unexpected url: ${url}`)
    },
  })

  assert.equal(fleet.subscribeSession(key), true)
  await new Promise(resolve => setImmediate(resolve))
  assert.equal(fleet.messagesBySession[key].length, 20)
  assert.equal(fleet.historyCursorBySession[key], 'id:m26')

  assert.equal(fleet.requestOlderHistory(key), true)
  await new Promise(resolve => setImmediate(resolve))

  const merged = fleet.messagesBySession[key]
  assert.equal(merged.length, 45)
  assert.deepEqual(merged.map(m => m.id), Array.from({ length: 45 }, (_, i) => `m${i + 1}`))
  assert.equal(fleet.historyCursorBySession[key], 'id:m1')
  assert.deepEqual(fetchCalls.at(-1), [
    '/api/v1/fleet/nodes/node/session/older',
    { sessionId: 'sess-older', provider: 'hermes', beforeCursor: 'id:m26', limit: 60 },
  ])
})

test('epoch mode hides load-older button when hasMoreBefore is false', async t => {
  const { fleet, pinia, key, fetchCalls, AgentChatThread } = await createFleetOlderFixture(t, {
    syncMode: 'epoch',
    withVue: true,
    onFetch: async url => {
      if (url.endsWith('/session/snapshot')) {
        return Response.json({
          ...opened('one', 10),
          snapshot: { lastSeq: 10, messages: makeRawMessages(6, 5) },
          hasMoreBefore: true,
          beforeCursor: 'id:m6',
        })
      }
      if (url.endsWith('/session/older')) {
        return Response.json({
          ...opened('one', 10),
          snapshot: { lastSeq: 10, messages: makeRawMessages(1, 5) },
          hasMoreBefore: false,
          beforeCursor: null,
        })
      }
      throw new Error(`unexpected url: ${url}`)
    },
  })

  assert.equal(fleet.subscribeSession(key), true)
  await new Promise(resolve => setImmediate(resolve))
  assert.equal(fleet.historyCursorBySession[key], 'id:m6')
  const beforeHtml = await renderToString(createSSRApp(AgentChatThread, { mobile: true, sessionKey: key }).use(pinia))
  assert.match(beforeHtml, /加载更早历史消息/)

  assert.equal(fleet.requestOlderHistory(key), true)
  await new Promise(resolve => setImmediate(resolve))
  assert.equal(fleet.historyCursorBySession[key], null)
  assert.equal(fleet.messagesBySession[key].length, 10)
  const afterHtml = await renderToString(createSSRApp(AgentChatThread, { mobile: true, sessionKey: key }).use(pinia))
  assert.doesNotMatch(afterHtml, /加载更早历史消息/)

  const callsBefore = fetchCalls.length
  assert.equal(fleet.requestOlderHistory(key), false)
  assert.equal(fetchCalls.length, callsBefore)
})

test('epoch mode requestOlderHistory failure keeps existing messages intact and reports lastError', async t => {
  const initial20 = makeRawMessages(26, 20)
  const { fleet, key } = await createFleetOlderFixture(t, {
    syncMode: 'epoch',
    onFetch: async url => {
      if (url.endsWith('/session/snapshot')) {
        return Response.json({
          ...opened('one', 45),
          snapshot: { lastSeq: 45, messages: initial20 },
          hasMoreBefore: true,
          beforeCursor: 'id:m26',
        })
      }
      if (url.endsWith('/session/older')) {
        return Response.json({ code: 'invalid_cursor', error: 'Cursor not found' })
      }
      throw new Error(`unexpected url: ${url}`)
    },
  })

  assert.equal(fleet.subscribeSession(key), true)
  await new Promise(resolve => setImmediate(resolve))
  const beforeIds = fleet.messagesBySession[key].map(m => m.id)
  assert.equal(beforeIds.length, 20)

  assert.equal(fleet.requestOlderHistory(key), true)
  await new Promise(resolve => setImmediate(resolve))

  assert.deepEqual(fleet.messagesBySession[key].map(m => m.id), beforeIds)
  assert.match(fleet.lastError ?? '', /invalid_cursor/)
  assert.equal(fleet.pendingHistoryPages[key], undefined)
  assert.equal(fleet.historyCursorBySession[key], 'id:m26')
})

test('legacy mode requestOlderHistory does not call session.older', async t => {
  const { fleet, key, sent, fetchCalls } = await createFleetOlderFixture(t, {
    syncMode: 'legacy',
  })
  fleet.historyCursorBySession[key] = 'legacy-cursor'
  assert.equal(fleet.requestOlderHistory(key), true)
  assert.equal(fetchCalls.length, 0)
  const historyReq = sent.find(frame => frame.type === 'session.history')
  assert.ok(historyReq)
  assert.equal(historyReq.beforeCursor, 'legacy-cursor')
})

test('Hermes snapshot renders interleaved completions inside their original desktop bubbles', async t => {
  const launch = id => ({ id, role: 'assistant', turnId: id, text: id + '_START',
    toolCalls: [{ callId: id + '-terminal', name: 'terminal', status: 'completed', processId: 'proc_' + id, processExitCode: 0 }] })
  const done = id => ({ id: id + '-done', role: 'assistant', turnId: id + '-resume',
    episodeId: id, causedByProcessId: 'proc_' + id, thought: id + '_THOUGHT', text: id + '_DONE', durationMs: 1400 })
  const messages = [
    { id: 'ask-b', role: 'user', text: 'launch B' }, launch('B'),
    { id: 'ask-c', role: 'user', text: 'launch C' }, launch('C'), done('C'), done('B'),
  ]
  const { fleet, key, AgentChatThread, pinia } = await createFleetOlderFixture(t, {
    withVue: true,
    onFetch: async () => Response.json({ ...opened('one', 6), snapshot: { lastSeq: 6, messages } }),
  })
  fleet.subscribeSession(key)
  await new Promise(resolve => setImmediate(resolve))
  assert.equal(fleet.messagesBySession[key].length, 6)
  const html = await renderToString(createSSRApp(AgentChatThread, { sessionKey: key }).use(pinia))
  const bubbles = html.split(/data-msg-id="/).slice(1)
  assert.deepEqual(bubbles.map(block => block.split('"')[0]), ['ask-b', 'B', 'ask-c', 'C'])
  for (const [index, id] of [[1, 'B'], [3, 'C']]) {
    assert.ok(bubbles[index].includes(id + '_START'))
    assert.ok(bubbles[index].includes(id + '_DONE'))
    assert.ok(bubbles[index].includes('后台任务 proc_' + id + ' 已完成（exit 0）'))
    assert.equal((bubbles[index].match(/class="process-notice/g) ?? []).length, 1)
    assert.match(bubbles[index], /class="work-log[ "]/)
    assert.deepEqual(fleet.messagesBySession[key].find(row => row.id === id).toolCalls.map(tool => tool.callId), [id + '-terminal'])
  }
})

test('Hermes desktop chain summarizes four processes and binds each status to its terminal', async t => {
  const stages = ['A', 'B', 'C', 'D']
  const messages = stages.map((id, i) => ({
    role: 'assistant', id, turnId: id, episodeId: 'A', text: 'started ' + id,
    toolCalls: [{ callId: 'terminal-' + id, name: 'terminal', input: { command: 'echo ' + id },
      status: 'completed', processId: 'proc-' + id, processExitCode: i < 3 ? 0 : undefined }],
  }))
  const { fleet, key, AgentChatThread, pinia } = await createFleetOlderFixture(t, {
    withVue: true, onFetch: async () => Response.json({ ...opened('one', 4), snapshot: { lastSeq: 4, messages } }),
  })
  fleet.subscribeSession(key)
  await new Promise(resolve => setImmediate(resolve))
  const render = async (expanded = false) => {
    const app = createSSRApp(AgentChatThread, { sessionKey: key }).use(pinia)
    // Exercise the same toggle handler as opening each native details element.
    if (expanded) app.mixin({ created() {
      if (this.$options.__name === 'WorkLog') this.$.setupState.onToggle({ currentTarget: { open: true } })
    } })
    const html = await renderToString(app)
    assert.equal((html.match(/data-msg-id="/g) ?? []).length, 1)
    return html.split('data-msg-id="A"')[1].split('</article>')[0]
  }
  const headers = html => Array.from(html.matchAll(/<summary class="tool-card-head"[^>]*>(.*?)<\/summary>/gs), match => match[1])
  fleet.processesBySession[key] = [{ id: 'proc-D', command: 'echo D', uptimeSeconds: null, status: 'running' }]
  let html = await render()
  assert.ok(html.includes('1 个后台任务运行中'))
  assert.ok(!html.includes('后台任务已结束（exit'))
  const commands = headers(await render(true))
  assert.equal(commands.length, 4)
  commands.forEach((header, i) => {
    assert.ok(header.includes('echo ' + stages[i]))
    assert.ok(header.includes(i < 3 ? '已完成（exit 0）' : '运行中'))
  })
  fleet.handleWsEvent({ type: 'BackgroundProcessUpdate', nodeId: 'node', provider: 'hermes',
    sessionId: 'sess-older', processId: 'proc-D', processStatus: 'status', exitCode: 0 })
  html = await render()
  assert.equal(html.split('4 个后台任务已完成').length - 1, 1)
  messages[3].toolCalls[0].processExitCode = 0
  fleet.messagesBySession[key] = []
  fleet.subscribeSession(key)
  await new Promise(resolve => setImmediate(resolve))
  assert.ok((await render()).includes('4 个后台任务已完成'))
  const refreshed = fleet.messagesBySession[key].at(-1).toolCalls[0]
  refreshed.processExitCode = 7
  assert.ok((await render()).includes('1 个失败'))
  assert.ok(headers(await render(true))[3].includes('失败（exit 7）'))
  delete refreshed.processExitCode
  fleet.processesBySession[key] = [{ id: 'proc-D', command: 'echo D', uptimeSeconds: null, status: 'cancelled' }]
  assert.ok((await render()).includes('1 个已取消'))
  fleet.processesBySession[key] = [{ id: 'proc-D', command: 'echo D', uptimeSeconds: null, status: 'waiting' }]
  assert.ok((await render()).includes('1 个后台任务等待中'))
  assert.ok(!headers(await render(true))[3].includes('chat-progress-shimmer'))
  refreshed.processId = 'proc-A'
  html = await render(true)
  assert.ok(html.includes('proc-A · 归属未知'))
  assert.ok(!headers(html)[0].includes('已完成（exit 0）'))
  assert.ok(!headers(html)[3].includes('已完成（exit 0）'))
  delete refreshed.processId
  refreshed.backgrounded = true
  html = await render()
  assert.ok(html.includes('归属未知'))
  assert.ok(!html.includes('4 个后台任务已完成'))
  assert.ok(!headers(await render(true))[3].includes('等待中'))
})

test('Hermes desktop places each process completion before its continuation work log', async t => {
  const ids = ['A', 'B', 'C', 'D']
  const messages = ids.map((id, i) => ({ id, turnId: id, role: 'assistant', episodeId: 'A',
    thought: 'thinking ' + id, text: 'started ' + id, toolCalls: [{ callId: 'terminal-' + id,
      name: 'terminal', input: { command: 'echo ' + id }, processId: 'proc_' + id,
      status: 'completed', ...(i < 3 ? { processExitCode: 0 } : {}) }] }))
  const turns = ids.map((turnId, i) => ({ turnId, ...(i ? { causedByProcessId: 'proc_' + ids[i - 1] } : {}) }))
  const { fleet, key, AgentChatThread, pinia } = await createFleetOlderFixture(t, {
    withVue: true, onFetch: async () => Response.json({ ...opened('one', 12), snapshot: { lastSeq: 12, turns, messages } }),
  })
  async function open() {
    fleet.messagesBySession[key] = []
    fleet.subscribeSession(key)
    await new Promise(resolve => setImmediate(resolve))
    const html = await renderToString(createSSRApp(AgentChatThread, { sessionKey: key }).use(pinia))
    assert.equal((html.match(/data-msg-id=/g) ?? []).length, 1)
    return html
  }
  fleet.processesBySession[key] = [{ id: 'proc_D', command: 'echo D', uptimeSeconds: null, status: 'running' }]
  let html = await open()
  assert.equal((html.match(/class="process-notice/g) ?? []).length, 3)
  assert.ok(html.includes('1 个后台任务运行中'))
  messages[3].toolCalls[0].processExitCode = 0
  messages.push({ id: 'end', turnId: 'end', role: 'assistant', episodeId: 'A', thought: 'finished', text: 'chain done' })
  turns.push({ turnId: 'end', causedByProcessId: 'proc_D' })
  html = await open()
  let cursor = 0
  for (const id of ids) {
    const launch = html.indexOf('started ' + id, cursor)
    const notice = html.indexOf('后台任务 echo ' + id + ' 已完成（exit 0）', launch)
    const nextWork = html.indexOf('class="work-log"', launch)
    assert.ok(cursor <= launch && launch < notice && notice < nextWork)
    cursor = nextWork
  }
  assert.equal((html.match(/class="process-notice/g) ?? []).length, 4)
  assert.ok(!html.includes('4 个后台任务已完成'))
  assert.equal(fleet.messagesBySession[key].flatMap(m => m.toolCalls ?? []).length, 4)
  delete turns.at(-1).causedByProcessId
  html = await open()
  assert.equal((html.match(/class="process-notice/g) ?? []).length, 3)
  assert.ok(html.includes('1 个后台任务已完成'))

})

test('persisted Hermes exits without continuation use journal order after refresh, or fall back without evidence', async t => {
  const { execFileSync } = await import('node:child_process')
  const projection = (...args) => JSON.parse(execFileSync(process.platform === 'win32' ? 'python' : 'python3', [
    'tests/hermes-completion-fixture.py', ...args,
  ], { encoding: 'utf8' }))
  let fixture = projection()
  assert.equal(fixture.snapshot.turns.length, 1)
  assert.deepEqual(fixture.snapshot.messages[0].toolCalls.map(tool => tool.processExitCode), [0, 9])
  let retained = true
  const { fleet, key, pinia, AgentChatThread } = await createFleetOlderFixture(t, {
    withVue: true, onFetch: async url => Response.json(url.endsWith('/events/since')
      ? { epoch: fixture.epoch, events: retained ? fixture.events : [], hasMore: false, snapshotRequired: !retained }
      : { epoch: fixture.epoch, lastSeq: fixture.lastSeq, snapshot: fixture.snapshot }),
  })
  async function open() {
    fleet.messagesBySession[key] = []
    fleet.subscribeSession(key)
    await new Promise(resolve => setImmediate(resolve))
    return renderToString(createSSRApp(AgentChatThread, { sessionKey: key }).use(pinia))
  }
  for (let i = 0; i < 2; i++) {
    const html = await open()
    assert.equal((html.match(/class="process-notice/g) ?? []).length, 2)
    const second = html.indexOf('后台任务 echo second 失败（exit 9）')
    assert.ok(second > html.indexOf('STARTED') && second < html.indexOf('后台任务 echo first 已完成（exit 0）'))
  }
  fixture = projection('within')
  const midTurn = await open()
  const cancelled = midTurn.indexOf('后台任务 echo second 已取消（exit 0）')
  assert.ok(cancelled > midTurn.indexOf('class="work-log"') && cancelled < midTurn.indexOf('STARTED'))
  assert.ok(midTurn.indexOf('后台任务 echo first 已完成（exit 0）') > midTurn.indexOf('STARTED'))
  fixture = projection()
  retained = false
  const legacy = await open()
  assert.ok(!legacy.includes('class="process-notice'))
  assert.ok(legacy.includes('1 个失败'))
})

test('legacy Hermes SessionHistory retains the typed completion edge before the first resumed work', async t => {
  const { fleet, key, pinia, session, AgentChatThread } = await createFleetOlderFixture(t, { withVue: true, syncMode: 'legacy' })
  const rows = [
    { id: '1', role: 'user', text: 'launch' },
    { id: '2', role: 'assistant', episodeId: 'hermes-history-1', text: 'STARTED',
      toolCalls: [{ callId: 'terminal-a', name: 'terminal', input: JSON.stringify({ command: 'echo A' }), processId: 'proc_abc123', processExitCode: 0 }] },
    { id: '4', role: 'assistant', episodeId: 'hermes-history-1', causedByProcessId: 'proc_abc123', thought: 'checking', text: 'DONE' },
  ]
  fleet.handleWsEvent({ ...session, type: 'SessionHistory', messages: rows })
  const html = await renderToString(createSSRApp(AgentChatThread, { sessionKey: key }).use(pinia))
  const launch = html.indexOf('STARTED')
  const resume = html.indexOf('class="work-log"', launch)
  const notice = html.indexOf('后台任务 echo A 已完成（exit 0）')
  assert.ok(launch >= 0 && launch < notice && notice < resume && resume < html.indexOf('DONE'))
  assert.equal((html.match(/data-msg-id=/g) ?? []).length, 2)
  // Reopen during the wait. A live continuation carries the Node run's
  // episode ID while the loaded transcript still uses hermes-history-1.
  fleet.handleWsEvent({ ...session, type: 'SessionHistory', messages: rows.slice(0, 2) })
  fleet.handleWsEvent({ ...session, type: 'ExternalRunStarted', runId: 'live-resume', requestId: 'live-resume',
    episodeId: 'external-origin', causedByProcessId: 'proc_abc123' })
  const live = await renderToString(createSSRApp(AgentChatThread, { sessionKey: key }).use(pinia))
  assert.equal((live.match(/data-msg-id=/g) ?? []).length, 2)
  const marker = live.indexOf('后台任务 echo A 已完成（exit 0）')
  assert.ok(marker > live.indexOf('STARTED') && marker < live.indexOf('chat-progress-shimmer', marker))

})
