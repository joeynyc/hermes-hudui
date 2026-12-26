const assert = require('node:assert/strict')
const path = require('node:path')
const { chromium } = require('playwright')

// Build the frontend first, then run with Playwright and Chromium available:
// node tests/e2e/live-updates.js [bundle directory (default: frontend/dist)]
// Requests are intercepted before they reach the network; no backend is needed.
const bundle = path.resolve(process.argv[2] || path.join(__dirname, '../../frontend/dist'))
const origin = 'http://127.0.0.1:5173'

// What the server announces for each file (see backend/file_watcher.py)
const MEMORY = ['memory']
const USER = ['user', 'memory']
const CONFIG = ['config', 'profiles', 'health']
const LOG = ['health', 'gateway', 'sudo']

const section = texts => ({
  entries: texts.map(text => ({ text, category: 'note', char_count: text.length })),
  entry_count: texts.length, total_chars: 10, max_chars: 2200, count_by_category: {},
})
const dashboard = { state: { config: { model: 'synthetic' } } }
const bodies = {
  '/api/dashboard': dashboard,
  '/api/dashboard/overview': dashboard,
  '/api/dashboard/details': { health: { services: [] } },
  '/api/actions/gateway-restart/status': { lines: [], exit_code: null },
  '/api/actions/hermes-update/status': { lines: [], exit_code: null },
  '/api/providers': { providers: [], warnings: [] },
  '/api/sudo': { config: {}, stats: {}, recent_commands: [] },
  '/api/memory': { memory: section(['first', 'second', 'third']), user: section(['someone']) },
}

async function main() {
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM_EXECUTABLE })
  try {
    const page = await browser.newPage({ serviceWorkers: 'block' })
    const hits = {}
    let socket

    page.setDefaultTimeout(5000)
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
      return route.fulfill({ json: bodies[pathname] || {} })
    })

    const tab = name => page.getByTestId('top-tabs').getByRole('button', { name }).click()
    const changed = types => socket.send(JSON.stringify({ type: 'data_changed', data_types: types }))
    const refetches = async (pathname, types) => {
      const before = hits[pathname]
      changed(types)
      const deadline = Date.now() + 2000
      while (hits[pathname] === before && Date.now() < deadline) await page.waitForTimeout(20)
      return hits[pathname] - before
    }
    const text = value => page.getByText(value, { exact: true })

    await page.goto(origin)
    await tab(/Memory$/)
    await text('first').waitFor()

    // An open editor and a half-written new entry survive the refresh, also when
    // the entry being edited was changed on disk.
    const row = page.locator('div.group', { hasText: 'second' })
    await row.hover()
    await row.getByRole('button', { name: 'Edit' }).click()
    const editor = page.locator('div.group textarea')
    await page.getByRole('button', { name: /^\+/ }).first().click()
    const added = page.locator('textarea:not(div.group textarea)')
    await added.fill('half-written entry')
    await editor.fill('half-typed edit')
    bodies['/api/memory'] = { memory: section(['zero', 'first', 'second, rewritten', 'third', 'fourth']), user: section(['someone']) }
    assert.equal(await refetches('/api/memory', MEMORY), 1, 'a MEMORY.md change refetches the Memory tab')
    await text('second, rewritten').waitFor()
    assert.equal(await editor.inputValue(), 'half-typed edit')
    assert.equal(await added.inputValue(), 'half-written entry')
    assert.equal(await editor.evaluate(element => element === document.activeElement), true, 'the editor keeps focus')

    await page.locator('div.group', { has: page.locator('textarea') }).getByRole('button', { name: 'Cancel' }).click()
    assert.equal(await text('second').count(), 0, 'the outdated entry goes away with its editor')
    assert.ok(await refetches('/api/memory', USER) > 0, 'a USER.md change refetches the Memory tab')
    console.log('Memory followed file changes and kept the text being typed.')

    // The other tabs that show values from config.yaml
    for (const [name, pathname] of [
      [/Providers$/, '/api/providers'],
      [/Model$/, '/api/model-info'],
      [/Gateway$/, '/api/gateway'],
      [/Sudo$/, '/api/sudo'],
    ]) {
      const response = page.waitForResponse(res => new URL(res.url()).pathname === pathname)
      await tab(name)
      await (await response).finished()
      await page.waitForTimeout(100)
      assert.ok(await refetches(pathname, CONFIG) > 0, `a config.yaml change refetches ${pathname}`)
    }
    const before = hits['/api/sudo']
    changed(LOG)
    await page.waitForTimeout(300)
    assert.equal(hits['/api/sudo'], before, 'log lines must not refetch /api/sudo')
    console.log('Providers, Model, Gateway and Sudo followed config.yaml.')
  } finally {
    await browser.close()
  }
}

main().catch(error => {
  console.error(error)
  process.exitCode = 1
})
