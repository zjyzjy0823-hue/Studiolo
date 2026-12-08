import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { createServer } from 'vite'
import {
  checkoutEvidence, createWorkspaceDraftKeys, devWorkspaceError, eligibleDevHosts, normalizedCommit, observedFleetRepos,
} from '../src/services/devWorkspacePresentation.ts'
import {
  boundRunContext, routeBlock, selectableOrchModels, TEST_PLAN_MODEL, workspaceRunInput, workspaceRunProgress,
} from '../src/services/devWorkspaceRun.ts'

const repoKey = 'git:' + 'a'.repeat(64)
const commit = 'b'.repeat(40)
const model = { id: TEST_PLAN_MODEL, label: 'V4.1 Flash 1017', efforts: [] }
const project = { id: 'project-1', repoKey, name: '示例仓库', allowedNodeIds: [] }
const workspace = {
  id: 'dev-1', projectId: project.id, name: '验收', desiredNodeId: 'node-1', desiredBaseSha: commit,
  generation: 2, status: 'active',
}
const provider = { provider: 'opencode', status: 'ready', capabilities: ['orch.worktree.v1', 'orch.dispatch.v2'] }
const node = { id: 'node-1', name: '开发节点', revokedAt: null, status: 'online', adapters: [provider] }
const offline = { id: 'node-2', name: '备用节点', revokedAt: null, status: 'offline', adapters: [] }
const revoked = { id: 'node-3', name: '已撤节点', revokedAt: '2026-12-07T00:00:00Z', status: 'revoked', adapters: [] }
const source = { projectKey: repoKey, projectDirectory: '/repos/demo', nodeId: node.id, projectName: '真实仓库名' }
const draft = { key: 'client-run', title: '真实任务', prompt: '读出标记文件', directory: source.projectDirectory, model: TEST_PLAN_MODEL }
const repo = observedFleetRepos([source], [node])[0]
const fields = { devWorkspaceId: workspace.id, workspaceGeneration: workspace.generation }

test('由已识别 Git 身份分组，去重不同会话，不拿目录名当仓库身份', () => {
  const rows = observedFleetRepos([
    source, source, { ...source, nodeId: offline.id, projectDirectory: 'D:/source/demo' },
    { ...source, nodeId: revoked.id }, { ...source, nodeId: 'other-account-node' },
    { ...source, projectDirectory: undefined }, { ...source, projectKey: 'folder:fake' },
    { ...source, projectKey: 'git:not-a-git-id' },
  ], [node, offline, revoked])
  assert.deepEqual(rows, [{ key: repoKey, name: '真实仓库名', hosts: [
    { nodeId: node.id, directory: '/repos/demo' }, { nodeId: offline.id, directory: 'D:/source/demo' },
  ] }])
  assert.deepEqual(eligibleDevHosts([offline, node, revoked], project, rows[0]).map(host => host.id), [node.id, offline.id])
  assert.deepEqual(eligibleDevHosts([node, offline, revoked], { allowedNodeIds: [offline.id, revoked.id] }, rows[0]), [offline])
})

test('固定完整提交和创建重试键，拒绝把分支或短 SHA 当作 pin', () => {
  assert.equal(normalizedCommit(` ${commit.toUpperCase()} `), commit)
  assert.equal(normalizedCommit('a'.repeat(64)), 'a'.repeat(64))
  for (const invalid of ['HEAD', 'main', 'refs/heads/main', 'A'.repeat(7), '0'.repeat(41), 'g'.repeat(40)]) {
    assert.equal(normalizedCommit(invalid), null)
  }
  let generated = 0
  const keys = createWorkspaceDraftKeys(() => `test-${++generated}`)
  assert.equal(keys.key([project.id, node.id, commit, '工作区']), 'test-1')
  assert.equal(keys.key([project.id, node.id, commit, '工作区']), 'test-1')
  assert.equal(keys.key([project.id, offline.id, commit, '工作区']), 'test-2')
  keys.clear()
  assert.equal(keys.key([project.id, node.id, commit, '工作区']), 'test-3')
})

