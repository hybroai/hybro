import { expect, test, type Page } from '@playwright/test'
import { mockApi, stopAnimations } from './fixtures/mock-api'

// Layout only, with mocked API answers: it needs no backend and no account.
const NAMES = ['Plan a trip to Kyoto', 'A session with a very long name '.repeat(4).trim()]
const WIDTHS = Array.from({ length: (1440 - 360) / 8 + 1 }, (_, index) => 360 + index * 8)
// About two dozen letters: a session's name is a sentence.
const MIN_NAME_WIDTH = 150

async function openInbox(page: Page) {
  const sessions = NAMES.map((title, index) => ({
    session_id: `session-${index}`, state: 'waiting_on_client', reason: null, title, status: 'open', conversation_id: null,
    agents: [{ agent_id: 'agent-1', name: 'Travel Planner Agent' }], client_label: 'A label of the client',
    client: { client_id: 'client-1', name: 'Claude Code on the laptop', has_token: true },
    opened_at: '2026-12-23T22:48:00Z', last_activity_at: '2026-12-23T22:58:00Z', closed_at: null,
  }))
  await mockApi(page, { sessions: { sessions, has_more: false }, clients: { clients: [] } })
  await page.goto('/sessions')
  await expect(page.getByRole('link', { name: NAMES[0] })).toBeVisible()
}

/** What the table shows at the current window width. */
function measure(page: Page) {
  return page.getByRole('table', { name: 'Inbox' }).evaluate(table => {
    const panel = table.parentElement!
    const shown = (element: Element) => element.getClientRects().length > 0
    const rows = [...table.querySelectorAll('tbody tr')]
    return {
      name: Math.min(...rows.map(row => Math.round(row.querySelector('a')!.getBoundingClientRect().width))),
      columns: [...table.querySelectorAll('thead th')].filter(shown).map(cell => cell.textContent),
      overflow: panel.scrollWidth - panel.clientWidth,
      pageOverflow: document.documentElement.scrollWidth - window.innerWidth,
      // A column that is not shown gives its value to the line below the name.
      clientShown: rows.every(row => [...row.querySelectorAll('span')].some(span => shown(span) && span.textContent!.startsWith('Claude Code on the laptop'))),
      timeShown: rows.every(row => [row.querySelector('td:last-child time')!, row.querySelector('a + span > span')!].some(shown)),
    }
  })
}

for (const sidebar of ['open', 'closed'] as const) {
  test(`the inbox table shows every name with the sidebar ${sidebar}`, async ({ page }, testInfo) => {
    await page.setViewportSize({ width: 1440, height: 900 })
    await openInbox(page)
    if (sidebar === 'closed') await page.getByRole('button', { name: 'Collapse sidebar', exact: true }).click()
    await stopAnimations(page)

    const measured = []
    for (const width of WIDTHS) {
      await page.setViewportSize({ width, height: 900 })
      // Below 768 px the sidebar leaves the page and becomes a sheet; wait for that switch.
      await expect(page.locator('[data-slot="sidebar"][data-state]')).toHaveCount(width < 768 ? 0 : 1)
      measured.push({ width, ...await measure(page) })
    }
    await testInfo.attach('widths', { body: JSON.stringify(measured, null, 1), contentType: 'application/json' })

    const broken = measured.filter(at => at.name < MIN_NAME_WIDTH || at.overflow > 0 || at.pageOverflow > 0 || !at.clientShown || !at.timeShown)
    expect(broken).toEqual([])
    // A wide window shows every column.
    expect(measured.at(-1)!.columns).toEqual(['Name', 'Status', 'Client', 'Created', 'Updated'])
  })
}
