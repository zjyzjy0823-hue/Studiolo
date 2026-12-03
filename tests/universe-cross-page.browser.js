// Run with Playwright CLI run-code against npm run build && npm run preview.
async page => {
  const base = 'http://127.0.0.1:4173'
  const node = { id: 'fixture-node', name: 'Fixture Mac', platform: 'macos', status: 'online',
    allowedRoots: [], transferEndpoints: [], adapters: [{ provider: 'hermes', status: 'ready', capabilities: ['chat','history'] }] }
  const session = { nodeId: node.id, provider: 'hermes', sessionId: 'fixture-session' }
  await page.addInitScript(() => {
    localStorage.setItem('studiolo:access-token', 'cross-page-tracer-fixture')
    localStorage.setItem('studiolo:reduced-motion', 'false')
    window.traceFrames = []
    const proto = CanvasRenderingContext2D.prototype
    const begin = proto.beginPath, arc = proto.arc, fill = proto.fill
    let lastArc, head
    proto.beginPath = function () { lastArc = undefined; return begin.call(this) }
    proto.arc = function (...args) { lastArc = args; return arc.apply(this, args) }
    proto.fill = function (...args) {
      if (this.canvas.classList.contains('universe-canvas') && lastArc && this.globalAlpha === 1) {
        const [x, y, rad] = lastArc
        if ((rad === 1.8 || rad === 2.5) && ['#8b5cf6','#7c3aed'].includes(this.fillStyle)) head = { x, y, rad }
        if (rad === 0.95 && head?.x === x && head?.y === y) {
          window.traceFrames.push({ radius: head.rad, at: performance.now() })
          head = undefined
        }
      }
      return fill.apply(this, args)
    }
  })
  await page.route('**/api/v1/**', route => {
    const path = new URL(route.request().url()).pathname
    if (path.endsWith('/auth/status')) return route.fulfill({json: {mode:'core',workstation:false,setupRequired:false}})
    if (path.endsWith('/auth/me')) return route.fulfill({json: {id:1,username:'fixture'}})
    if (path.endsWith('/fleet/nodes')) return route.fulfill({json: [node]})
    if (path.endsWith('/orch/runs')) return route.fulfill({json: {items:[],nextCursor:null}})
    return route.fulfill({status:404,json:{detail:'Unused fixture endpoint'}})
  })
  let socket
  let sawPrompt
  const prompt = new Promise(resolve => { sawPrompt = resolve })
  const dispatch = (type, extra) => socket.send(JSON.stringify({type,...session,...extra}))
  await page.routeWebSocket('**/ws/fleet**', ws => {
    socket = ws
    ws.onMessage(raw => {
      const request = JSON.parse(raw)
      if (request.type === 'auth') dispatch('FleetSnapshot', {nodes:[node]})
      if (request.type === 'sessions.list') dispatch('SessionsSnapshot', {
        requestId:request.requestId,
        sessions:[{...session,title:'Fixture conversation',cwd:'/fixture',updatedAt:new Date().toISOString()}],
      })
      if (request.type === 'prompt.send') sawPrompt(request.requestId)
    })
  })
  await page.goto(base+'/universe')
  const canvas = page.locator('.universe-canvas')
  const title = page.getByRole('dialog', {name:'星体详情'}).locator('.sp-title')
  await page.getByRole('button', {name:'Fixture Mac',exact:true}).waitFor()
  const goChat = async () => {
    await canvas.focus()
    for (let i = 0; i < 12; i++) {
      await page.keyboard.press('Tab')
      if (await title.count() && (await title.innerText()).trim() === 'Fixture conversation') break
    }
    await page.getByRole('button', {name:'进入 Agent 对话页'}).click()
    await page.waitForURL('**/chat')
    await canvas.waitFor({state:'detached'})
  }
  const goSpace = async () => {
    await page.getByRole('button', {name:'空间',exact:true}).first().click()
    await canvas.waitFor()
  }
  await goChat()
  await page.locator('textarea.composer-input:visible').fill('Local fixture: do not execute')
  await page.locator('button[aria-label="发送消息"]:visible').click()
  const requestId = await Promise.race([prompt,new Promise((_,reject)=>setTimeout(()=>reject(new Error('No chat prompt')),5000))])
  const frame = {requestId,runId:'fixture-run'}
  dispatch('Accepted',frame)
  dispatch('TextDelta',{...frame,text:'Fixture reply'})
  dispatch('Completed',frame)
  await goSpace()
  await page.waitForFunction(() => window.traceFrames.some(f => f.radius === 1.8))
  const traces = await page.evaluate(() => window.traceFrames)
  const firstReply = traces.find(f => f.radius === 1.8)
  if (!traces.some(f => f.radius === 2.5 && f.at < firstReply.at)) throw Error('Fast reply overtook the cross-page send')
  await goChat()
  await page.evaluate(() => { window.traceFrames.length = 0 })
  await goSpace()
  dispatch('Completed',frame)
  await page.waitForTimeout(750)
  const replay = await page.evaluate(() => window.traceFrames)
  if (replay.length) throw Error('A consumed trace replayed after remount: ' + JSON.stringify(replay.slice(0, 5)))
  return 'Chat sends replay in Space once, outbound first, even when the reply finishes before navigation.'
}