test('旧代和归档的回执仍显示但不冒充当前，未知改动不冒充干净', () => {
  const ready = { isCurrent: true, workspaceGeneration: 2, state: 'ready', dirty: null }
  assert.deepEqual(checkoutEvidence(ready, workspace), {
    current: true, label: '已收到工作树回执', dirty: '尚未检查改动',
  })
  assert.equal(checkoutEvidence({ ...ready, workspaceGeneration: 1 }, workspace).current, false)
  assert.equal(checkoutEvidence(ready, { ...workspace, status: 'archived' }).current, false)
  assert.equal(checkoutEvidence({ ...ready, isCurrent: false }, workspace).current, false)
  assert.equal(checkoutEvidence({ ...ready, state: 'missing', dirty: true }, workspace).dirty, '有未提交改动')
})

test('隔离运行必须有当前绑定仓库、已上线节点和 OpenCode 专有能力', () => {
  assert.equal(boundRunContext(workspace, project, repo, node, true).blocked, '')
  assert.match(boundRunContext(workspace, project, undefined, node, true).blocked, /尚未上报/)
  assert.match(boundRunContext({ ...workspace, status: 'archived' }, project, repo, node, true).blocked, /已归档/)
  assert.match(boundRunContext({ ...workspace, desiredBaseSha: null }, project, repo, node, true).blocked, /固定/)
  assert.match(boundRunContext(workspace, project, repo, node, false).blocked, /在线/)
  assert.match(boundRunContext(workspace, project, repo, { ...node, adapters: [{ ...provider, capabilities: ['orch.worktree.v1'] }] }, true).blocked, /持久派工/)
})

test('只允许目录中当前可用的确切模型；派工请求携带 real binding，不接受 JSON 编辑', () => {
  const unavailable = { id: 'other/denied', unavailable: true }
  assert.deepEqual(selectableOrchModels([model, model, unavailable, { id: 'fallback' }]), [model])
  const context = boundRunContext(workspace, project, repo, node, true)
  assert.deepEqual(workspaceRunInput(workspace, project, context, draft, [model]), {
    clientRunKey: 'client-run', projectKey: repoKey, title: '真实任务',
    tasks: [{
      key: 'workspace-task', title: '真实任务', provider: 'opencode', isolation: 'worktree',
      ...fields, baseSha: commit,
      payload: { nodeId: node.id, cwd: source.projectDirectory, model: TEST_PLAN_MODEL, prompt: '读出标记文件' },
    }],
  })
  assert.throws(() => workspaceRunInput(workspace, project, context, draft, [{ ...model, unavailable: true }]), /可用的确切模型/)
  assert.throws(() => workspaceRunInput(workspace, project, context, { ...draft, directory: '/other' }, [model]), /已核对的源仓库/)
  assert.throws(() => workspaceRunInput(workspace, project, context, { ...draft, model: '' }, [model]), /可用的确切模型/)
})

test('运行阶段以本代有效回执为准，不把 Core 入队、工作树或旧尝试当作启动', () => {
  const detail = task => ({ run: { status: 'running' }, tasks: [{ ...fields, status: 'dispatched', dispatches: [], ...task }] })
  const show = input => workspaceRunProgress(input, workspace.id, 2).message
  assert.match(show(detail()), /尚未确认/)
  assert.match(show(detail({ dispatches: [{ attempt: 1, worktreePath: '/work' }] })), /尚无运行开始/)
  assert.match(show(detail({ dispatches: [{ attempt: 1, startedAt: 'confirmed' }] })), /运行开始回执/)
  assert.match(show(detail({ dispatches: [{ attempt: 1, startedAt: 'older' }, { attempt: 2, deliveryState: 'unknown' }] })), /结果待核对/)
  assert.match(show(detail({ workspaceGeneration: 1, dispatches: [{ attempt: 1, startedAt: 'old' }] })), /尚未确认/)
  assert.match(show(detail({ status: 'failed' })), /任务未完成/)
})

