const assert = require('node:assert/strict')
const path = require('node:path')
const { chromium } = require('playwright')

// Build the frontend first, then run with Playwright and Chromium available:
// node tests/e2e/chat-opens-at-newest.js [bundle directory (default: frontend/dist)]
// Requests are intercepted before they reach the network; no backend is needed.
//
// Opening a chat or switching to it must show its newest message in the very
// first frame, not after scrolling there through the whole history.
const bundle = path.resolve(process.argv[2] || path.join(__dirname, '../../frontend/dist'))
const origin = 'http://127.0.0.1:5173'
const chat = id => ({ id, title: `Chat ${id}`, backend_type: 'cli', is_active: true })
const sessions = ['long', 'short', 'longer'].map(chat)
const history = (id, length) => Array.from({ length }, (_, index) => ({
  id: `${id}-${index}`,
  role: index % 2 ? 'assistant' : 'user',
  parts: [{ type: 'text', text: index === length - 1 ? `newest in ${id}` : `message ${index}\n\n${'word '.repeat(150)}` }],
}))

async function main() {
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM_EXECUTABLE })
  try {
    const context = await browser.newContext({ serviceWorkers: 'block' })
    let sendDiagnostics
    const diagnostics = new Promise(resolve => { sendDiagnostics = resolve })
    await context.routeWebSocket('**/*', socket => socket.close())
    await context.route('**/*', async route => {
      const url = new URL(route.request().url())
      if (url.origin !== origin) return route.abort()
      const pathname = url.pathname
      if (pathname === '/') return route.fulfill({ path: path.join(bundle, 'index.html') })
      if (/^\/assets\/[\w.-]+$/.test(pathname)) return route.fulfill({ path: path.join(bundle, pathname) })
      if (pathname === '/api/chat/available') return route.fulfill({ json: { available: true } })
      if (pathname === '/api/chat/sessions') return route.fulfill({ json: sessions })
      if (pathname.endsWith('/composer')) {
        await diagnostics
        return route.fulfill({ json: { model: 'synthetic', status: 'complete', recent_runs: 1 } })
      }
      return route.fulfill({ status: 404 })
    })
    await context.addInitScript(({ sessions, histories }) => {
      localStorage.setItem('hud-booted', 'true')
      localStorage.setItem('hermes-hudui-lang', 'en')
      localStorage.setItem('hud-chat-sessions', JSON.stringify(sessions))
      for (const [id, messages] of histories) localStorage.setItem(`hud-chat-msgs-${id}`, JSON.stringify(messages))
      // Distance to the bottom in the first frame that contains each newest message
      window.firstFrame = {}
      const watch = () => {
        for (const text of document.querySelectorAll('.prose-hud p')) {
          const id = /^newest in (\w+)$/.exec(text.textContent)?.[1]
          if (!id || id in window.firstFrame) continue
          const thread = text.closest('.overflow-y-auto')
          window.firstFrame[id] = Math.round(thread.scrollHeight - thread.scrollTop - thread.clientHeight)
        }
        requestAnimationFrame(watch)
      }
      requestAnimationFrame(watch)
    }, { sessions, histories: [['long', history('long', 30)], ['short', history('short', 2)], ['longer', history('longer', 60)]] })

    const page = await context.newPage()
    page.setDefaultTimeout(5000)
    const firstFrame = async id => {
      await page.waitForFunction(id => id in window.firstFrame, id)
      return page.evaluate(id => window.firstFrame[id], id)
    }
    await page.goto(origin)
    await page.getByTestId('top-tabs').getByRole('button', { name: /Chat$/ }).click()
    assert.ok(await firstFrame('long') <= 1, 'opening the tab starts away from the newest message')

    // The diagnostics row takes height from the thread once it has loaded
    sendDiagnostics()
    await page.getByText('First Token').waitFor()
    await page.waitForFunction(() => {
      const thread = document.querySelector('.prose-hud').closest('.overflow-y-auto')
      return thread.scrollHeight - thread.scrollTop - thread.clientHeight <= 1
    }).catch(() => assert.fail('the diagnostics row covers the newest message'))

    for (const id of ['short', 'longer']) {
      await page.getByRole('button', { name: `Chat ${id} ` }).click()
      assert.ok(await firstFrame(id) <= 1, `switching to the ${id} chat starts away from its newest message`)
    }
    console.log('Chats open at their newest message.')
  } finally {
    await browser.close()
  }
}

main().catch(error => {
  console.error(error)
  process.exitCode = 1
})
