import { expect, test, type Page } from '@playwright/test'
import { mockApi, stopAnimations } from './fixtures/mock-api'

// Layout only, with mocked API answers: it needs no backend and no account.
const NAMES = ['Claude Code', 'A client with a very long name '.repeat(4).trim()]
const WIDTHS = Array.from({ length: (1440 - 360) / 8 + 1 }, (_, index) => 360 + index * 8)
// About a dozen letters.
const MIN_NAME_WIDTH = 100

async function openClients(page: Page) {
  const clients = NAMES.map((name, index) => ({
    client_id: `client-${index}`, name, has_token: true, token_last4: 'WxYz', created_at: '2026-12-23T22:48:00Z',
    // The widest status is that of a client that was never used.
    last_used_at: index ? null : '2026-12-23T22:58:00Z', last_used_via: index ? null : 'api', revoked_at: null, managed: false,
  }))
  const usage = { sessions: 12, finished: 10, failed: 1 }
  await mockApi(page, {
    clients: { clients },
    'clients/token-requirement': { required: true, started_off: false, updated_at: '2026-12-23T22:48:00Z' },
    'sessions/usage': { days: [], agents: [], clients: clients.map(client => ({ client_id: client.client_id, ...usage, agents: [] })), ...usage },
    sessions: { sessions: [], has_more: false, total: 0, next_cursor: null },
  })
  await page.goto('/clients')
  await expect(page.getByRole('row').filter({ has: page.getByRole('link', { name: NAMES[0] }) })).toContainText('12')
}

/** What the table shows at the current window width. */
function measure(page: Page) {
  return page.getByRole('table', { name: 'Clients' }).evaluate(table => {
    const panel = table.parentElement!
    const shown = (element: Element) => element.getClientRects().length > 0
    const rows = [...table.querySelectorAll('tbody tr')]
    // A column that is not shown gives its value to the line below the name.
    const once = (column: number, text: RegExp) => rows.every(row => {
      const note = [...row.querySelectorAll('a + span, a + span span')].filter(shown).flatMap(part => [...part.childNodes]).some(node => node.nodeType === 3 && text.test(node.textContent!))
      return shown(row.querySelector(`td:nth-child(${column})`)!) !== note
    })
    return {
      name: Math.min(...rows.map(row => Math.round(row.querySelector('a')!.getBoundingClientRect().width))),
      columns: [...table.querySelectorAll('thead th')].filter(shown).map(cell => cell.textContent),
      overflow: panel.scrollWidth - panel.clientWidth,
      pageOverflow: document.documentElement.scrollWidth - window.innerWidth,
      statusFits: rows.every(row => {
        const cell = row.querySelector('td:nth-child(2)')!
        return cell.scrollWidth <= cell.clientWidth
      }),
      sessionsOnce: once(4, /12 sessions/),
      createdOnce: once(6, /Created Dec/),
      height: Math.max(...rows.map(row => row.getBoundingClientRect().height)),
    }
  })
}

test('the clients table shows every name', async ({ page }, testInfo) => {
  await page.setViewportSize({ width: 1440, height: 900 })
  await openClients(page)
  await stopAnimations(page)

  const measured = []
  for (const width of WIDTHS) {
    await page.setViewportSize({ width, height: 900 })
    // Below 768 px the menu leaves the page and becomes a sheet; wait for that switch.
    await expect(page.getByRole('navigation', { name: 'Console' })).toHaveCount(width < 768 ? 0 : 1)
    measured.push({ width, ...await measure(page) })
  }
  await testInfo.attach('widths', { body: JSON.stringify(measured, null, 1), contentType: 'application/json' })

  const broken = measured.filter(at => at.name < MIN_NAME_WIDTH || at.overflow > 0 || at.pageOverflow > 0 || !at.statusFits || !at.sessionsOnce || !at.createdOnce || at.height > 49)
  expect(broken).toEqual([])
  // A wide window shows every column.
  expect(measured.at(-1)!.columns).toEqual(['Client', 'Status', 'Last used through', 'Sessions', 'Last used', 'Created'])
})

for (const width of [1440, 375]) {
  test(`the side pane at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 800 })
    await openClients(page)
    await page.getByRole('link', { name: NAMES[0] }).focus()
    await page.keyboard.press('Space')
    const pane = page.getByRole('dialog', { name: `Client ${NAMES[0]}` })
    await expect(pane).toBeFocused()
    await expect(pane).toContainText('12 in the last 30 days')
    expect(await pane.evaluate(element => element.scrollWidth <= element.clientWidth)).toBe(true)
    await page.keyboard.press('Escape')
    await expect(page.getByRole('dialog')).toHaveCount(0)
    await expect(page.getByRole('link', { name: NAMES[0] })).toBeFocused()
  })
}

test('the token window scrolls inside itself on a phone', async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 560 })
  await openClients(page)
  await page.route('**/api/v1/clients', route => route.request().method() === 'POST'
    ? route.fulfill({ status: 201, json: { client_id: 'client-9', name: NAMES[1], token: `hybro_client_fake-${'x'.repeat(40)}`, has_token: true, token_last4: 'xxxx', created_at: '2026-12-23T22:48:00Z', last_used_at: null, last_used_via: null, revoked_at: null, managed: false } })
    : route.fallback())
  await page.getByRole('button', { name: 'Create client' }).click()
  await page.getByRole('textbox', { name: 'Name' }).fill(NAMES[1])
  await page.getByRole('dialog').getByRole('button', { name: 'Create client' }).click()
  await page.getByRole('button', { name: 'Show token' }).click()
  await page.getByRole('tab', { name: 'HTTP API' }).click()
  const box = await page.getByRole('dialog').evaluate(element => ({ sideways: element.scrollWidth - element.clientWidth, top: element.getBoundingClientRect().top, bottom: element.getBoundingClientRect().bottom }))
  expect(box.sideways).toBe(0)
  expect(box.top).toBeGreaterThanOrEqual(0)
  expect(box.bottom).toBeLessThanOrEqual(560)
  await page.getByRole('button', { name: 'Done' }).click()
  await expect(page.getByRole('dialog')).toHaveCount(0)
})