test('真实前端请求契约：Core 鉴权、分页、续代、归档与已绑定运行', async () => {
  const vite = await createServer({ configFile: false, optimizeDeps: { noDiscovery: true }, server: { middlewareMode: true, hmr: false, watch: null } })
  const original = globalThis.fetch
  const called = []
  globalThis.fetch = async (url, init) => {
    called.push([new URL(String(url)), init])
    if (called.length === 9) return Response.json({ detail: { code: 'workspace_outbox_disabled' } }, { status: 409 })
    return Response.json({})
  }
  try {
    const api = await vite.ssrLoadModule('/src/services/devWorkspaces.ts')
    const core = { origin: 'https://core.example.test', token: 'fixture-token' }
    await api.listDevProjects(core)
    await api.createDevProject(core, { repoKey, name: project.name })
    await api.listDevWorkspaces(core, project.id, true, { cursor: 'page-2' })
    await api.createDevWorkspace(core, { projectId: project.id, clientKey: 'create-1', name: workspace.name, desiredNodeId: node.id, desiredBaseSha: commit })
    await api.listDevCheckouts(core, workspace.id, { cursor: 'checkouts-next' })
    await api.archiveDevWorkspace(core, workspace.id, 2)
    await api.renewDevWorkspace(core, workspace.id, 2, { desiredNodeId: node.id, desiredBaseSha: commit })
    const body = workspaceRunInput(workspace, project, boundRunContext(workspace, project, repo, node, true), draft, [model])
    await api.createBoundDevRun(core, body)
    await assert.rejects(() => api.createBoundDevRun(core, body), error => error.status === 409 && /未启用/.test(devWorkspaceError(error)))
    await api.getBoundDevRun(core, 'run-1')
    assert.equal(called.length, 10)
    for (const [url, request] of called) {
      assert.equal(url.origin, core.origin)
      assert.equal(request.headers.Authorization, 'Bearer fixture-token')
      assert.equal(request.credentials, 'omit')
      assert.equal(request.redirect, 'error')
      assert.equal(url.searchParams.has('token'), false)
    }
    assert.equal(called[0][0].pathname, '/api/v1/fleet/dev/projects')
    assert.equal(called[2][0].searchParams.get('projectId'), project.id)
    assert.equal(called[2][0].searchParams.get('includeArchived'), 'true')
    assert.equal(called[2][0].searchParams.get('cursor'), 'page-2')
    assert.equal(JSON.parse(called[3][1].body).pathPolicy, 'worktree')
    assert.equal(called[4][0].pathname, '/api/v1/fleet/dev/workspaces/dev-1/checkouts')
    assert.equal(called[4][0].searchParams.get('cursor'), 'checkouts-next')
    assert.deepEqual(JSON.parse(called[5][1].body), { expectedGeneration: 2 })
    assert.deepEqual(JSON.parse(called[6][1].body), { expectedGeneration: 2, desiredNodeId: node.id, desiredBaseSha: commit })
    assert.equal(called[7][0].pathname, '/api/v1/fleet/orch/runs')
    assert.deepEqual(JSON.parse(called[7][1].body), body)
    assert.equal(called[9][0].pathname, '/api/v1/fleet/orch/runs/run-1')
  } finally {
    globalThis.fetch = original
    await vite.close()
  }
})

test('桌面导航、移动菜单和直接访问使用同一个真实页面', () => {
  const app = readFileSync(new URL('../src/App.vue', import.meta.url), 'utf8')
  const desktop = readFileSync(new URL('../src/components/layout/opusNavigation.ts', import.meta.url), 'utf8')
  const mobile = readFileSync(new URL('../src/pages/ChatPage.vue', import.meta.url), 'utf8')
  assert.match(app, /DevWorkspaces: '\/dev-workspaces'/)
  assert.match(app, /DevWorkspaces: DevWorkspacesPage/)
  assert.match(desktop, /page: 'DevWorkspaces', label: '开发工作区'/)
  assert.match(mobile, /emit\('navigate', 'DevWorkspaces'\)/)
})

