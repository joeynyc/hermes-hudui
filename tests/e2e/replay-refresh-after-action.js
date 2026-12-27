const assert = require('node:assert/strict')
const path = require('node:path')
const { chromium } = require('playwright')

// Build the frontend first, then run with Playwright and Chromium available:
// node tests/e2e/replay-refresh-after-action.js [bundle directory (default: frontend/dist)]
// Requests are intercepted before they reach the network; no backend is needed
// and nothing is published.
const bundle = path.resolve(process.argv[2] || path.join(__dirname, '../../frontend/dist'))
const origin = 'http://127.0.0.1:5173'

const run = {
  replay_id: 'replay_synthetic', source_session_id: 'synthetic', title: 'Synthetic run',
  status: 'success', redaction_status: 'not_scanned', hashes: {},
  counts: { tool_calls: 0, messages: 1, skills_used: 0 },
}
const bodies = {
  '/api/replay/runs': { runs: [run] },
  '/api/replay/runs/synthetic': { run, events: [], artifacts: [], receipt: null, missing_data: [] },
  '/api/replay/settings': { export_dir: 'synthetic' },
  '/api/replay/remote': { settings: {}, git_available: true },
}
const runPath = '/api/replay/runs/synthetic'
const skills = '/api/replay/skills'
const gallery = '/api/replay/gallery'

// Each button, its request, and the only panels it may refetch
const actions = [
  ['Scan redactions', 'POST', '/redact/scan', []],
  ['JSON', 'POST', '/export/json', [skills]],
  ['Markdown', 'POST', '/export/markdown', [skills]],
  ['HTML', 'POST', '/export/html', [skills]],
  ['Fork JSON', 'POST', '/fork', [gallery, skills]],
  ['Default PNG', 'POST', '/share-card', [skills]],
  ['Landscape PNG', 'POST', '/share-card', [skills]],
  ['Square PNG', 'POST', '/share-card', [skills]],
  ['Story PNG', 'POST', '/share-card', [skills]],
  ['Clip', 'POST', '/clip', [skills]],
  ['Record View', 'POST', '/view', [gallery]],
  ['Publish', 'POST', '/publish', [gallery, skills]],
  ['Unpublish', 'DELETE', '/publish', [gallery]],
]

async function main() {
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM_EXECUTABLE })
  try {
    const page = await browser.newPage({ serviceWorkers: 'block' })
    let requests = []
    let published = false
    let failing = false

    await page.addInitScript(() => {
      sessionStorage.setItem('hud-booted', 'true')
      localStorage.setItem('hermes-hudui-lang', 'en')
      // Without the 30-second poll, only the action itself can refresh a panel
      const { setTimeout } = window
      window.setTimeout = (callback, ms, ...args) => ms >= 30000 ? 0 : setTimeout(callback, ms, ...args)
    })
    await page.routeWebSocket('**/ws', () => {})
    await page.route('**/*', async route => {
      const request = route.request()
      const url = new URL(request.url())
      if (url.origin !== origin) return route.abort()
      const { pathname } = url
      if (pathname === '/') return route.fulfill({ path: path.join(bundle, 'index.html') })
      if (/^\/assets\/[\w.-]+$/.test(pathname)) return route.fulfill({ path: path.join(bundle, pathname) })
      requests.push(`${request.method()} ${pathname}`)
      if (pathname.startsWith(`${runPath}/`)) {
        if (failing) return route.fulfill({ status: 500, body: 'synthetic failure' })
        if (pathname.endsWith('/publish')) published = request.method() === 'POST'
        return route.fulfill({ json: { ok: true, export_path: 'synthetic' } })
      }
      if (pathname === skills) return route.fulfill({ json: { skills: [] } })
      if (pathname === gallery) {
        return route.fulfill({
          json: { entries: published ? [{ manifest_path: 'm', title: 'Entry in the gallery' }] : [] },
        })
      }
      return bodies[pathname]
        ? route.fulfill({ json: bodies[pathname] })
        : route.fulfill({ status: 503, body: 'synthetic outage' })
    })

    const entry = page.getByText('Entry in the gallery')
    const click = name => page.getByRole('button', { name, exact: true }).click()

    await page.goto(origin)
    await page.getByTestId('top-tabs').getByRole('button', { name: /Replay$/ }).click()
    await page.getByText('No locally published replays yet.').waitFor()

    for (const [name, method, action, panels] of actions) {
      requests = []
      await click(name)
      await page.getByText(`${name} created: synthetic`).waitFor()
      if (name === 'Publish') await entry.waitFor({ timeout: 5000 })
      if (name === 'Unpublish') await entry.waitFor({ state: 'detached', timeout: 5000 })
      await page.waitForTimeout(100)
      assert.deepEqual(
        requests.slice().sort(),
        [`${method} ${runPath}${action}`, ...panels.map(panel => `GET ${panel}`)].sort(),
        `requests after ${name}`,
      )
    }
    console.log('Each action refetched exactly the panels it can change.')
    console.log('A published replay appeared in the gallery, and left it when unpublished.')

    failing = true
    requests = []
    await click('Publish')
    await page.getByText(/Publish failed/).waitFor()
    await page.waitForTimeout(100)
    assert.deepEqual(requests, [`POST ${runPath}/publish`])
    console.log('A failed action refetched nothing.')
  } finally {
    await browser.close()
  }
}

main().catch(error => {
  console.error(error)
  process.exitCode = 1
})
