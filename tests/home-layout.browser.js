// Run with the Playwright CLI run-code command against npm run dev (127.0.0.1:5173).
async page => {
  await page.addInitScript(() => {
    localStorage.setItem('studiolo:access-token', 'home-layout-fixture')
    localStorage.setItem('studiolo:sidebar-collapsed', '1')
    localStorage.setItem('studiolo:reduced-motion', 'false')
  })
  await page.route('**/api/v1/**', route => {
    const path = new URL(route.request().url()).pathname
    if (path.endsWith('/auth/status')) {
      return route.fulfill({ json: { mode: 'local', workstation: false, setupRequired: false, allowRegistration: false } })
    }
    if (path.endsWith('/auth/me')) {
      return route.fulfill({ json: { id: 1, created_at: '2026-01-01', email: 'fixture@example.test' } })
    }
    return route.fulfill({ status: 404, json: { detail: 'Unused fixture endpoint' } })
  })

  const results = []
  for (const [width, height] of [[1280, 800], [960, 640], [1440, 900]]) {
    let empty
    await page.setViewportSize({ width, height })
    for (const populated of [false, true]) {
      await page.goto('http://127.0.0.1:5173/?token-usage-demo=1' + (populated ? '&subscription-quota-demo=1' : ''))
      await page.locator('.quota-card').waitFor()
      const model = await page.evaluate(() => {
        const main = document.querySelector('#main')
        const top = document.querySelector('.kpi-grid')
        const bottom = document.querySelector('.wide-grid')
        const quota = document.querySelector('.quota-card .quota-panel')
        const legend = document.querySelector('.token-legend')
        const chart = document.querySelector('.wide-grid .deliv-card')
        const geometry = [...document.querySelectorAll('.home-desk .deliv-card')].map(el => {
          const { x, y, width, height } = el.getBoundingClientRect()
          return [x, y, width, height]
        })
        return {
          geometry,
          ratio: bottom.clientHeight / top.clientHeight,
          fits: main.scrollHeight === main.clientHeight &&
            top.scrollHeight <= top.clientHeight + 1 &&
            bottom.getBoundingClientRect().bottom <= main.getBoundingClientRect().bottom &&
            legend.getBoundingClientRect().bottom <= chart.getBoundingClientRect().bottom,
          quotaOverflow: quota.scrollHeight > quota.clientHeight,
        }
      })
      if (!model.fits || Math.abs(model.ratio - 2.15) > 0.03 || model.geometry.length !== 6) {
        throw Error(`Homepage does not fit: ${width}x${height} (${populated}) ${JSON.stringify(model)}`)
      }
      if (!populated) {
        empty = model.geometry
        continue
      }
      if (JSON.stringify(model.geometry) !== JSON.stringify(empty) || !model.quotaOverflow) {
        throw Error(`Quota contents changed the card layout: ${width}x${height}`)
      }
      const quota = page.locator('.quota-card .quota-panel')
      await quota.hover()
      await page.mouse.wheel(0, 1500)
      await page.waitForFunction(() => document.querySelector('.quota-card .quota-panel').scrollTop > 0)
      await page.locator('.kpi-grid').hover()
      await page.mouse.wheel(0, 500)
      if (await page.locator('#main').evaluate(el => el.scrollTop) !== 0) throw Error('Home scrolled')
      results.push(`${width}x${height}: equal card bounds; quota-only wheel scrolling`)
    }
  }
  return results
}