test('会话恢复只携带已登记 attempt 和代数，不让客户端传入模型、目录或节点', async () => {
  const vite = await createServer({ configFile: false, optimizeDeps: { noDiscovery: true }, server: { middlewareMode: true, hmr: false, watch: null } })
  const original = globalThis.fetch
  const called = []
  globalThis.fetch = async (url, init) => {
    called.push([new URL(String(url)), init])
    return Response.json({})
  }
  try {
    const api = await vite.ssrLoadModule('/src/services/devWorkspaces.ts')
    const core = { origin: 'https://core.example.test', token: 'fixture-token' }
    const workspaceId = 'abc12345-cdef-0123-4567-890123456789'
    const dispatchId = 'bcd23456-abcd-1234-5678-901234567890'
    assert.deepEqual(api.devWorkspaceLocation(`?workspace=${workspaceId.toUpperCase()}&session=${dispatchId}`), {
      workspaceId, dispatchId,
    })
    assert.deepEqual(api.devWorkspaceLocation(`?workspace=invalid&session=${dispatchId}`), { workspaceId: '', dispatchId: '' })
    await api.listWorkspaceSessions(core, workspaceId, { cursor: 'page-2' })
    await api.getWorkspaceSession(core, workspaceId, dispatchId)
    await api.readWorkspaceSession(core, workspaceId, { dispatchId, workspaceGeneration: 2, nodeId: 'ignore' }, 'node')
    await api.readWorkspaceSession(core, workspaceId, { dispatchId, workspaceGeneration: 2 }, 'archive')
    const base = `/api/v1/fleet/dev/workspaces/${workspaceId}/sessions`
    assert.deepEqual(called.map(([url]) => url.pathname), [base, `${base}/${dispatchId}`, `${base}/${dispatchId}/read`, `${base}/${dispatchId}/read`])
    assert.equal(called[0][0].searchParams.get('cursor'), 'page-2')
    assert.deepEqual(called.slice(2).map(([, req]) => JSON.parse(req.body)), [
      { workspaceGeneration: 2, source: 'node' }, { workspaceGeneration: 2, source: 'archive' },
    ])
    assert.ok(called.every(([, req]) => req.headers.Authorization === 'Bearer fixture-token'))
  } finally {
    globalThis.fetch = original
    await vite.close()
  }
})

test('只向项目允许且实际连接声明就绪的指定宿主发起运行', () => {
  const eligible = { driver: 'registered_node', nodeId: node.id, provider: 'opencode', state: 'ready' }
  assert.equal(routeBlock(eligible, node.id), '')
  for (const altered of [undefined, { ...eligible, provider: 'hermes' }, { ...eligible, driver: 'ssh' },
    { ...eligible, nodeId: 'alternative' }, ...['unknown', 'offline', 'capability_missing', 'provider_not_ready']
      .map(state => ({ ...eligible, state }))]) {
    assert.notEqual(routeBlock(altered, node.id), '')
  }
})

test('工作区终端回执精确匹配当前尝试；断线、超时均不重发', async () => {
  const { createWorkspaceControlRequests } = await import('../src/services/workspaceTerminal.ts')
  const sent = []
  const requests = createWorkspaceControlRequests(frame => (sent.push(frame), true), () => String(sent.length + 1), 40)
  const body = { devWorkspaceId: 'w', dispatchId: 'd', workspaceGeneration: 1 }
  const grant = { ...body, fence: 2, expiresAt: '2031-01-10T12:00:00Z' }
  const first = requests.request({ type: 'workspace.control.acquire', body })
  assert.equal(requests.accept({ type: 'WorkspaceControlResult', requestId: 'other', ok: true, lease: grant }), false)
  requests.accept({ type: 'WorkspaceControlResult', requestId: '1', ok: true, lease: { ...grant, dispatchId: 'else' } })
  await assert.rejects(first, { code: 'workspace_control_action_unconfirmed' })
  const next = requests.request({ type: 'workspace.control.acquire', body })
  requests.accept({ type: 'WorkspaceControlResult', requestId: '2', ok: true, lease: grant })
  assert.deepEqual(await next, { lease: grant })
  const pending = requests.request({ type: 'workspace.terminal.action', body: { ...body, fence: 2, action: 'attach' } })
  requests.clear()
  assert.equal(requests.accept({ type: 'WorkspaceControlResult', requestId: '3', ok: true, terminal: {} }), false)
  await assert.rejects(pending, { code: 'workspace_control_connection_changed' })
  const timed = requests.request({ type: 'workspace.control.acquire', body })
  await assert.rejects(timed, { code: 'workspace_control_action_unconfirmed' })
  assert.equal(sent.length, 4)
})

