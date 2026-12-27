import { expect, test, type Page } from '@playwright/test'
import { mockApi, stopAnimations } from './fixtures/mock-api'

// Layout only, with mocked API answers: it needs no backend and no account.
const NAMES = ['Plan a trip to Kyoto', 'A session with a very long name '.repeat(4).trim()]
const WIDTHS = Array.from({ length: (1440 - 360) / 8 + 1 }, (_, index) => 360 + index * 8)
// About two dozen letters: a session's name is a sentence.
const MIN_NAME_WIDTH = 150

const message = ({ step_id, state }: { step_id: string; state: string }) => ({
  step_id, state, client_id: 'client-1', prompt: `Prompt ${step_id}`, files: [], agent_id: 'agent-1', agent_name: 'Travel Planner Agent', skill: null,
  chosen_by: 'named', reason: null, agent_message: null, result: state === 'completed' ? 'Done' : null, reply_files: [],
  sent_at: '2026-12-23T22:48:00Z', started_at: '2026-12-23T22:48:00Z', finished_at: null, duration_ms: null, questions: [],
})

async function openSessions(page: Page) {
  const steps = (id: string) => Array.from({ length: 12 }, (_, index) => ({
    step_id: `${id}/${index + 1}`, number: index + 1, agent_id: 'agent-1', state: index === 11 ? 'waiting_on_client' : 'completed', reason: null,
  }))
  const sessions = NAMES.map((title, index) => ({
    // Denied has the longest status.
    session_id: `session-${index}`, state: index ? 'denied' : 'waiting_on_client', reason: null, title, status: 'open', conversation_id: null,
    agents: [{ agent_id: 'agent-1', name: 'Travel Planner Agent' }], client_label: 'A label of the client',
    client: { client_id: 'client-1', name: 'Claude Code on the laptop', has_token: true },
    opened_at: '2026-12-23T22:48:00Z', last_activity_at: '2026-12-23T22:58:00Z', closed_at: null,
    paused_agent_id: null, waiting_question: null, total_steps: 12, steps: steps(`session-${index}`),
  }))
  await mockApi(page, {
    sessions: { sessions, has_more: false, total: sessions.length, next_cursor: null },
    clients: { clients: [] },
    ...Object.fromEntries(sessions.flatMap(session => [
      [`sessions/${session.session_id}/record`, session],
      [`sessions/${session.session_id}/steps`, { session_id: session.session_id, steps: session.steps.map(message), total_steps: 12 }],
    ])),
  })
  await page.goto('/sessions')
  await expect(page.getByRole('link', { name: NAMES[0] })).toBeVisible()
}

/** What the table shows at the current window width. */
function measure(page: Page) {
  return page.getByRole('table', { name: 'Sessions' }).evaluate(table => {
    const panel = table.parentElement!
    const shown = (element: Element) => element.getClientRects().length > 0
    const rows = [...table.querySelectorAll('tbody tr')]
    return {
      name: Math.min(...rows.map(row => Math.round(row.querySelector('a')!.getBoundingClientRect().width))),
      columns: [...table.querySelectorAll('thead th')].filter(shown).map(cell => cell.textContent),
      overflow: panel.scrollWidth - panel.clientWidth,
      pageOverflow: document.documentElement.scrollWidth - window.innerWidth,
      // Two lines at most: the link and Quickview cover 48px.
      statusFits: rows.every(row => {
        const cell = row.querySelector('td:nth-child(3)')!
        return cell.clientHeight <= 48 && cell.firstElementChild!.getBoundingClientRect().right <= cell.getBoundingClientRect().right - parseFloat(getComputedStyle(cell).paddingRight) + 1
      }),
      // A column that is not shown gives its value to the line below the name.
      clientShown: rows.every(row => [row.querySelector('td:nth-child(2)')!, row.querySelector('a + span')!].filter(shown).length === 1),
      timeShown: rows.every(row => [...row.querySelectorAll('time')].filter(shown).length === 1),
      messagesShown: rows.every(row => shown(row.querySelector('[data-dot]')!) !== [...row.querySelectorAll('a + span span')].some(span => shown(span) && span.textContent!.includes('12 messages'))),
    }
  })
}

