const assert = require('node:assert/strict')
const path = require('node:path')
const { chromium } = require('playwright')

// Build the frontend first, then run with Playwright and Chromium available:
// node tests/e2e/tab-open.js [bundle directory (default: frontend/dist)]
// Requests are intercepted before they reach the network; no backend is needed.
const bundle = path.resolve(process.argv[2] || path.join(__dirname, '../../frontend/dist'))
const origin = 'http://127.0.0.1:5173'

async function main() {
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM_EXECUTABLE })
  try {
    // Short viewport, so that even the panels' own loading states scroll.
    const page = await browser.newPage({ serviceWorkers: 'block', viewport: { width: 1280, height: 110 } })
    const release = {}
    const held = Object.fromEntries(['Memory', 'Skills'].map(name => [name, new Promise(done => { release[name] = done })]))
    await page.addInitScript(() => {
      sessionStorage.setItem('hud-booted', 'true')
      localStorage.setItem('hermes-hudui-lang', 'en')
    })
    await page.routeWebSocket('**/*', socket => socket.close())
    await page.route('**/*', async route => {
      const url = new URL(route.request().url())
      if (url.origin !== origin) return route.abort()
      if (url.pathname === '/') return route.fulfill({ path: path.join(bundle, 'index.html') })
      // API requests stay unanswered: the panels keep showing their own loading state.
      if (!/^\/assets\/[\w.-]+$/.test(url.pathname)) return
      await held[url.pathname.match(/\/(\w+)Panel-.*\.js$/)?.[1]]
      return route.fulfill({ path: path.join(bundle, url.pathname) })
    })

    await page.goto(origin)
    const tab = name => page.getByTestId('top-tabs').getByRole('button', { name: new RegExp(`${name}$`) })
    const highlighted = async name => await tab(name).evaluate(node => node.style.color) === 'var(--hud-primary)'
    const grid = page.locator('div.grid.gap-2.p-2').first()
    const isGrid = columns => grid.evaluate((node, columns) => node.classList.contains(columns), columns)
    const loading = page.getByText('Loading…', { exact: true })
    await grid.waitFor()
    // Stand-in for tall content that survives the switch.
    await grid.evaluate(node => { node.style.minHeight = '2000px'; node.parentElement.scrollTop = 500 })

    // While a chunk is held back the new tab is highlighted and the loading text replaces the old panel.
    await tab('Memory').click()
    assert.equal(await highlighted('Memory'), true)
    await loading.waitFor()
    assert.equal(await grid.innerText(), 'Loading…')
    // The new layout must wait for its panel: seeing it here means React committed the Suspense
    // fallback, after which it holds every fast panel back for 300 ms.
    assert.equal(await isGrid('lg:grid-cols-3'), true)

    // A newer click wins, whichever chunk arrives first.
    await tab('Skills').click()
    assert.equal(await highlighted('Skills'), true)
    const memoryLoaded = page.waitForResponse(/MemoryPanel/)
    release.Memory()
    await memoryLoaded
    assert.equal(await loading.isVisible(), true)
    release.Skills()
    await loading.waitFor({ state: 'detached' })
    assert.equal(await isGrid('lg:grid-cols-[2fr_1fr]'), true)
    assert.equal(await highlighted('Skills'), true)
    assert.equal(await grid.evaluate(node => node.parentElement.scrollTop), 0, 'A first open must start at the top')
    console.log('Tab open showed the highlight and loading text at once and ended on the last tab clicked.')
  } finally {
    await browser.close()
  }
}

main().catch(error => {
  console.error(error)
  process.exitCode = 1
})
