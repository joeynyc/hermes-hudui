const assert = require('node:assert/strict')
const path = require('node:path')
const { chromium } = require('playwright')

// Build the frontend first, then run with Playwright and Chromium available:
// node tests/e2e/model-sessions.js [bundle directory (default: frontend/dist)]
// Requests are intercepted before they reach the network; no backend is needed.
const bundle = path.resolve(process.argv[2] || path.join(__dirname, '../../frontend/dist'))
const origin = 'http://127.0.0.1:5173'
const listPath = '/api/model-analytics/sessions'

const session = i => ({
  id: `s${i}`, title: `Session ${i}`, source: 'cli', started_at: null, messages: 1,
  total_tokens: 1, duration_seconds: 0, estimated_cost_usd: 0, actual_cost_usd: 0,
})
const newestFirst = count => Array.from({ length: count }, (_, i) => session(count - i))
const usage = (model, count) => ({
  model, provider: '', sessions: count, messages: 1, api_calls: 0, tool_calls: 0, input_tokens: 1,
  output_tokens: 0, cache_read_tokens: 0, cache_write_tokens: 0, reasoning_tokens: 0,
  estimated_cost_usd: 0, actual_cost_usd: 0, last_used_at: null, supports_tools: false,
  supports_vision: false, supports_reasoning: false, supports_structured_output: false,
  total_tokens: count, avg_tokens_per_session: 1,
})

async function main() {
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM_EXECUTABLE })
  try {
    const page = await browser.newPage({ serviceWorkers: 'block' })
    const lists = []
    let count = 250
    await page.addInitScript(() => {
      sessionStorage.setItem('hud-booted', 'true')
      localStorage.setItem('hermes-hudui-lang', 'en')
    })
    await page.routeWebSocket('**/*', socket => socket.close())
    await page.route('**/*', async route => {
      const url = new URL(route.request().url())
      if (url.origin !== origin) return route.abort()
      if (url.pathname === '/') return route.fulfill({ path: path.join(bundle, 'index.html') })
      if (/^\/assets\/[\w.-]+$/.test(url.pathname)) return route.fulfill({ path: path.join(bundle, url.pathname) })
      if (url.pathname === '/api/model-info') return route.fulfill({ json: { model: 'big', cost_input_per_m: null, cost_output_per_m: null, cost_cache_read_per_m: null } })
      if (url.pathname === '/api/model-analytics') {
        const recent = Number(url.searchParams.get('recent'))
        return route.fulfill({ json: {
          models: [['org/big', count], ['small', 3]].map(([name, n]) => ({ ...usage(name, n), session_details: newestFirst(n).slice(0, recent) })),
          period_days: 30, total_models: 2, total_sessions: count + 3, total_tokens: 1, total_estimated_cost_usd: 0, total_actual_cost_usd: 0,
        } })
      }
      // The test answers list requests itself. Other API requests stay unanswered.
      if (url.pathname === listPath) lists.push({ route, model: url.searchParams.get('model') })
    })
    const nextList = async () => {
      for (let i = 0; !lists.length && i < 200; i++) await page.waitForTimeout(25)
      assert.ok(lists.length, 'The session list was not requested')
      return lists.shift()
    }
    const titles = () => page.locator('td tbody tr td:first-child div:first-child').allInnerTexts()
    const expected = n => newestFirst(n).map(row => row.title)
    const toggle = name => page.getByRole('button', { name: new RegExp(`^\\[[+-]\\] ${name}$`) }).click()

    await page.goto(origin)
    await page.evaluate(() => window.dispatchEvent(new CustomEvent('hud:navigate', { detail: { tab: 'model-info' } })))

    // Everything a small model has comes with the totals: no request.
    await toggle('small')
    assert.deepEqual(await titles(), expected(3))
    await page.waitForTimeout(100)
    assert.equal(lists.length, 0)

    // The newest rows are there while the list request is still unanswered.
    await toggle('org/big')
    assert.deepEqual(await titles(), expected(250).slice(0, 15))
    const first = await nextList()
    assert.equal(first.model, 'org/big')
    await page.getByText('Loading all 250 sessions...').waitFor()

    // A dropped connection keeps those rows, says so, and can be retried.
    await first.route.abort()
    await page.getByRole('alert').waitFor()
    assert.deepEqual(await titles(), expected(250).slice(0, 15))
    await page.getByRole('button', { name: 'Retry' }).click()
    await (await nextList()).route.fulfill({ json: newestFirst(250) })
    await page.getByRole('alert').waitFor({ state: 'detached' })
    // Every session ends up in the page, so nothing shifts between pages and find-in-page sees them all.
    assert.deepEqual(await titles(), expected(250))

    // Reopening after new sessions arrived must not show the list from last time.
    await toggle('org/big')
    count = 251
    await page.waitForTimeout(5100) // past the hook's 5 s deduping, so coming back to 30d refetches
    await page.getByRole('button', { name: '7d', exact: true }).click()
    await page.getByRole('button', { name: '30d', exact: true }).click()
    await page.getByRole('cell', { name: '251', exact: true }).waitFor()
    lists.length = 0
    await toggle('org/big')
    assert.deepEqual(await titles(), expected(251).slice(0, 15))
    await (await nextList()).route.fulfill({ json: newestFirst(251) })
    await page.getByText('Session 1', { exact: true }).waitFor()
    assert.deepEqual(await titles(), expected(251))
    console.log('Expanding a model showed its newest sessions at once and all of them after a retry.')
  } finally {
    await browser.close()
  }
}

main().catch(error => {
  console.error(error)
  process.exitCode = 1
})
