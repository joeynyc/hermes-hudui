const assert = require('node:assert/strict')
const path = require('node:path')
const { chromium } = require('playwright')

// Build the frontend first, then run with Playwright and Chromium available:
// node tests/e2e/boot-screen.js [bundle directory (default: frontend/dist)]
// Requests are intercepted before they reach the network; no backend is needed.
const bundle = path.resolve(process.argv[2] || path.join(__dirname, '../../frontend/dist'))
const origin = 'http://127.0.0.1:5173'

// A context is one browser profile: its pages share localStorage, each has its own sessionStorage.
async function newProfile(browser) {
  const context = await browser.newContext({ serviceWorkers: 'block' })
  await context.addInitScript(() => {
    // Catches an intro that only flashes up
    window.introSeen = false
    new MutationObserver(() => {
      if (document.body?.textContent.includes('tap to skip')) window.introSeen = true
    }).observe(document, { childList: true, subtree: true })
  })
  await context.routeWebSocket('**/*', socket => socket.close())
  await context.route('**/*', route => {
    const url = new URL(route.request().url())
    if (url.origin !== origin) return route.abort()
    if (url.pathname === '/') return route.fulfill({ path: path.join(bundle, 'index.html') })
    if (/^\/assets\/[\w.-]+$/.test(url.pathname)) return route.fulfill({ path: path.join(bundle, url.pathname) })
    // API requests stay unanswered: the intro must not depend on them.
  })
  return context
}

async function open(page) {
  await page.goto(origin)
  await page.getByTestId('top-bar').waitFor()
  return page.evaluate(() => window.introSeen)
}

const skip = page => page.getByText('tap to skip').click()
// A trial click fails while the intro covers the button
const usable = page => page.getByTestId('top-tabs').getByRole('button').first().click({ trial: true, timeout: 1000 })

async function main() {
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM_EXECUTABLE })
  try {
    const profile = await newProfile(browser)
    const first = await profile.newPage()
    assert.equal(await open(first), true, 'The first open must play the intro')
    await skip(first)
    await usable(first)

    const second = await profile.newPage()
    assert.equal(await open(second), false, 'A new tab must not play the intro again')
    await usable(second)

    // localStorage full: the intro still ends, and stays away in that tab.
    const full = await newProfile(browser)
    await full.addInitScript(() => {
      const setItem = Storage.prototype.setItem
      Storage.prototype.setItem = function (...args) {
        if (this === localStorage) throw new DOMException('full', 'QuotaExceededError')
        return setItem.apply(this, args)
      }
    })
    const page = await full.newPage()
    const errors = []
    page.on('pageerror', error => errors.push(error))
    assert.equal(await open(page), true)
    await skip(page)
    await usable(page)
    assert.equal(await open(page), false, 'A reload must not play the intro again')
    assert.deepEqual(errors, [])
    console.log('The intro played on the first open only, and once per tab with localStorage full.')
  } finally {
    await browser.close()
  }
}

main().catch(error => {
  console.error(error)
  process.exitCode = 1
})
