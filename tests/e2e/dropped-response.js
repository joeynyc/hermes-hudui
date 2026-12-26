const assert = require('node:assert/strict')
const path = require('node:path')
const { chromium } = require('playwright')

// Build the frontend first, then run with Playwright and Chromium available:
// node tests/e2e/dropped-response.js [bundle directory (default: frontend/dist)]
// Requests are intercepted before they reach the network; no backend is needed.
const bundle = path.resolve(process.argv[2] || path.join(__dirname, '../../frontend/dist'))
const origin = 'http://127.0.0.1:5173'
const skill = (name, category) => ({ name, category, description: '', path: `skills/${category}/${name}/SKILL.md`, modified_at: '2026-01-01T00:00:00', file_size: 1, is_custom: false })
const replies = {
  '/api/sessions': { sessions: [{ id: 'synthetic', source: 'cli', title: 'Synthetic Session', message_count: 1, tool_call_count: 0 }], daily_stats: [] },
  '/api/sessions/synthetic/messages': { title: 'Synthetic Session', messages: [{ id: 1, role: 'assistant', content: '**synthetic answer**', token_count: 0 }] },
  '/api/skills': { total: 2, custom_count: 0, category_counts: { first: 1, second: 1 }, recently_modified: [] },
  '/api/skills/category?name=first': [skill('first-skill', 'first')],
  '/api/skills/category?name=second': [skill('second-skill', 'second')],
}

async function main() {
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM_EXECUTABLE })
  try {
    const page = await browser.newPage({ serviceWorkers: 'block' })
    const pageErrors = []
    page.on('pageerror', error => pageErrors.push(error.message))
    const dropped = new Set()
    await page.addInitScript(() => {
      sessionStorage.setItem('hud-booted', 'true')
      localStorage.setItem('hermes-hudui-lang', 'en')
    })
    await page.routeWebSocket('**/*', socket => socket.close())

    // The first request for each reply and for the markdown renderer is lost.
    await page.route('**/*', async route => {
      const url = new URL(route.request().url())
      if (url.origin !== origin) return route.abort()
      if (url.pathname === '/') return route.fulfill({ path: path.join(bundle, 'index.html') })
      const key = url.pathname === '/api/skills/category' ? url.pathname + url.search : url.pathname
      if ((replies[key] || /MessageBubble.*\.js$/.test(key)) && !dropped.has(key)) {
        dropped.add(key)
        return route.abort('connectionreset')
      }
      if (replies[key]) return route.fulfill({ json: replies[key] })
      if (/^\/assets\/[\w.-]+$/.test(key)) return route.fulfill({ path: path.join(bundle, key) })
      return route.fulfill({ status: 404 })
    })

    const openTab = tab => page.evaluate(tab => window.dispatchEvent(new CustomEvent('hud:navigate', { detail: { tab } })), tab)
    await page.goto(origin)
    await page.getByTestId('top-tabs').waitFor()

    await openTab('sessions')
    await page.getByRole('button', { name: /Synthetic Session/ }).click()
    await page.getByText('**synthetic answer**', { exact: true }).waitFor()
    await page.getByRole('button', { name: /Close$/i }).click()
    console.log('Sessions recovered; the transcript opened as plain text without its renderer.')

    await openTab('skills')
    await page.getByRole('button', { name: /first/ }).click()
    await page.getByText('first-skill', { exact: true }).waitFor()
    await page.getByRole('button', { name: /second/ }).click()
    assert.equal(await page.getByText('first-skill', { exact: true }).count(), 0, 'Skills of the previous category must not stay under the new title')
    await page.getByText('second-skill', { exact: true }).waitFor()
    console.log('Skills recovered; a category never showed the skills of another one.')

    assert.equal(dropped.size, Object.keys(replies).length + 1)
    assert.deepEqual(pageErrors, [])
  } finally {
    await browser.close()
  }
}

main().catch(error => {
  console.error(error)
  process.exitCode = 1
})
