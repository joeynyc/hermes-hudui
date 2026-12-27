const assert = require('node:assert/strict')
const path = require('node:path')
const { chromium } = require('playwright')

// Build the frontend first, then run with Playwright and Chromium available:
// node tests/e2e/replay-timeline-renders.js [bundle directory (default: frontend/dist)]
// Requests are intercepted before they reach the network; no backend is needed.
const bundle = path.resolve(process.argv[2] || path.join(__dirname, '../../frontend/dist'))
const origin = 'http://127.0.0.1:5173'

const run = id => ({
  replay_id: `replay_${id}`, source_session_id: id, title: `Run ${id}`,
  status: 'success', redaction_status: 'not_scanned', hashes: {},
  counts: { tool_calls: 0, messages: 1, skills_used: 0 },
})
const event = (id, index) => ({
  event_id: `${id}-${index}`, replay_id: `replay_${id}`, type: 'prompt', status: 'info',
  title: `Event ${id}-${index}`, summary: `Summary ${id}-${index}`, raw_content: `Content ${id}-${index}`,
})
const detail = (id, indexes = [0, 1, 2, 3, 4]) => ({
  run: run(id), events: indexes.map(index => event(id, index)), artifacts: [], receipt: null, missing_data: [],
})
const bodies = {
  '/api/replay/runs': { runs: [run('one'), run('two')] },
  '/api/replay/runs/one': detail('one'),
  '/api/replay/runs/two': detail('two'),
  '/api/replay/settings': { export_dir: 'synthetic' },
  '/api/replay/remote': { settings: {}, git_available: true },
  '/api/replay/skills': { skills: [] },
  '/api/replay/gallery': { entries: [] },
}

async function main() {
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM_EXECUTABLE })
  try {
    const page = await browser.newPage({ serviceWorkers: 'block' })

    await page.addInitScript(() => {
      sessionStorage.setItem('hud-booted', 'true')
      localStorage.setItem('hermes-hudui-lang', 'en')
      // React stores an element's current props on it, and a render makes new ones
      const props = node => node[Object.keys(node).find(key => key.startsWith('__reactProps$'))]
      const eventButtons = () => [...document.querySelectorAll('button')].filter(node => node.textContent.includes('Redaction: '))
      let before
      window.markRenders = () => { before = new Map(eventButtons().map(node => [node, props(node)])) }
      window.countRenders = () => eventButtons().filter(node => before.get(node) !== props(node)).length
    })
    await page.routeWebSocket('**/ws', () => {})
    await page.route('**/*', async route => {
      const url = new URL(route.request().url())
      if (url.origin !== origin) return route.abort()
      const { pathname } = url
      if (pathname === '/') return route.fulfill({ path: path.join(bundle, 'index.html') })
      if (/^\/assets\/[\w.-]+$/.test(pathname)) return route.fulfill({ path: path.join(bundle, pathname) })
      return bodies[pathname]
        ? route.fulfill({ json: bodies[pathname] })
        : route.fulfill({ status: 503, body: 'synthetic outage' })
    })

    const tab = name => page.getByTestId('top-tabs').getByRole('button', { name }).click()
    const title = name => page.getByText(`Event ${name}`, { exact: true })
    const content = name => page.locator('pre', { hasText: `Content ${name}` })
    const mark = () => page.evaluate(() => window.markRenders())
    const renders = () => page.evaluate(() => window.countRenders())

    await page.clock.install()
    await page.goto(origin)
    await tab(/Replay$/)
    await title('one-4').waitFor()

    await mark()
    await page.getByPlaceholder('Search sessions, IDs, models').pressSequentially('run')
    await page.getByRole('button', { name: /^Run one/ }).waitFor()
    assert.equal(await renders(), 0, 'typing in the run search must not render the events')
    await title('one-1').click()
    await content('one-1').waitFor()
    assert.equal(await renders(), 1, 'opening an event must render only that event')
    console.log('Typing rendered no event, opening one event rendered one.')

    // The poll brings new data: the open event stays open, also after it was gone.
    const poll = async (body, check) => {
      bodies['/api/replay/runs/one'] = body
      await page.clock.runFor(31000)
      await check()
    }
    await poll({ ...detail('one'), events: detail('one').events.map(item => ({ ...item, summary: `New ${item.summary}` })) },
      () => page.getByText('New Summary one-1', { exact: true }).waitFor())
    assert.equal(await content('one-1').count(), 1, 'an open event stays open when its data changes')
    await poll(detail('one', [0, 2, 3, 4, 5]), () => title('one-5').waitFor())
    assert.equal(await title('one-1').count(), 0)
    await poll(detail('one'), () => title('one-1').waitFor())
    assert.equal(await content('one-1').count(), 1, 'an event that comes back is still open')
    assert.equal(await page.locator('pre').count(), 1, 'no other event opened')

    await page.getByRole('button', { name: /^Run two/ }).click()
    await title('two-4').waitFor()
    assert.equal(await page.locator('pre').count(), 0, 'another run starts with its events closed')
    await page.getByRole('button', { name: /^Run one/ }).click()
    await title('one-4').waitFor()
    assert.equal(await content('one-1').count(), 1, 'going back to a run shows what was open')
    await title('one-1').click()
    await content('one-1').waitFor({ state: 'detached' })
    console.log('Open events survived refreshes and switching runs.')
  } finally {
    await browser.close()
  }
}

main().catch(error => {
  console.error(error)
  process.exitCode = 1
})
