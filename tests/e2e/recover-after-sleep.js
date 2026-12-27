const assert = require('node:assert/strict')
const path = require('node:path')
const { chromium } = require('playwright')

// Build the frontend first, then run with Playwright and Chromium available:
// node tests/e2e/recover-after-sleep.js [bundle directory (default: frontend/dist)]
// Requests are intercepted before they reach the network; no backend is needed.
// The page's clock is simulated, so nothing here depends on speed.
const bundle = path.resolve(process.argv[2] || path.join(__dirname, '../../frontend/dist'))
const origin = 'http://127.0.0.1:5173'
const CRON = '/api/cron'
const CHAT = '/api/chat/sessions'
const chat = { id: 'synthetic', title: 'Synthetic Chat', backend_type: 'synthetic', is_active: true }

const jobs = name => ({ jobs: [{ id: 'job', name, state: 'scheduled', enabled: true }] })

async function main() {
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM_EXECUTABLE })
  try {
    const open = async () => {
      const page = await browser.newPage({ serviceWorkers: 'block' })
      page.setDefaultTimeout(5000)
      const server = { sockets: [], answers: true, accepts: true, cron: jobs('job-one'), cronReads: 0, holdCron: false, deadReads: [], chatAborted: false }
      await page.clock.install({ time: new Date('2026-01-01T12:00:00') })
      await page.addInitScript(chat => {
        localStorage.setItem('hud-booted', 'true')
        sessionStorage.setItem('hud-booted', 'true')
        localStorage.setItem('hermes-hudui-lang', 'en')
        localStorage.setItem('hud-chat-sessions', JSON.stringify([chat]))
        window.visibility = 'visible'
        Object.defineProperty(document, 'visibilityState', { get: () => window.visibility })
      }, chat)
      await page.routeWebSocket('**/ws', ws => {
        if (!server.accepts) return ws.close()
        const socket = { open: true }
        server.sockets.push(socket)
        ws.onMessage(message => { if (message === 'ping' && server.answers) ws.send('pong') })
        ws.onClose(() => { socket.open = false })
      })
      page.on('requestfailed', request => {
        if (request.url().endsWith('/message')) server.chatAborted = true
      })
      await page.route('**/*', async route => {
        const url = new URL(route.request().url())
        if (url.origin !== origin) return route.abort()
        const pathname = url.pathname
        if (pathname === '/') return route.fulfill({ path: path.join(bundle, 'index.html') })
        if (/^\/assets\/[\w.-]+$/.test(pathname)) return route.fulfill({ path: path.join(bundle, pathname) })
        if (pathname === CRON) {
          server.cronReads++
          // A request on a dead connection: no answer, no error
          if (server.holdCron || server.deadReads.shift()) return
          return route.fulfill({ json: server.cron })
        }
        if (pathname === '/api/chat/available') return route.fulfill({ json: { available: true } })
        if (pathname === CHAT) return route.fulfill({ json: [chat] })
        if (pathname.endsWith('/composer')) return route.fulfill({ json: { model: 'synthetic', is_streaming: true } })
        if (pathname.endsWith('/message')) return // the answer is still being written
        return route.fulfill({ status: 503, body: 'not part of this test' })
      })
      await page.goto(origin)
      const tab = name => page.getByTestId('top-tabs').getByRole('button', { name }).click()
      const live = page.getByText('● live', { exact: true })
      const show = visibility => page.evaluate(value => {
        window.visibility = value
        document.dispatchEvent(new Event('visibilitychange'))
      }, visibility)
      await live.waitFor()
      return { page, server, tab, live, show, text: value => page.getByText(value, { exact: true }).first() }
    }
    // Lets answers that are already there arrive, without moving the page's clock far
    const settle = async page => {
      for (let i = 0; i < 5; i++) {
        await page.clock.runFor(20)
        await page.evaluate(() => 0)
      }
    }

    // The server falls silent without closing the connection.
    {
      const { page, server, tab, live, text } = await open()
      await tab(/Cron$/)
      await text('job-one').waitFor()
      for (let i = 0; i < 60; i++) await page.clock.runFor(1000)
      await settle(page)
      assert.equal(server.sockets.length, 1, 'a server that answers keeps its connection')

      server.answers = false
      server.accepts = false
      server.holdCron = true
      for (let i = 0; i < 40; i++) await page.clock.runFor(1000)
      await settle(page)
      assert.equal(await live.count(), 0, 'the page must not say "live" when nobody answers')

      server.cron = jobs('job-two')
      server.answers = true
      server.accepts = true
      server.holdCron = false
      // Dead connections reused after the reconnect. The page asks twice, and one answer
      // must not make it forget the other request.
      server.deadReads = [true, true, true, false]
      for (let i = 0; i < 12; i++) {
        await page.clock.runFor(1000)
        await settle(page)
      }
      await live.waitFor()
      await text('job-two').waitFor()
      assert.equal(server.sockets.filter(socket => socket.open).length, 1, 'one connection')
      await page.close()
      console.log('A silent connection was noticed and replaced, and the data refetched.')
    }

    // A slow but healthy request sent after the reconnect is left alone.
    {
      const { page, server, tab, live } = await open()
      server.answers = false
      server.accepts = false
      for (let i = 0; i < 25; i++) await page.clock.runFor(1000)
      assert.equal(await live.count(), 0)
      server.answers = true
      server.accepts = true
      for (let i = 0; i < 100 && !await live.count(); i++) {
        await page.clock.runFor(100)
        await settle(page)
      }
      assert.equal(await live.count(), 1, 'the page reconnects')
      await page.clock.runFor(2500)
      server.holdCron = true
      await tab(/Cron$/)
      for (let i = 0; i < 7; i++) {
        await page.clock.runFor(1000)
        await settle(page)
      }
      assert.equal(server.cronReads, 1, 'a request that takes 7 seconds is not repeated')
      await page.close()
      console.log('A slow answer after the reconnect was waited for.')
    }

    // The laptop sleeps with the page on screen: its clock jumps and the socket is dead.
    {
      const { page, server, tab, live, text } = await open()
      await tab(/Cron$/)
      await text('job-one').waitFor()
      server.answers = false
      server.cron = jobs('job-two')
      await page.clock.pauseAt(new Date('2026-01-01T13:00:00'))
      server.answers = true // for the new connection; the old one missed its ping
      for (let i = 0; i < 4; i++) await page.clock.runFor(1000)
      await text('job-two').waitFor()
      await live.waitFor()
      assert.equal(server.sockets.length, 2, 'the dead connection was replaced')
      await page.close()
      console.log('After sleep the page was current again.')
    }

    // A page that comes back after a while refetches once; a short look away does not.
    {
      const { page, server, tab, show, text } = await open()
      await tab(/Cron$/)
      await text('job-one').waitFor()
      const reads = server.cronReads
      await show('hidden')
      await page.clock.runFor(5000)
      await show('visible')
      await settle(page)
      assert.equal(server.cronReads, reads, 'nothing to catch up with')
      await show('hidden')
      server.cron = jobs('job-two')
      await page.clock.runFor(40_000)
      assert.equal(server.cronReads, reads, 'a hidden page does not refetch')
      await show('visible')
      await text('job-two').waitFor()
      await settle(page)
      assert.equal(server.cronReads, reads + 1, 'one refetch')
      await page.close()
      console.log('A page shown after a while refetched once.')
    }

    // An answer that is being written goes on while the connection is replaced.
    {
      const { page, server, tab, live } = await open()
      await tab(/Chat$/)
      await page.getByPlaceholder('Type a message...').fill('a long question')
      const sent = page.waitForRequest(request => request.url().endsWith('/message'))
      await page.getByRole('button', { name: 'Send', exact: true }).click()
      await sent
      server.answers = false
      for (let i = 0; i < 22; i++) await page.clock.runFor(1000)
      server.answers = true
      for (let i = 0; i < 4; i++) await page.clock.runFor(1000)
      await live.waitFor()
      assert.ok(server.sockets.length > 1, 'the connection was replaced')
      assert.equal(server.chatAborted, false, 'a chat answer must not be interrupted')
      await page.close()
      console.log('A chat answer in progress was left alone.')
    }
  } finally {
    await browser.close()
  }
}

main().catch(error => {
  console.error(error)
  process.exitCode = 1
})
