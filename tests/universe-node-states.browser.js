// Run with Playwright CLI run-code against npm run build && npm run preview.
async page => {
  const url = 'http://127.0.0.1:4173/universe'
  let release
  const loading = new Promise(resolve => { release = resolve })
  let reads = 0
  await page.addInitScript(() => {
    localStorage.setItem('studiolo:access-token', 'universe-node-fixture')
    if (location.hash !== '#system-motion') localStorage.setItem('studiolo:reduced-motion', 'true')
    else localStorage.removeItem('studiolo:reduced-motion')
  })
  await page.route('**/api/v1/**', async route => {
    const path = new URL(route.request().url()).pathname
    if (path.endsWith('/auth/status')) {
      return route.fulfill({ json: { mode: 'core', workstation: false, setupRequired: false } })
    }
    if (path.endsWith('/auth/me')) return route.fulfill({ json: { id: 1, username: 'fixture' } })
    if (path.endsWith('/fleet/nodes')) {
      if (++reads === 1) {
        await loading
        return route.fulfill({ status: 503, json: { detail: 'Temporary Core outage' } })
      }
      return route.fulfill({ json: [] })
    }
    return route.fulfill({ status: 404, json: { detail: 'Unused fixture endpoint' } })
  })
  await page.routeWebSocket('**/ws/fleet**', socket => {
    socket.onMessage(raw => {
      if (JSON.parse(raw).type === 'auth') socket.send(JSON.stringify({ type: 'FleetSnapshot', nodes: [] }))
    })
  })

  await page.emulateMedia({ reducedMotion: 'no-preference' })
  await page.goto(url)
  const empty = page.getByText('还没有接入任何节点', { exact: true })
  try {
    await page.getByText('正在加载节点…', { exact: true }).waitFor()
    if (await empty.isVisible()) throw Error('A pending request was shown as empty')
  } finally {
    release()
  }
  await page.getByText('节点列表加载失败', { exact: true }).waitFor()
  if (await empty.isVisible()) throw Error('HTTP 503 was shown as empty')
  await page.getByRole('button', { name: '重试加载节点', exact: true }).click()
  await empty.waitFor()
  if (reads < 2) throw Error('Retry did not fetch the node list')

  await page.emulateMedia({ reducedMotion: 'reduce' })
  await page.goto(url + '#system-motion')
  await page.reload()
  await page.waitForFunction(() => document.documentElement.dataset.motion === 'reduced')
  await empty.waitFor()
  await page.getByRole('button', { name: '前往设备页接入节点', exact: true }).click()
  await page.waitForURL('**/devices')
  return 'Explicit and system reduced motion stay visible; loading, HTTP 503, retry and empty states are distinct.'
}
