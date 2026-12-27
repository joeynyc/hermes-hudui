const assert = require('node:assert/strict')
const path = require('node:path')
const { chromium } = require('playwright')

// Build the frontend first, then run with Playwright and Chromium available:
// node tests/e2e/sessions-appear-live.js [bundle directory (default: frontend/dist)]
// Requests are intercepted before they reach the network; no backend is needed.
const bundle = path.resolve(process.argv[2] || path.join(__dirname, '../../frontend/dist'))
const origin = 'http://127.0.0.1:5173'
const OVERVIEW = '/api/dashboard/overview'
const DETAILS = '/api/dashboard/details'
const LIST = '/api/sessions'
const TRANSCRIPT = '/api/sessions/synthetic/messages'
const SEARCH = '/api/sessions/search'

const overview = model => ({
  state: { config: { model }, sessions: { total_sessions: 1 }, skills: { total: 1 } },
  health: { keys: [] },
  cron: { jobs: [] },
  snapshots: [],
})
const details = {
  health: { services: [] },
  projects: { projects: [] },
  corrections: { total: 0 },
  tool_usage: {},
  executive_summary: { model: {}, actions: [] },
}
const list = titles => ({ sessions: titles.map((title, n) => ({ id: n ? `s${n}` : 'synthetic', title, source: 'cli' })) })
const transcript = count => ({
  title: 'Synthetic transcript',
  messages: Array.from({ length: count }, (_, id) => ({ id, role: 'user', content: `message-${id}.`, token_count: 0 })),
})

async function main() {
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM_EXECUTABLE })
  try {
    const page = await browser.newPage({ serviceWorkers: 'block' })
    page.setDefaultTimeout(5000)
    const bodies = {
      [OVERVIEW]: overview('model-one'),
      [DETAILS]: details,
      [LIST]: list(['first-session']),
      [TRANSCRIPT]: transcript(60),
      [SEARCH]: [{ session_id: 'found', title: 'found-session', source: 'cli', match_type: 'title' }],
    }
    const hits = Object.fromEntries(Object.keys(bodies).map(key => [key, 0]))
    let held = null
    let socket

    await page.addInitScript(() => {
      localStorage.setItem('hud-booted', 'true')
      sessionStorage.setItem('hud-booted', 'true')
      localStorage.setItem('hermes-hudui-lang', 'en')
      window.visibility = 'visible'
      Object.defineProperty(document, 'visibilityState', { get: () => window.visibility })
    })
    await page.routeWebSocket('**/ws', ws => { socket = ws })
    await page.route('**/*', async route => {
      const url = new URL(route.request().url())
      if (url.origin !== origin) return route.abort()
      if (url.pathname === '/') return route.fulfill({ path: path.join(bundle, 'index.html') })
      if (/^\/assets\/[\w.-]+$/.test(url.pathname)) return route.fulfill({ path: path.join(bundle, url.pathname) })
      hits[url.pathname] = (hits[url.pathname] || 0) + 1
      if (held && url.pathname === LIST) await held.promise
      return route.fulfill({ json: bodies[url.pathname] ?? {} })
    })

    const tab = name => page.getByTestId('top-tabs').getByRole('button', { name }).click()
    const announce = () => socket.send(JSON.stringify({ type: 'sessions_changed' }))
    const text = value => page.getByText(value, { exact: false }).first()
    const show = visibility => page.evaluate(value => {
      window.visibility = value
      document.dispatchEvent(new Event('visibilitychange'))
    }, visibility)

    // Dashboard: only the quick part is read again.
    await page.goto(origin)
    await text('model-one').waitFor()
    bodies[OVERVIEW] = overview('model-two')
    const detailReads = hits[DETAILS]
    announce()
    await text('model-two').waitFor()
    assert.equal(hits[DETAILS], detailReads, 'a session change must not read the slow dashboard details')
    announce()
    await page.waitForTimeout(200)
    assert.equal(hits[OVERVIEW], 2, 'the next overview waits')
    console.log('Dashboard overview followed a session change, without the details.')

    // Sessions tab: the new session shows.
    await tab(/Sessions$/)
    await text('first-session').waitFor()
    bodies[LIST] = list(['first-session', 'second-session'])
    announce()
    await text('second-session').waitFor()

    // While a refetch runs, more changes make one more refetch, not one each.
    const before = hits[LIST]
    held = Promise.withResolvers()
    for (let i = 0; i < 5; i++) announce()
    await page.waitForTimeout(200)
    assert.equal(hits[LIST], before + 1, 'one refetch at a time')
    bodies[LIST] = list(['first-session', 'second-session', 'third-session'])
    held.resolve()
    held = null
    await text('third-session').waitFor()
    await page.waitForTimeout(300)
    assert.ok(hits[LIST] <= before + 2, 'changes during a refetch are read together')
    console.log('Session list showed new sessions and read them one round at a time.')

    // Open transcript: the new message shows and the reader stays where they were.
    await text('first-session').click()
    await text('message-59.').waitFor()
    const scroller = page.locator('.fixed.z-50 .overflow-y-auto')
    const position = await scroller.evaluate(element => (element.scrollTop = 200, element.scrollTop))
    assert.ok(position > 0, 'the transcript must be scrollable')
    bodies[TRANSCRIPT] = transcript(61)
    announce()
    await text('message-60.').waitFor({ state: 'attached' })
    assert.equal(await scroller.evaluate(element => element.scrollTop), position)
    console.log('Open transcript showed a new message and kept the reading position.')

    // A hidden page asks for nothing and catches up when it is shown.
    await show('hidden')
    const hidden = { ...hits }
    bodies[TRANSCRIPT] = transcript(62)
    announce()
    await page.waitForTimeout(300)
    assert.deepEqual(hits, hidden, 'a hidden page must not refetch')
    await show('visible')
    await text('message-61.').waitFor({ state: 'attached' })
    console.log('Hidden page waited and caught up when shown.')

    // Search results stay: searching again reads all messages.
    await page.getByRole('button', { name: /Close$/i }).click()
    await page.locator('form input').fill('found')
    await page.locator('form input').press('Enter')
    await text('found-session').waitFor()
    const searches = hits[SEARCH]
    const lists = hits[LIST]
    announce()
    const deadline = Date.now() + 5000
    while (hits[LIST] === lists && Date.now() < deadline) await page.waitForTimeout(20)
    assert.ok(hits[LIST] > lists)
    assert.equal(hits[SEARCH], searches, 'a session change must not search again')
    console.log('Search was not repeated.')
  } finally {
    await browser.close()
  }
}

main().catch(error => {
  console.error(error)
  process.exitCode = 1
})
