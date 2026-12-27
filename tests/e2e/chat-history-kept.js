const assert = require('node:assert/strict')
const path = require('node:path')
const { chromium } = require('playwright')

// Build the frontend first, then run with Playwright and Chromium available:
// node tests/e2e/chat-history-kept.js [bundle directory (default: frontend/dist)]
// Requests are intercepted before they reach the network; no backend is needed.
//
// The server forgets its chats when it restarts. Whatever happens while the page
// brings them back, every history stored in the browser must stay and be shown.
const bundle = path.resolve(process.argv[2] || path.join(__dirname, '../../frontend/dist'))
const origin = 'http://127.0.0.1:5173'
const sessionsURL = '/api/chat/sessions'
const chat = id => ({ id, title: `Chat ${id}`, backend_type: 'cli', is_active: true })
const marker = id => `history of ${id}`

async function main() {
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM_EXECUTABLE })

  // One browser profile with stored chats, and a server that knows `known` ones
  async function profile(ids, { known = [], size = 100, full = false } = {}) {
    const context = await browser.newContext({ serviceWorkers: 'block' })
    const server = { sessions: known.map(chat), created: 0, onCreate: async () => true }
    await context.routeWebSocket('**/*', socket => socket.close())
    await context.route('**/*', async route => {
      const request = route.request()
      const url = new URL(request.url())
      if (url.origin !== origin) return route.abort()
      const pathname = url.pathname
      if (pathname === '/') return route.fulfill({ path: path.join(bundle, 'index.html') })
      if (/^\/assets\/[\w.-]+$/.test(pathname)) return route.fulfill({ path: path.join(bundle, pathname) })
      if (pathname === '/seed') return route.fulfill({ contentType: 'text/html', body: '' })
      if (pathname === '/api/chat/available') return route.fulfill({ json: { available: true } })
      if (pathname.endsWith('/composer')) return route.fulfill({ json: { model: 'synthetic', is_streaming: false } })
      if (pathname === sessionsURL && request.method() === 'POST') {
        if (!await server.onCreate(++server.created)) return
        const id = request.postDataJSON().id ?? `new-${server.created}`
        if (!server.sessions.some(session => session.id === id)) server.sessions.push(chat(id))
        return route.fulfill({ json: chat(id) })
      }
      if (pathname === sessionsURL) return route.fulfill({ json: server.sessions })
      if (pathname.endsWith('/message')) {
        const text = request.postDataJSON().messages.at(-1).parts[0].text
        const events = [
          { type: 'text-start', id: 'text' },
          { type: 'text-delta', id: 'text', delta: `answer to ${text}` },
          { type: 'text-end', id: 'text' },
          { type: 'finish', finishReason: 'stop' },
        ]
        return route.fulfill({
          headers: { 'content-type': 'text/event-stream', 'x-vercel-ai-ui-message-stream': 'v1' },
          body: events.map(event => `data: ${JSON.stringify(event)}\n\n`).join('') + 'data: [DONE]\n\n',
        })
      }
      return route.fulfill({ status: 404 })
    })

    const seed = await context.newPage()
    await seed.goto(`${origin}/seed`)
    await seed.evaluate(({ sessions, histories, full }) => {
      localStorage.setItem('hermes-hudui-lang', 'en')
      localStorage.setItem('hud-booted', 'true')
      localStorage.setItem('hud-chat-sessions', JSON.stringify(sessions))
      for (const [id, messages] of histories) localStorage.setItem(`hud-chat-msgs-${id}`, JSON.stringify(messages))
      // Not one more character fits
      for (let length = full ? 2 ** 20 : 0; length >= 1; length /= 2) {
        try {
          for (;;) localStorage.setItem('filler', (localStorage.getItem('filler') ?? '') + 'f'.repeat(length))
        } catch { /* this much no longer fits */ }
      }
    }, {
      sessions: ids.map(chat),
      histories: ids.map(id => [id, [
        { id: `${id}-1`, role: 'user', parts: [{ type: 'text', text: 'x'.repeat(size) }] },
        { id: `${id}-2`, role: 'assistant', parts: [{ type: 'text', text: marker(id) }] },
      ]]),
      full,
    })

    const open = async () => {
      const page = await context.newPage()
      page.setDefaultTimeout(5000)
      await page.addInitScript(() => sessionStorage.setItem('hud-booted', 'true'))
      await page.goto(origin)
      await page.getByTestId('top-tabs').getByRole('button', { name: /Chat$/ }).click()
      return page
    }
    return { context, server, open }
  }

  // Every history can be read in one of the listed chats, also after a reload
  async function assertAllShown(run, ids, others = []) {
    const page = await run.open()
    for (const load of ['first open', 'reload']) {
      const missing = new Set(ids)
      const deadline = Date.now() + 4000
      while (missing.size > 0 && Date.now() < deadline) {
        for (const entry of await page.getByRole('button', { name: /^Chat (?!$)/ }).all()) {
          await entry.click({ timeout: 500 }).catch(() => { /* the list was refreshed */ })
          await page.waitForTimeout(50)
          for (const id of missing) {
            if (await page.getByText(marker(id), { exact: true }).isVisible()) missing.delete(id)
          }
        }
      }
      assert.deepEqual([...missing], [], `histories lost on ${load}`)
      await page.reload()
      await page.getByTestId('top-tabs').getByRole('button', { name: /Chat$/ }).click()
    }
    assert.equal(run.server.sessions.length, ids.length + others.length, 'number of chats')
    await run.context.close()
  }

  const scenarios = {
    'one chat over half the storage limit': async () => {
      await assertAllShown(await profile(['a'], { size: 3_000_000 }), ['a'])
    },
    'storage completely full': async () => {
      await assertAllShown(await profile(['a', 'b', 'c'], { size: 300_000, full: true }), ['a', 'b', 'c'])
    },
    'page closed while the second chat is restored': async () => {
      const run = await profile(['a', 'b', 'c'])
      const second = new Promise(resolve => {
        run.server.onCreate = async count => {
          if (count === 2) resolve()
          return count !== 2 // never answered
        }
      })
      const page = await run.open()
      await second
      await page.close()
      await assertAllShown(run, ['a', 'b', 'c'])
    },
    'a chat that cannot be restored yet': async () => {
      const run = await profile(['a', 'b'])
      let failed = false
      await run.context.route(`**${sessionsURL}`, route => {
        if (route.request().method() !== 'POST' || failed) return route.fallback()
        failed = true
        return route.fulfill({ status: 503 })
      })
      const page = await run.open()
      await page.getByText(/^history of/).waitFor()
      await page.close()
      await assertAllShown(run, ['a', 'b'])
    },
    'two tabs restoring at the same time': async () => {
      const run = await profile(['a', 'b', 'c'], { size: 1_000_000 })
      const tabs = await Promise.all([run.open(), run.open()])
      await Promise.all(tabs.map(tab => tab.getByText(/^history of/).waitFor()))
      await assertAllShown(run, ['a', 'b', 'c'])
    },
    'another browser opened Chat first': async () => {
      await assertAllShown(await profile(['a', 'b'], { known: ['other'] }), ['a', 'b'], ['other'])
    },
    'a history missing from the saved list': async () => {
      const run = await profile(['a', 'b'])
      await run.context.pages()[0].evaluate(session => {
        localStorage.setItem('hud-chat-sessions', JSON.stringify([session]))
      }, chat('a'))
      await assertAllShown(run, ['a', 'b'])
    },
    'two tabs writing to the same chat': async () => {
      const run = await profile(['a'], { known: ['a'] })
      const tabs = [await run.open(), await run.open()]
      for (const tab of tabs) await tab.getByText(marker('a'), { exact: true }).waitFor()
      for (const [index, tab] of tabs.entries()) {
        const composer = tab.getByPlaceholder('Type a message...')
        await composer.fill(`turn ${index}`)
        await composer.press('Enter')
        await tab.getByText(`answer to turn ${index}`, { exact: true }).waitFor()
      }
      const page = await run.open()
      for (const text of [marker('a'), 'turn 0', 'answer to turn 0', 'turn 1', 'answer to turn 1']) {
        await page.getByText(text, { exact: true }).waitFor().catch(() => assert.fail(`"${text}" was overwritten`))
      }
      await tabs[1].getByText('answer to turn 0', { exact: true }).waitFor() // not only after a reload
      await run.context.close()
    },
    'a message sent while storage is full': async () => {
      const run = await profile(['a'], { known: ['a'], full: true })
      const page = await run.open()
      await page.getByText(marker('a'), { exact: true }).waitFor()
      const composer = page.getByPlaceholder('Type a message...')
      await composer.fill('does not fit')
      await composer.press('Enter')
      await page.getByText('answer to does not fit', { exact: true }).waitFor()
      await assertAllShown(run, ['a'])
    },
    'a history in an old format, also when no copy of it fits': async () => {
      for (const full of [false, true]) {
        const run = await profile(['a'], { known: ['a'] })
        await run.context.pages()[0].evaluate(full => {
          localStorage.setItem('hud-chat-msgs-a', JSON.stringify([{ role: 'user', content: 'old format ' + 'x'.repeat(full ? 3_000_000 : 10) }]))
        }, full)
        const page = await run.open()
        const composer = page.getByPlaceholder('Type a message...')
        await composer.fill('new')
        await composer.press('Enter')
        await page.getByText('answer to new', { exact: true }).waitFor()
        await page.waitForTimeout(100)
        assert.equal(await page.evaluate(() => Object.values(localStorage).some(value => value.includes('old format '))), true)
        await run.context.close()
      }
    },
    'a regenerated answer, which replaces only itself': async () => {
      const run = await profile(['a'], { known: ['a'] })
      const page = await run.open()
      const composer = page.getByPlaceholder('Type a message...')
      await composer.fill('once')
      await composer.press('Enter')
      await page.getByText('answer to once', { exact: true }).waitFor()
      const stored = () => page.evaluate(() => JSON.parse(localStorage.getItem('hud-chat-msgs-a')).map(message => message.id))
      const before = await stored()
      await page.getByRole('button', { name: /Regenerate/ }).click()
      await page.waitForFunction(last => !localStorage.getItem('hud-chat-msgs-a').includes(last), before.at(-1))
      const after = await stored()
      assert.deepEqual(after.slice(0, -1), before.slice(0, -1))
      assert.equal(after.length, before.length)
      await assertAllShown(run, ['a'])
    },
  }

  let failures = 0
  try {
    for (const [name, scenario] of Object.entries(scenarios)) {
      try {
        await scenario()
        console.log(`Kept every history: ${name}.`)
      } catch (error) {
        failures++
        console.error(`FAILED: ${name}: ${error.message.split('\n')[0]}`)
      }
    }
  } finally {
    await browser.close()
  }
  if (failures) process.exitCode = 1
}

main().catch(error => {
  console.error(error)
  process.exitCode = 1
})