test('受控终端事件须完整身份与登记终端 ID；过期或无效租约不启用输入', async () => {
  const { workspaceLeaseRemaining, workspaceEventKey, workspaceTerminalEvent } = await import('../src/services/workspaceTerminal.ts')
  const identity = { devWorkspaceId: 'w', dispatchId: 'd', workspaceGeneration: 1, provider: 'p', sessionId: 's', nodeId: 'n' }
  assert.notEqual(workspaceEventKey(identity), workspaceEventKey({ ...identity, workspaceGeneration: 2 }))
  assert.equal(workspaceEventKey({ ...identity, nodeId: '' }), undefined)
  assert.equal(workspaceEventKey({ ...identity, workspaceGeneration: 0 }), undefined)
  const frame = { type: 'TerminalOutput', terminalId: 'term-' + '1'.repeat(32), data: 'line' }
  assert.equal(workspaceTerminalEvent({ ...frame, terminalId: 'term-12345678' }), undefined)
  assert.deepEqual(workspaceTerminalEvent(frame), frame)
  const now = Date.parse('2030-01-10T12:00:00Z')
  assert.equal(workspaceLeaseRemaining('invalid', now), 0)
  assert.equal(workspaceLeaseRemaining(new Date(now - 1).toISOString(), now), 0)
  assert.equal(workspaceLeaseRemaining(new Date(now + 60_000).toISOString(), now), 30_000)
})

test('Hermes 草案是只含目标的独立请求；保留依赖与空推荐，不走运行端点', async () => {
  const vite = await createServer({ configFile: false, optimizeDeps: { noDiscovery: true }, server: { middlewareMode: true, hmr: false, watch: null } })
  const before = globalThis.fetch
  const calls = []
  const proposal = { id: 'prepare', title: '准备', description: '检查输入',
    dependsOn: [], acceptanceCriteria: ['输入存在'], recommendation: { nodeId: null, provider: null, model: null } }
  try {
    globalThis.fetch = async (url, init) => {
      calls.push([new URL(url), init])
      return Response.json({ tasks: [proposal, { ...proposal, id: 'verify', dependsOn: ['prepare'] }] })
    }
    const { generateDevPlanDraft } = await vite.ssrLoadModule('/src/services/devWorkspaces.ts')
    const abort = new AbortController()
    const tasks = await generateDevPlanDraft({ origin: 'https://core.example.test', token: 'test-token' },
      'isolated/ws', '  拆分目标  ', abort.signal)
    assert.deepEqual(tasks.map(t => t.dependsOn), [[], ['prepare']])
    assert.deepEqual(tasks[0].recommendation, { nodeId: null, provider: null, model: null })
    assert.equal(calls.length, 1)
    const [url, init] = calls[0]
    assert.equal(url.pathname, '/api/v1/fleet/dev/workspaces/isolated%2Fws/plan-drafts')
    assert.equal(init.method, 'POST')
    assert.deepEqual(JSON.parse(init.body), { goal: '拆分目标' })
    assert.equal(init.headers.Authorization, 'Bearer test-token')
    assert.equal(init.signal, abort.signal)
  } finally {
    globalThis.fetch = before
    await vite.close()
  }
})

test('草案必须整体有效；按用户编辑的内容预填，不自动解锁依赖、不换执行目标', async () => {
  const { checkedPlan, stageBlock, taskPrompt, validPlanDependencies } = await import('../src/services/devPlanDraft.ts')
  const base = { id: 'first', title: '标题', description: '原任务', dependsOn: [], acceptanceCriteria: ['原标准'],
    recommendation: { nodeId: null, provider: null, model: null } }
  const after = { ...base, id: 'second', dependsOn: ['first'] }
  const tasks = checkedPlan({ tasks: [base, after] })
  tasks[0].description = '修订要求'
  tasks[0].acceptanceCriteria = ['验收一', '验收二']
  tasks.reverse()
  assert.equal(validPlanDependencies(tasks), true)
  assert.match(stageBlock(tasks[0], tasks, 'chosen'), /前置/)
  assert.equal(stageBlock(tasks[1], tasks, 'chosen'), '')
  assert.equal(taskPrompt(tasks[1]), '修订要求\n\n验收标准：\n- 验收一\n- 验收二')
  for (const invalid of [
    [], [base, base], [{ ...base, id: 'constructor' }], [base, { ...after, dependsOn: ['ghost'] }], [{ ...base, dependsOn: ['first'] }],
    [base, { ...after, dependsOn: ['first', 'first'] }],
    [{ ...base, dependsOn: ['second'] }, after], [base, { ...after, acceptanceCriteria: [] }],
    [base, { ...after, recommendation: { nodeId: null, provider: 'opencode', model: null } }],
    [base, { ...after, recommendation: { nodeId: null, provider: null } }],
  ]) assert.throws(() => checkedPlan({ tasks: invalid }), /草案格式无效/)
  assert.match(stageBlock({ ...base, acceptanceCriteria: [''] }, [base], 'chosen'), /验收标准/)
  for (const recommendation of [
    { nodeId: 'other', provider: 'opencode', model: null }, { nodeId: 'chosen', provider: 'other', model: null },
  ]) assert.match(stageBlock({ ...base, recommendation }, [base], 'chosen'), /不会改投/)
})

