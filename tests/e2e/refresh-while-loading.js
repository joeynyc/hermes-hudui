const assert = require('node:assert/strict')
const path = require('node:path')
const { chromium } = require('playwright')

// Build the frontend first, then run with Playwright and Chromium available:
// node tests/e2e/refresh-while-loading.js [bundle directory (default: frontend/dist)]
// Requests are intercepted before they reach the network; no backend is needed.
const bundle = path.resolve(process.argv[2] || path.join(__dirname, '../../frontend/dist'))
const origin = 'http://127.0.0.1:5173'
const SEED = 20261226

const deferred = () => {
  let resolve
  const promise = new Promise(done => { resolve = done })
  return { promise, resolve }
}

async function main() {
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM_EXECUTABLE })
  try {
    const context = await browser.newContext({ serviceWorkers: 'block' })
    await context.addInitScript(() => {
      sessionStorage.setItem('hud-booted', 'true')
      localStorage.setItem('hermes-hudui-lang', 'en')
    })

    // Each dashboard request reads the version when it starts, as the server
    // does, and waits until `respond` lets it finish.
    async function open(respond) {
      const page = await context.newPage()
      const state = { version: 1, requests: 0, running: 0, mostRunning: 0 }
      await page.clock.install()
      await page.routeWebSocket('**/ws', ws => { state.socket = ws })
      await page.route('**/*', async route => {
        const url = new URL(route.request().url())
        if (url.origin !== origin) return route.abort()
        if (url.pathname === '/') return route.fulfill({ path: path.join(bundle, 'index.html') })
        if (/^\/assets\/[\w.-]+$/.test(url.pathname)) return route.fulfill({ path: path.join(bundle, url.pathname) })
        if (url.pathname === '/api/dashboard/details') return route.fulfill({ json: { health: { services: [] } } })
        // The page's first request, whether the dashboard is loaded whole or in two parts
        if (!['/api/dashboard', '/api/dashboard/overview'].includes(url.pathname)) return route.fulfill({ status: 503, body: 'synthetic outage' })
        const model = `model-v${state.version}-end`
        state.requests++
        state.mostRunning = Math.max(state.mostRunning, ++state.running)
        const ok = await respond(state.requests)
        state.running--
        return ok
          ? route.fulfill({ json: { state: { config: { model } } } })
          : route.fulfill({ status: 503, body: 'synthetic outage' })
      })
      state.page = page
      state.change = () => {
        state.version++
        state.socket.send(JSON.stringify({ type: 'data_changed', data_types: ['skills'] }))
      }
      state.shows = version => page.getByText(`model-v${version}-end`).waitFor({ timeout: 5000 })
      state.requested = async count => {
        const deadline = Date.now() + 5000
        while (state.requests < count && Date.now() < deadline) await page.waitForTimeout(10)
        await page.waitForTimeout(50)
        assert.equal(state.requests, count, 'dashboard requests')
      }
      await page.goto(origin)
      while (!state.socket) await page.waitForTimeout(10)
      return state
    }

    // Changes during a request neither discard its response nor get lost.
    const answers = [1, 2, 3, 4].map(deferred)
    const live = await open(count => answers[count - 1].promise)
    await live.requested(1)
    live.change()
    live.change()
    await live.page.waitForTimeout(100)
    assert.equal(live.requests, 1, 'a change must not overtake a running request')
    answers[0].resolve(true)
    await live.shows(1)
    await live.requested(2)
    live.change()
    answers[1].resolve(false)
    await live.requested(3)
    answers[2].resolve(true)
    await live.shows(4)
    await live.page.waitForTimeout(100)
    assert.equal(live.requests, 3, 'one refetch for all changes during a request')
    await live.page.close()
    console.log('A slow response was shown, then one refetch brought the latest change, also after a failure.')

    // A request that never answers is asked once more, but only after a change.
    const dead = await open(count => count === 1 ? new Promise(() => {}) : true)
    await dead.requested(1)
    await dead.page.clock.runFor(25000)
    assert.equal(dead.requests, 1, 'a slow request alone must not be repeated')
    dead.change()
    await dead.page.waitForTimeout(100)
    await dead.page.clock.runFor(17000)
    assert.equal(dead.requests, 1)
    await dead.page.clock.runFor(1500)
    await dead.shows(2)
    await dead.page.close()
    console.log('A dead request was replaced after a change.')

    // Whatever the timing, the last change ends up on screen.
    let seed = SEED
    const random = () => {
      seed = (seed * 1103515245 + 12345) % 2147483648
      return seed / 2147483648
    }
    for (let round = 0; round < 25; round++) {
      const slowest = [5, 40, 150][round % 3]
      let changing = true
      const run = await open(async () => {
        await new Promise(resolve => setTimeout(resolve, random() * slowest))
        return !changing || random() > 0.2
      })
      for (let change = 0; change < 12; change++) {
        await run.page.waitForTimeout(random() * 60)
        run.change()
      }
      changing = false
      await run.shows(run.version) // well before the 30 s poll could hide a lost change
      assert.equal(run.mostRunning, 1, 'live refreshes must not pile up')
      await run.page.close()
    }
    console.log('25 random orders of changes and responses all ended on the last change.')
  } finally {
    await browser.close()
  }
}

main().catch(error => {
  console.error(error)
  process.exitCode = 1
})
