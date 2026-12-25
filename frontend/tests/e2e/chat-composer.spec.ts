import { expect, test, type Page, type Route } from '@playwright/test'
import { mockApi } from './fixtures/mock-api'

// The message composer with mocked API answers: it needs no backend and no account.
const AGENTS = ['Researcher', 'Researcher One'].map((name, index) => ({
  agent_id: `agent-${index}`, name, status: 'active', inactive_reason: null, source: 'bundled', skills: [],
}))

const INACTIVE = { ...AGENTS[0], agent_id: 'agent-9', name: 'Researcher Nine', status: 'inactive' }
const isCatalog = (url: URL) => url.pathname.endsWith('/agent/getAllAgents') && !url.searchParams.has('active_only')

/** `catalog` answers the load that also holds the inactive agents. */
async function openChat(page: Page, path = '/chat', catalog: (route: Route) => unknown = route =>
  route.fulfill({ json: { success: true, agents: [...AGENTS, INACTIVE] } })) {
  await mockApi(page, {
    'agent/getAllAgents': { success: true, agents: AGENTS },
    agentGroups: { success: true, groups: [] },
    'rooms/room-1': {
      success: true, resolved_agents: [], active_runs: [],
      room: {
        conversation_id: 'room-1', room_name: 'Room', room_owner_id: 'owner', room_owner_name: 'Owner',
        room_agent_set: {}, room_created_at: '2030-01-01T00:00:00Z', extend_info: {},
      },
    },
    'rooms/room-1/messages': { success: true, conversation_id: 'room-1', message_list: [] },
    'rooms/room-1/active-runs': { success: true, conversation_id: 'room-1', active_runs: [] },
    'rooms/room-1/hitl/pending': { requests: [] },
  })
  await page.route(isCatalog, catalog)
  const asked = page.waitForRequest(request => isCatalog(new URL(request.url())))
  await page.goto(path)
  await asked
  // The agents are loaded once the mention list shows them.
  await page.getByTestId('chat-input').pressSequentially('@')
  await expect(page.getByRole('button', { name: 'Researcher One' })).toBeVisible()
  await page.keyboard.press('Backspace')
}

/** Sends the text; the body of the request that carries it. */
async function send(page: Page, text: string, path: string) {
  await page.getByTestId('chat-input').pressSequentially(text)
  const sent = page.waitForRequest(request => request.method() === 'POST' && request.url().endsWith(`/api/v1/${path}`))
  await page.keyboard.press('Enter')
  return JSON.stringify((await sent).postDataJSON())
}

const attach = (page: Page, ...names: string[]) => page.locator('input[type="file"]').first()
  .setInputFiles(names.map(name => ({ name, mimeType: 'text/plain', buffer: Buffer.from('text') })))

/** Resolves once the page has the answer to its catalog request. */
const catalogAnswer = async (page: Page) =>
  (await page.waitForResponse(response => isCatalog(new URL(response.url())))).finished()

for (const [place, path, request] of [['a new chat', '/chat', 'rooms'], ['an open chat', '/room/room-1', 'rooms/room-1/messages']]) {
  test(`a mention typed in one go in ${place} reaches the agent it names`, async ({ page }) => {
    const answered = catalogAnswer(page)
    await openChat(page, path)
    await answered
    expect(await send(page, '@Researcher One do this', request)).toContain('agent-1')
  })
}

for (const [state, catalog, answers] of [
  ['is loading', () => {}, false],
  ['did not load', (route: Route) => route.fulfill({ status: 500, json: {} }), true],
] as const) {
  test(`the name of an inactive agent reaches no other agent when the catalog ${state}`, async ({ page }) => {
    const answered = answers ? catalogAnswer(page) : undefined
    await openChat(page, '/chat', catalog)
    await answered
    const body = await send(page, '@Researcher Nine do this', 'rooms')
    expect(body).toContain('@Researcher Nine do this')
    expect(body).not.toContain('agent-0')
  })
}

test('the keyboard reaches, shows and uses the button that removes an attachment', async ({ page }) => {
  await openChat(page)
  await attach(page, 'notes.txt', 'plan.txt')
  const remove = page.getByRole('button', { name: 'Remove notes.txt' })
  await expect(remove).toHaveCSS('opacity', '0')
  await page.getByText('notes.txt').hover()
  await expect(remove).toHaveCSS('opacity', '1')
  await page.mouse.move(0, 0)
  await expect(remove).toHaveCSS('opacity', '0')
  await page.getByTestId('chat-input').focus()
  await page.keyboard.press('Shift+Tab')
  await expect(page.getByRole('button', { name: 'Remove plan.txt' })).toBeFocused()
  await page.keyboard.press('Shift+Tab')
  await expect(remove).toBeFocused()
  await expect(remove).toHaveCSS('opacity', '1')
  await page.keyboard.press('Enter')
  await expect(remove).toHaveCount(0)
  await expect(page.getByText('plan.txt')).toBeVisible()
  await expect(page.getByTestId('chat-input')).toBeFocused()
})

test.describe('on a touch screen', () => {
  test.use({ hasTouch: true, isMobile: true, viewport: { width: 375, height: 800 } })

  test('the button that removes an attachment is visible and works', async ({ page }) => {
    await openChat(page)
    await attach(page, 'notes.txt')
    const remove = page.getByRole('button', { name: 'Remove notes.txt' })
    await expect(remove).toHaveCSS('opacity', '1')
    await remove.tap()
    await expect(page.getByText('notes.txt')).toHaveCount(0)
  })
})