test('同一草案项跨编辑、重排和关闭表单重用派工键；不确定结果仅允许原样重试', async () => {
  const { draftItemKeys, draftAttempts } = await import('../src/services/devPlanDraft.ts')
  let issued = 0
  const keys = draftItemKeys(() => 'fixture-' + ++issued)
  const receipt = draftAttempts()
  const first = keys.forTask('prepare')
  const body = { clientRunKey: first, tasks: [{ title: '原任务', model: 'original', prompt: '原要求' }] }
  receipt.bind(body)
  assert.notEqual(first, keys.forTask('another'))
  assert.equal(keys.forTask('prepare'), first)
  assert.throws(() => receipt.bind({ ...body, tasks: [{ title: '编辑后', model: 'different', prompt: '新要求' }] }), /恢复上次提交内容/)
  assert.deepEqual(receipt.previous(first), body)
  assert.doesNotThrow(() => receipt.bind(receipt.previous(first)))
  keys.clear()
  assert.notEqual(keys.forTask('prepare'), first) // explicitly discarded and regenerated
})

test('单次派工四要素必须一致；缺失或冲突不能回退其他回执', async () => {
  const {exactCheckout, executionFacts} = await import('../src/services/devWorkspaceGraph.ts')
  const w={workspaceId:'tenant',id:'ws'}, t={dispatchId:'attempt',checkoutId:'b',workspaceGeneration:1}
  const row={workspaceId:'tenant',devWorkspaceId:'ws',workspaceGeneration:1,dispatchId:'attempt',id:'b'}
  for (const attr of Object.keys(row)) {
    const wrong={...row,[attr]:'other'}
    assert.equal(exactCheckout([wrong],w,t), null)
    assert.equal(exactCheckout([wrong,row],w,t), row)
  }
  assert.equal(exactCheckout([row],w,null), null)
  assert.equal(exactCheckout([row],w,{...t,checkoutId:null}), null)
  for (const status of ['failed','canceled','skipped','succeeded']) {
    assert.deepEqual(executionFacts({status,startedAt:null,worktreePath:'a',endedAt:'time'}),{started:false,receipt:false})
  }
  assert.deepEqual(executionFacts(undefined,{startedAt:'real',receiptReceived:true}),{started:true,receipt:true})
})

test('画布连线只来自 dependsOn；编辑不回写执行状态，禁止环/悬空依赖与已派工节点覆盖', async () => {
  const {nextGraphNodes,graphPositions,confirmedDispatchKey} = await import('../src/services/devWorkspaceGraph.ts')
  const n=(id,deps=[])=>({id,title:id,prompt:'p',acceptanceCriteria:[],dependsOn:deps,agentProvider:'opencode',
    model:null,sourceTicketId:null,state:'draft',runId:null,taskId:null,attempts:[]})
  const a=n('a'),b=n('b'),c=n('c',['a','b'])
  const pos=graphPositions([c,b,a]);assert.deepEqual(pos[0].from,['graph:a','graph:b'])
  assert.deepEqual(pos[1].from,[]);assert.ok(pos[0].x>pos[1].x)
  assert.throws(()=>nextGraphNodes([a,b,c],{...a,dependsOn:['c']}),/循环/)
  assert.throws(()=>nextGraphNodes([a,b,c],'b'),/前置/)
  assert.throws(()=>nextGraphNodes([{...a,state:'accepted',runId:'1'}],a),/已经派工/)
  assert.ok(nextGraphNodes([a],b).every(node=>!('state' in node || 'attempts' in node || 'runId' in node)))
  assert.equal(confirmedDispatchKey("w",1,a.id),confirmedDispatchKey("w",1,a.id));assert.notEqual(confirmedDispatchKey("w",1,a.id),confirmedDispatchKey("w",1,b.id))
  assert.notEqual(confirmedDispatchKey("w",1,a.id),confirmedDispatchKey("w",2,a.id))
  assert.notEqual(confirmedDispatchKey("w",1,a.id),confirmedDispatchKey("x",1,a.id))
})
