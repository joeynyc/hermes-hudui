const assert = require('node:assert/strict')
const path = require('node:path')
const { chromium } = require('playwright')

// Build the frontend first, then run with Playwright and Chromium available:
// node tests/e2e/refresh-keeps-data.js [bundle directory (default: frontend/dist)]
// Requests are intercepted before they reach the network; no backend is needed.
const bundle = path.resolve(process.argv[2] || path.join(__dirname, '../../frontend/dist'))
const origin = 'http://127.0.0.1:5173'
const messagesURL = '/api/sessions/synthetic/messages'

const dashboard = model => ({ state: { config: { model } } })
const transcript = last => ({
  title: 'Synthetic transcript',
  messages: Array.from({ length: 60 }, (_, id) => ({
    id, role: 'user', content: id === 59 ? last : `Message ${id}`, token_count: 0,
  })),
})
const bodies = {
  '/api/dashboard/overview': dashboard('model-one'),
  '/api/sessions': { sessions: [{ id: 'synthetic', title: 'Synthetic session', source: 'cli' }] },
  [messagesURL]: transcript('last-one'),
}

async function main() {
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM_EXECUTABLE })
  try {
    const page = await browser.newPage({ serviceWorkers: 'block' })
    const hits = {}
    const held = []
    let hold = false
    let socket

    await page.addInitScript(() => {
      sessionStorage.setItem('hud-booted', 'true')
      localStorage.setItem('hermes-hudui-lang', 'en')
    })
    await page.routeWebSocket('**/ws', ws => { socket = ws })
    await page.route('**/*', async route => {
      const url = new URL(route.request().url())
      if (url.origin !== origin) return route.abort()
      const pathname = url.pathname
      if (pathname === '/') return route.fulfill({ path: path.join(bundle, 'index.html') })
      if (/^\/assets\/[\w.-]+$/.test(pathname)) return route.fulfill({ path: path.join(bundle, pathname) })
      hits[pathname] = (hits[pathname] || 0) + 1
      if (hold) await new Promise(resolve => held.push(resolve))
      return bodies[pathname]
        ? route.fulfill({ json: bodies[pathname] })
        : route.fulfill({ status: 503, body: 'synthetic outage' })
    })

    const tab = name => page.getByTestId('top-tabs').getByRole('button', { name }).click()
    const changed = type => socket.send(JSON.stringify({ type: 'data_changed', data_types: [type] }))
    const release = () => {
      hold = false
      held.splice(0).forEach(resolve => resolve())
    }
    const requested = async (pathname, count) => {
      const deadline = Date.now() + 5000
      while ((hits[pathname] || 0) < count && Date.now() < deadline) await page.waitForTimeout(20)
      assert.equal(hits[pathname], count, `requests for ${pathname}`)
    }
    const text = value => page.getByText(value, { exact: false })

    // Dashboard is not mounted when the message arrives, and its last request is
    // still inside SWR's deduping interval: the revisit must refetch anyway.
    await page.goto(origin)
    await text('model-one').waitFor()
    await tab(/Sessions$/)
    await text('Synthetic session').waitFor()
    changed('skills')
    await page.waitForTimeout(100)
    assert.equal(hits['/api/dashboard/overview'], 1, 'an unmounted panel must not refetch')
    bodies['/api/dashboard/overview'] = dashboard('model-two')
    hold = true
    await tab(/Dashboard$/)
    await requested('/api/dashboard/overview', 2)
    assert.equal(await text('model-one').isVisible(), true, 'old data stays while refetching')
    release()
    await text('model-two').waitFor()
    assert.equal(await text('model-one').count(), 0)
    console.log('Dashboard kept its data on revisit and replaced it after the refetch.')

    // A sessions message refetches the open transcript without unmounting it.
    await tab(/Sessions$/)
    await text('Synthetic session').click()
    await text('last-one').waitFor()
    const scroller = page.locator('.fixed.z-50 .overflow-y-auto')
    const scrollTop = await scroller.evaluate(element => {
      element.scrollTop = 200
      return element.scrollTop
    })
    assert.ok(scrollTop > 0, 'the transcript must be scrollable')
    bodies[messagesURL] = transcript('last-two')
    hold = true
    changed('sessions')
    await requested(messagesURL, 2)
    assert.equal(await text('last-one').count(), 1, 'transcript stays mounted while refetching')
    release()
    await text('last-two').waitFor()
    assert.equal(await scroller.evaluate(element => element.scrollTop), scrollTop)
    console.log('Open transcript kept its scroll position and showed the new messages.')

    // A failed refetch leaves the last good data in place.
    delete bodies['/api/dashboard/overview']
    changed('skills')
    const failed = page.waitForResponse(response => response.url().endsWith('/api/dashboard/overview'))
    await page.getByRole('button', { name: /Close$/i }).click()
    await tab(/Dashboard$/)
    assert.equal((await failed).status(), 503)
    await page.waitForTimeout(100)
    assert.equal(await text('model-two').isVisible(), true, 'old data survives a failed refetch')
    console.log('Dashboard kept its data when the refetch failed.')

    // Sessions reads its data unguarded: returning to it after its cached data
    // had been cleared threw during render and blanked the whole page.
    changed('sessions')
    await page.waitForTimeout(100)
    hold = true
    await tab(/Sessions$/)
    await requested('/api/sessions', 3)
    assert.equal(await text('Synthetic session').isVisible(), true, 'Sessions renders while refetching')
    release()
    console.log('Sessions rendered on revisit after its data changed.')
  } finally {
    await browser.close()
  }
}

main().catch(error => {
  console.error(error)
  process.exitCode = 1
})
