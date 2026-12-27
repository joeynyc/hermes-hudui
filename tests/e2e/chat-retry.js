const assert = require('node:assert/strict')
const path = require('node:path')
const { chromium } = require('playwright')

// Build the frontend first, then run with Playwright and Chromium available:
// node tests/e2e/chat-retry.js [bundle directory (default: frontend/dist)]
// Requests are intercepted before they reach the network; no backend is needed.
const bundle = path.resolve(process.argv[2] || path.join(__dirname, '../../frontend/dist'))
const origin = 'http://127.0.0.1:5173'
const session = { id: 'synthetic-existing', title: 'Synthetic Chat', backend_type: 'synthetic', is_active: true }
const existing = { id: 'existing', role: 'assistant', parts: [{ type: 'text', text: 'Existing conversation\n\n```js\nlet kept = 1\n```' }] }
const sessionsURL = '/api/chat/sessions'
const messageURL = `${sessionsURL}/${session.id}/message`
const toolPrompt = 'Run a synthetic tool'
const errorPrompt = 'Trigger a synthetic timeout'
const followUp = 'Continue the same conversation'
const errorText = 'Synthetic upstream timeout'

function reply(text) {
  return [
    { type: 'text-start', id: 'text' },
    { type: 'text-delta', id: 'text', delta: text },
    { type: 'text-end', id: 'text' },
    { type: 'finish', finishReason: 'stop' },
  ]
}

async function main() {
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM_EXECUTABLE })
  try {
    const page = await browser.newPage({ serviceWorkers: 'block' })
    const writes = []
    const sends = []
    let serverSession = session
    let toolRuns = 0
    let pageLoads = 0

    await page.addInitScript(({ session, existing }) => {
      sessionStorage.setItem('hud-booted', 'true')
      localStorage.setItem('hermes-hudui-lang', 'en')
      localStorage.setItem('hud-chat-sessions', JSON.stringify([session]))
      localStorage.setItem(`hud-chat-msgs-${session.id}`, JSON.stringify([existing]))
    }, { session, existing })
    await page.routeWebSocket('**/*', socket => socket.close())

    await page.route('**/*', async route => {
      const request = route.request()
      const url = new URL(request.url())
      if (url.origin !== origin) return route.abort()
      const pathname = url.pathname
      if (request.method() === 'GET') {
        if (pathname === '/') {
          pageLoads++
          return route.fulfill({ path: path.join(bundle, 'index.html') })
        }
        if (/^\/assets\/[\w.-]+$/.test(pathname)) return route.fulfill({ path: path.join(bundle, pathname) })
        if (pathname === '/api/chat/available') return route.fulfill({ json: { available: true } })
        if (pathname === sessionsURL) return route.fulfill({ json: serverSession ? [serverSession] : [] })
        if (pathname === `${sessionsURL}/${serverSession?.id}/composer`) {
          return route.fulfill({ json: { model: 'synthetic', is_streaming: false } })
        }
        return route.fulfill({ status: 404 })
      }

      writes.push([request.method(), pathname])
      if (request.method() === 'POST' && pathname === sessionsURL && serverSession === null) {
        serverSession = { ...session, id: request.postDataJSON().id, title: 'Restored Chat' }
        return route.fulfill({ json: serverSession })
      }
      if (request.method() !== 'POST' || pathname !== messageURL) return route.fulfill({ status: 405 })
      if (serverSession === null) return route.fulfill({ status: 404, json: { detail: 'Session not found' } })
      const body = request.postDataJSON()
      sends.push(body)
      const last = body.messages.at(-1)?.parts[0]?.text
      let events = [{ type: 'error', errorText }]
      if (last === toolPrompt) {
        toolRuns++
        events = [
          { type: 'tool-input-available', toolCallId: 'fixture-tool', toolName: 'synthetic_lookup', input: {} },
          { type: 'tool-output-available', toolCallId: 'fixture-tool', output: { result: 'Synthetic result' } },
          ...reply('Synthetic tool finished'),
        ]
      } else if (last === followUp) {
        events = reply('Synthetic continuation received')
      }
      return route.fulfill({
        headers: { 'content-type': 'text/event-stream', 'x-vercel-ai-ui-message-stream': 'v1' },
        body: events.map(event => `data: ${JSON.stringify(event)}\n\n`).join('') + 'data: [DONE]\n\n',
      })
    })

    await page.goto(origin)
    await page.getByTestId('top-tabs').getByRole('button', { name: /Chat$/ }).click()
    const composer = page.getByPlaceholder('Type a message...')
    const previous = page.getByText('Existing conversation', { exact: true })
    const toolCard = page.getByText('synthetic_lookup', { exact: true })
    const streamError = page.getByText(`Error: ${errorText}`, { exact: true })
    const send = async text => {
      await composer.fill(text)
      await page.getByRole('button', { name: 'Send', exact: true }).click()
    }

    await previous.waitFor()
    const codeBlock = await page.locator('pre code').elementHandle()
    await send(toolPrompt)
    await toolCard.waitFor()
    assert.equal(await codeBlock.evaluate(node => node.isConnected), true, 'A new message must not remount earlier code blocks')
    await send(errorPrompt)
    await streamError.waitFor()
    await page.getByRole('button', { name: 'Retry', exact: true }).click()

    await composer.waitFor({ timeout: 5000 })
    assert.equal(await streamError.count(), 0)
    assert.equal(await composer.isEnabled(), true)
    assert.equal(await previous.isVisible(), true)
    assert.equal(await toolCard.count(), 1)
    assert.equal(writes.length, 2, 'Retry must not resend or otherwise write')
    assert.equal(toolRuns, 1)

    await send(followUp)
    await page.getByText('Synthetic continuation received', { exact: true }).waitFor()
    assert.deepEqual(writes, Array.from({ length: 3 }, () => ['POST', messageURL]))
    assert.deepEqual(sends.map(body => [body.id, body.trigger, body.messages.at(-1).parts[0].text]),
      [toolPrompt, errorPrompt, followUp].map(prompt => [session.id, 'submit-message', prompt]))
    assert.deepEqual(sends.map(body => body.messages.length), [1, 1, 1], 'A send must not upload earlier messages')
    assert.equal(await toolCard.count(), 1)
    assert.equal(toolRuns, 1)
    assert.equal(pageLoads, 1)
    console.log('Chat Retry restored the same composer without reload, resend, or tool replay.')

    // A backend restart drops its session list but leaves browser history intact.
    serverSession = null
    await send('Send after the synthetic restart')
    await page.getByText(/^Error: .*Session not found/).waitFor()
    await page.getByRole('button', { name: 'Retry', exact: true }).click()
    await page.getByText('Restored Chat', { exact: true }).waitFor({ timeout: 5000 })
    await previous.waitFor()
    assert.equal(await composer.isEnabled(), true)
    assert.equal(await toolCard.count(), 1)
    assert.equal(toolRuns, 1)
    assert.equal(pageLoads, 1)
    assert.equal(serverSession.id, session.id, 'A restored chat keeps its id')
    assert.deepEqual(writes.slice(3), [['POST', messageURL], ['POST', sessionsURL]])
    console.log('Chat Retry also restored saved history after a synthetic session loss.')
  } finally {
    await browser.close()
  }
}

main().catch(error => {
  console.error(error)
  process.exitCode = 1
})
