const assert = require('node:assert/strict')
const path = require('node:path')
const { chromium } = require('playwright')

// Build the frontend first, then run with Playwright and Chromium available:
// node tests/e2e/dashboard-overview-first.js [bundle directory (default: frontend/dist)]
// Requests are intercepted before they reach the network; no backend is needed.
const bundle = path.resolve(process.argv[2] || path.join(__dirname, '../../frontend/dist'))
const origin = 'http://127.0.0.1:5173'
const OVERVIEW = '/api/dashboard/overview'
const DETAILS = '/api/dashboard/details'

const overview = model => ({
  state: {
    config: { model },
    sessions: { total_sessions: 3, total_messages: 30, total_tool_calls: 7, daily_stats: [{ date: '2026-01-01', messages: 30 }] },
    skills: { total: 1, recently_modified: [{ name: 'synthetic-skill' }] },
  },
  health: { keys: [{ name: 'SYNTHETIC_KEY', present: true }] },
  cron: { jobs: [{ id: 'job', name: 'synthetic-job', enabled: true }] },
  snapshots: [],
})
const details = (label, extra) => ({
  health: { services: ['one', 'two', 'three'].map(name => ({ name: `service-${name}` })) },
  projects: { projects: [] },
  corrections: { total: 0 },
  tool_usage: { terminal: 7 },
  executive_summary: { model: { top_model: label }, actions: [] },
  ...extra,
})
// The largest and the smallest content must both fit the space kept for them.
const full = label => details(label, {
  projects: { projects: [{ name: 'synthetic-project', is_git: true, dirty_files: 2 }] },
  corrections: { total: 4 },
  tool_usage: { terminal: 7, patch: 6, browser: 5, memory: 4, todo: 3, search: 2 },
  executive_summary: {
    model: { top_model: label },
    spend: { top_session: { title: 'Synthetic session', cost_usd: 1 } },
    actions: [1, 2, 3, 4, 5, 6].map(n => ({ source: 'health', label: `action-${n}`, severity: 'warning' })),
  },
})

async function main() {
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM_EXECUTABLE })
  try {
    for (const width of [1280, 390]) {
      const page = await browser.newPage({ serviceWorkers: 'block', viewport: { width, height: 900 } })
      const bodies = { [OVERVIEW]: overview('model-one') }
      const hits = { [OVERVIEW]: 0, [DETAILS]: 0 }
      let held = null
      let socket
      await page.addInitScript(() => {
        sessionStorage.setItem('hud-booted', 'true')
        localStorage.setItem('hermes-hudui-lang', 'en')
      })
      await page.routeWebSocket('**/ws', ws => { socket = ws })
      await page.route('**/*', async route => {
        const url = new URL(route.request().url())
        if (url.origin !== origin) return route.abort()
        if (url.pathname === '/') return route.fulfill({ path: path.join(bundle, 'index.html') })
        if (/^\/assets\/[\w.-]+$/.test(url.pathname)) return route.fulfill({ path: path.join(bundle, url.pathname) })
        hits[url.pathname]++
        if (url.pathname === DETAILS && held) await held.promise
        return bodies[url.pathname]
          ? route.fulfill({ json: bodies[url.pathname] })
          : route.fulfill({ status: 503, body: 'synthetic outage' })
      })
      const hold = () => { held = Promise.withResolvers() }
      const release = () => { held.resolve(); held = null }
      const text = value => page.getByText(value, { exact: false }).first()
      const panels = () => page.locator('.hud-panel').evaluateAll(nodes => nodes.map(node => {
        const { x, y } = node.getBoundingClientRect()
        return [node.firstElementChild.textContent, Math.round(x), Math.round(y)]
      }))

      // The overview fails: say so and offer Retry.
      const working = bodies[OVERVIEW]
      delete bodies[OVERVIEW]
      const retry = page.getByRole('button', { name: 'Retry' })
      await page.goto(origin)
      await retry.waitFor({ timeout: 5000 })
      assert.equal(hits[DETAILS], 0)

      // The page shows while the slow request is still running.
      bodies[OVERVIEW] = working
      hold()
      await retry.click()
      await text('model-one').waitFor({ timeout: 5000 })
      await text('synthetic-job').waitFor()
      const places = await panels()

      // It fails: a clear message and Retry, no endless placeholder, and nothing moves.
      release()
      await retry.waitFor()
      assert.equal(await page.getByText('…').count(), 0)
      assert.deepEqual(await panels(), places)

      // Retry fills everything in, with as much or as little content as there is.
      bodies[DETAILS] = full('top-one')
      await retry.click()
      await text('action-5').waitFor()
      await text('synthetic-project').waitFor()
      assert.equal(await retry.count(), 0)
      assert.deepEqual(await panels(), places)

      // One change message refreshes both requests and keeps the old data on screen meanwhile.
      const before = { ...hits }
      bodies[OVERVIEW] = overview('model-two')
      bodies[DETAILS] = details('top-two')
      hold()
      socket.send(JSON.stringify({ type: 'data_changed', data_types: ['skills'] }))
      await text('model-two').waitFor()
      assert.equal(await text('top-one').isVisible(), true)
      release()
      await text('top-two').waitFor()
      await text('No active projects').waitFor()
      assert.deepEqual(await panels(), places)
      assert.equal(hits[OVERVIEW], before[OVERVIEW] + 1)
      assert.equal(hits[DETAILS], before[DETAILS] + 1)

      // Hidden: no requests for a change, then one of each when shown again.
      const visibility = value => page.evaluate(value => {
        Object.defineProperty(document, 'visibilityState', { configurable: true, value })
        document.dispatchEvent(new Event('visibilitychange'))
      }, value)
      await visibility('hidden')
      bodies[DETAILS] = details('top-three')
      socket.send(JSON.stringify({ type: 'data_changed', data_types: ['skills'] }))
      await page.waitForTimeout(200)
      assert.equal(hits[OVERVIEW] + hits[DETAILS], before[OVERVIEW] + before[DETAILS] + 2)
      await visibility('visible')
      await text('top-three').waitFor()
      assert.equal(hits[OVERVIEW], before[OVERVIEW] + 2)
      assert.equal(hits[DETAILS], before[DETAILS] + 2)
      await page.close()
    }
    console.log('Dashboard showed the overview first, then the details, without moving a panel.')
  } finally {
    await browser.close()
  }
}

main().catch(error => {
  console.error(error)
  process.exitCode = 1
})