test('the sessions table shows every name', async ({ page }, testInfo) => {
  await page.setViewportSize({ width: 1440, height: 900 })
  await openSessions(page)
  await stopAnimations(page)

  const measured = []
  for (const width of WIDTHS) {
    await page.setViewportSize({ width, height: 900 })
    // Below 768 px the menu leaves the page and becomes a sheet; wait for that switch.
    await expect(page.getByRole('navigation', { name: 'Console' })).toHaveCount(width < 768 ? 0 : 1)
    measured.push({ width, ...await measure(page) })
  }
  await testInfo.attach('widths', { body: JSON.stringify(measured, null, 1), contentType: 'application/json' })

  const broken = measured.filter(at => at.name < MIN_NAME_WIDTH || at.overflow > 0 || at.pageOverflow > 0 || !at.statusFits || !at.clientShown || !at.timeShown || !at.messagesShown)
  expect(broken).toEqual([])
  // A wide window shows every column.
  expect(measured.at(-1)!.columns).toEqual(['Session', 'Client', 'Status', 'Messages sent', 'Last activity'])
})

test('the pointer on a row shows its Quickview, and a dot opens its message', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 })
  await openSessions(page)
  await stopAnimations(page)
  const row = page.getByRole('row').filter({ has: page.getByRole('link', { name: NAMES[0] }) })
  const button = page.getByRole('button', { name: `Quickview of ${NAMES[0]}` })
  const around = button.locator('..')
  await expect(around).toHaveCSS('opacity', '0')
  await row.hover({ position: { x: 20, y: 20 } })
  await expect(around).toHaveCSS('opacity', '1')
  const [inner, outer] = [(await button.boundingBox())!, (await row.boundingBox())!]
  expect(inner.y).toBeGreaterThan(outer.y)
  expect(inner.y + inner.height).toBeLessThan(outer.y + outer.height)

  // The first, "+9", and the last two.
  const dots = row.locator('[data-dot]')
  await expect(dots).toHaveCount(3)
  await dots.nth(1).hover()
  await expect(page.getByRole('tooltip')).toContainText('Message 11 of 12, Travel Planner Agent')
  await dots.nth(1).click()
  await expect(page).toHaveURL('/sessions/session-0?message=session-0%2F11')
})

// The pane as it is drawn: 40%, 56% and the whole width, 8px from the edges.
for (const [width, left, paneWidth] of [[1440, 856, 576], [900, 388, 504], [375, 8, 359]]) {
  test(`the side pane at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 800 })
    await openSessions(page)
    await stopAnimations(page)
    await page.getByRole('row').filter({ has: page.getByRole('link', { name: NAMES[0] }) }).hover({ position: { x: 20, y: 20 } })
    await page.getByRole('button', { name: `Quickview of ${NAMES[0]}` }).click()
    const pane = page.getByRole('dialog', { name: `Session ${NAMES[0]}` })
    await expect(pane).toBeFocused()
    await expect(pane.getByText('Prompt session-0/12')).toBeAttached()
    const box = (await pane.boundingBox())!
    expect([box.x, box.width].map(Math.round)).toEqual([left, paneWidth])
    expect(await pane.evaluate(element => [element, ...element.querySelectorAll('*')].some(child => child.scrollWidth > child.clientWidth + 1 && getComputedStyle(child).overflowX === 'auto'))).toBe(false)

    await pane.getByRole('button', { name: 'Next' }).click()
    await expect(page.getByRole('dialog', { name: `Session ${NAMES[1]}` })).toContainText('2 of 2')
    await page.keyboard.press('Escape')
    await expect(page.getByRole('dialog')).toHaveCount(0)
    await expect(page.getByRole('link', { name: NAMES[1] })).toBeFocused()
  })
}

test('fast typing in the search loses no letter', async ({ page }) => {
  await openSessions(page)
  await page.getByRole('searchbox', { name: 'Search sessions' }).click()
  await page.keyboard.type('kyoto plan 2026')
  await expect(page).toHaveURL('/sessions?q=kyoto+plan+2026')
  await expect(page.getByRole('searchbox', { name: 'Search sessions' })).toHaveValue('kyoto plan 2026')
})
