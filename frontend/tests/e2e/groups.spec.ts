import { expect, test, type Page, type Request } from '@playwright/test'
import { mockApi } from './fixtures/mock-api'

// Mocked API answers: it needs no backend, no account and no agent.
const HOUR = 3_600_000
const ago = (ms: number) => new Date(Date.now() - ms).toISOString()

const agent = (agent_id: string, name: string, more: object = {}) => ({
  agent_id, name, description: `${name} does one thing and says so in a sentence.`, version: '1.0.0', provider_organization: null, icon_url: null,
  documentation_url: null, provider_id: 'owner', status: 'active', source: 'cloud', inactive_reason: null, is_public: false, call_count: 0,
  capabilities: { streaming: false, push_notifications: false, state_transition_history: false, extensions: false },
  default_input_modes: ['text'], default_output_modes: ['text'], skills: [], ...more,
})
const AGENTS = [
  agent('a1', 'Test Agent'), agent('a2', 'Docs Agent', { status: 'inactive' }), agent('a3', 'Weather Agent', { source: 'bundled', status: 'inactive', inactive_reason: 'provider_not_configured' }),
  agent('a4', 'An agent with a very long name that does not fit', { source: 'local' }), agent('a5', 'Billing Agent'), agent('a6', 'Travel Agent'), agent('a7', 'Research Agent'),
]
type Group = { group_id: string; name: string; description: string; type: string; owner_id: string; agents: string[] }
const group = (group_id: string, name: string, agents: string[], description = ''): Group => ({ group_id, name, description, type: 'user', owner_id: 'owner', agents })
const GROUPS = [
  group('g1', 'Engineering', ['a1', 'a2', 'gone', 'a3'], 'For the release.'),
  group('g2', 'Travel', ['a3', 'a6'], 'Preset team for the “Travel Planner” use case. [hybro-use-case:travel-planner]'),
]
const session = (index: number) => ({
  session_id: `session-${index}`, state: 'completed', reason: null, title: `Release ${index}`, status: 'open', conversation_id: null,
  agents: [{ agent_id: 'a1', name: 'Test Agent' }], client_label: null, client: { client_id: 'c', name: 'CI', has_token: true },
  opened_at: ago(3 * HOUR), last_activity_at: ago((2 + index) * HOUR), closed_at: null, paused_agent_id: null, waiting_question: null, total_steps: 1, steps: [],
})
const USAGE = {
  since: ago(29 * 24 * HOUR), days: [], sessions: 5, finished: 5, failed: 0, sessions_by_day: [], failed_by_day: [], clients: [], rules: [],
  agents: [{ agent_id: 'a1', sessions: 5, finished: 5, failed: 0, last_session_at: ago(2 * HOUR), sessions_by_day: [], failed_by_day: [] }],
}

/** Answers for the pages, with groups that can change. Returns those, and the queries of the sessions list. */
async function open(page: Page, path: string, groups: Group[] = GROUPS, agents = AGENTS) {
  const state = { groups: structuredClone(groups), queries: [] as URLSearchParams[] }
  const change = (id: string) => (request: Request) => {
    const at = state.groups.findIndex(item => item.group_id === id)
    if (at < 0) return { success: false, error: 'Agent group not found', status_code: 404 }
    if (request.method() === 'DELETE') state.groups.splice(at, 1)
    else state.groups[at] = { ...state.groups[at], ...request.postDataJSON() }
    return { success: true, group: state.groups[at] }
  }
  await mockApi(page, {
    'agent/getAllAgents': { success: true, agents },
    'agent/getAgent/me': { success: true, agents: [] },
    'agent/getAgent/a1': { success: true, agent: AGENTS[0] },
    agentGroups: (request: Request) => {
      if (request.method() === 'GET') return { success: true, groups: state.groups }
      const made = { ...group('new', '', []), ...request.postDataJSON() }
      state.groups.push(made)
      return { success: true, group: made }
    },
    ...Object.fromEntries([...groups.map(item => item.group_id), 'new'].map(id => [`agentGroups/${id}`, change(id)])),
    'sessions/usage': USAGE,
    sessions: (request: Request) => {
      state.queries.push(new URL(request.url()).searchParams)
      return { sessions: Array.from({ length: 5 }, (_, index) => session(index)), has_more: false, total: 5, next_cursor: null }
    },
    clients: { clients: [] },
    'setup/status': { state: 'configured', provider: 'deepseek', auth: 'api_key', text_model: 'deepseek-flash', image_model: null, image_size: '1024x1024', last_error: null },
  })
  await page.goto(path)
  return state
}
const row = (page: Page, name: string) => page.getByRole('row').filter({ has: page.getByRole('link', { name, exact: true }) })
const fits = (page: Page) => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)

test('a group is made, edited and deleted', async ({ page }) => {
  const state = await open(page, '/groups')
  await expect(row(page, 'Engineering')).toContainText('4 agents')
  await page.getByRole('button', { name: 'Create group' }).click()
  const create = page.getByRole('dialog', { name: 'Create group' })
  await expect(create.getByLabel('Name', { exact: true })).toBeFocused()
  await page.keyboard.type('Finance')
  await create.getByRole('checkbox', { name: 'Billing Agent' }).click()
  await create.getByText('Weather Agent').click()
  await create.getByRole('button', { name: 'Create group' }).click()
  await expect(page).toHaveURL('/groups/new')
  await expect(page.getByText('Group created.')).toBeVisible()
  await expect(page.getByRole('heading', { level: 1, name: 'Finance' })).toBeVisible()
  expect(state.groups.at(-1)).toMatchObject({ name: 'Finance', agents: ['a5', 'a3'] })

  await page.getByRole('button', { name: 'Actions for Finance' }).click()
  await page.getByRole('menuitem', { name: 'Edit' }).click()
  const edit = page.getByRole('dialog', { name: 'Edit group' })
  await edit.getByLabel('Name', { exact: true }).fill('Money')
  await edit.getByRole('button', { name: 'Save' }).click()
  await expect(page.getByRole('heading', { level: 1, name: 'Money' })).toBeVisible()
  await expect(page.getByRole('button', { name: 'Actions for Money' })).toBeFocused()

  await page.keyboard.press('Enter')
  await page.getByRole('menuitem', { name: 'Delete' }).click()
  await page.getByRole('alertdialog', { name: 'Delete Money?' }).getByRole('button', { name: 'Delete' }).click()
  await expect(page).toHaveURL('/groups')
  await expect(page.getByText('Group deleted.')).toBeVisible()
  await expect(row(page, 'Engineering')).toBeVisible()
  await expect(row(page, 'Money')).toHaveCount(0)
})

test('the row, the side pane and the page of a group agree', async ({ page }) => {
  const state = await open(page, '/groups')
  await expect(row(page, 'Engineering')).toContainText('2 h ago')
  await row(page, 'Engineering').getByRole('link').focus()
  await page.keyboard.press('Space')
  const pane = page.getByRole('dialog', { name: 'Group Engineering' })
  for (const text of ['For the release.', 'Weather Agent', 'Deleted agent', 'Release 0', 'Release 3']) await expect(pane.getByText(text, { exact: true })).toBeVisible()
  await expect(pane.getByText('Release 4')).toHaveCount(0)
  await pane.getByRole('link', { name: 'Open' }).click()
  await expect(page).toHaveURL('/groups/g1')
  await page.getByRole('tab', { name: 'Sessions (5)' }).click()
  await expect(page).toHaveURL('/groups/g1?tab=sessions')
  await expect(page.getByRole('table', { name: 'Sessions' }).getByRole('row')).toHaveCount(6)
  // The bell reads sessions too, without an agent.
  const asked = state.queries.filter(query => query.has('active_since'))
  expect(asked.length).toBeGreaterThan(0)
  for (const query of asked) expect(query.getAll('agent_id')).toEqual(['a1', 'a2', 'gone', 'a3'])
  await page.getByRole('tab', { name: 'Overview' }).click()
  await page.getByRole('link', { name: 'Test Agent', exact: true }).click()
  await expect(page).toHaveURL('/agents/a1')
  await page.getByRole('main').getByRole('link', { name: 'Engineering' }).click()
  await expect(page).toHaveURL('/groups/g1')
})

test('a chat starts with the group', async ({ page }) => {
  await open(page, '/groups/g1')
  await page.getByRole('button', { name: 'Actions for Engineering' }).click()
  await page.getByRole('menuitem', { name: 'Chat' }).click()
  await expect(page).toHaveURL('/chat')
  await expect(page.getByRole('main').getByRole('button', { name: 'Engineering' })).toBeVisible()
})

test('the chat can be used after a window of its group picker', async ({ page }) => {
  await open(page, '/chat')
  const picker = page.locator('#group-picker')
  for (const [action, name, button] of [['Edit', 'Edit group', 'Cancel'], ['Delete', 'Delete Engineering?', 'Delete']]) {
    await picker.click()
    await page.getByTitle(`${action} Engineering`).click()
    const window = page.getByRole(action === 'Edit' ? 'dialog' : 'alertdialog', { name })
    await window.getByRole('button', { name: button, exact: true }).click()
    await expect(window).toHaveCount(0)
    await expect(picker).toBeFocused()
  }
  await picker.click()
  await expect(page.getByRole('menuitem', { name: /^Travel/ })).toBeVisible()
  await expect(page.getByRole('menuitem', { name: /^Engineering/ })).toHaveCount(0)
})

for (const width of [1440, 900, 640, 390]) {
  test(`list, page and window fit at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 800 })
    const long = 'Averylongnamewithoutanyspaceinit'.repeat(3)
    const many = Array.from({ length: 20 }, (_, index) => agent(`m${index}`, `Agent ${index}`))
    await open(page, '/groups', [{ ...GROUPS[0], name: long, description: long }, GROUPS[1]], [...AGENTS, ...many])
    await expect(row(page, long)).toBeVisible()
    const cells = await row(page, long).evaluate(line => [...line.querySelectorAll('td')].filter(cell => cell.getClientRects().length).map(cell => cell.getBoundingClientRect().width))
    expect(Math.min(...cells)).toBeGreaterThan(70)
    // Its last use is in its column or below the name, once.
    expect(await row(page, long).locator('time').evaluateAll(all => all.filter(time => time.getClientRects().length).length)).toBe(1)
    expect(await fits(page)).toBe(true)
    await page.getByRole('button', { name: 'Create group' }).click()
    const create = page.getByRole('dialog', { name: 'Create group' })
    await expect(create.getByRole('checkbox')).toHaveCount(27)
    // Only the list of agents scrolls.
    expect(await create.evaluate(element => element.scrollHeight - element.clientHeight)).toBe(0)
    const box = (await create.boundingBox())!
    expect(box.width).toBeLessThanOrEqual(Math.min(520, width - 24))
    expect(box.x).toBeGreaterThanOrEqual(12)
    await page.goto('/groups/g1')
    await expect(page.getByRole('heading', { level: 1, name: long })).toBeVisible()
    expect(await fits(page)).toBe(true)
    await page.getByRole('tab', { name: 'Sessions (5)' }).click()
    await expect(page.getByRole('table', { name: 'Sessions' })).toBeVisible()
    expect(await fits(page)).toBe(true)
  })
}

const ball = (page: Page, name: string) => page.getByRole('button', { name: new RegExp(`^${name}, (group|agent)`) })
const middle = async (page: Page, name: string) => {
  const box = (await ball(page, name).locator('.dot').boundingBox())!
  return { x: box.x + box.width / 2, y: box.y + box.height / 2 }
}
/** The balls and their names, and the map around them. */
const drawn = (page: Page) => page.locator('.groups-map').evaluate(map => {
  const box = (element: Element) => { const { left, right, top, bottom } = element.getBoundingClientRect(); return { left, right, top, bottom } }
  return { map: box(map), balls: [...map.querySelectorAll('.ball')].map(item => ({ id: item.id, dot: box(item.querySelector('.dot')!), name: box(item.querySelector('text')!) })) }
})
/** The view moves with an animation. */
const settled = async (page: Page) => {
  let before = ''
  await expect.poll(async () => { const was = before; before = JSON.stringify(await drawn(page)); return was === before }, { intervals: [120] }).toBe(true)
}

for (const width of [1440, 900, 390]) for (const colorScheme of ['dark', 'light'] as const) {
  test(`the map shows every ball and name at ${width}px, ${colorScheme}`, async ({ page }) => {
    await page.emulateMedia({ colorScheme })
    await page.setViewportSize({ width, height: 844 })
    await open(page, '/groups?view=map')
    await expect(page.locator('.ball')).toHaveCount(9)
    await settled(page)
    const { map, balls } = await drawn(page)
    const over = (a: typeof map, b: typeof map) => a.left < b.right - 0.5 && b.left < a.right - 0.5 && a.top < b.bottom - 0.5 && b.top < a.bottom - 0.5
    for (const { id, dot, name } of balls) {
      for (const box of [dot, name]) expect(box.left >= map.left && box.right <= map.right && box.top >= map.top && box.bottom <= map.bottom, id).toBe(true)
      for (const other of balls) if (other.id !== id) expect(over(name, other.name) || over(name, other.dot), `${id} over ${other.id}`).toBe(false)
    }
    // Nothing scrolls, and the buttons and the legend are free of names.
    expect(await page.evaluate(() => [document.documentElement.scrollHeight - innerHeight, document.documentElement.scrollWidth - innerWidth])).toEqual([0, 0])
    for (const part of [page.locator('.groups-map .legend:visible'), page.locator('div:has(> [aria-label="Zoom in"])')]) {
      const box = await part.evaluate(element => { const { left, right, top, bottom } = element.getBoundingClientRect(); return { left, right, top, bottom } })
      for (const { id, name, dot } of balls) expect(over(name, box) || over(dot, box), id).toBe(false)
    }
  })
}

test('a side pane has a line around it in dark only', async ({ page }) => {
  await open(page, '/groups')
  await row(page, 'Engineering').getByRole('link').focus()
  await page.keyboard.press('Space')
  const pane = page.getByRole('dialog', { name: 'Group Engineering' })
  const look = (theme: string) => pane.evaluate((element, value) => {
    document.documentElement.classList.remove('light', 'dark')
    document.documentElement.classList.add(value)
    const probe = document.body.appendChild(document.createElement('i'))
    probe.style.color = 'hsl(var(--color-input))'
    const line = getComputedStyle(probe).color
    probe.remove()
    return { line: getComputedStyle(element).boxShadow.includes(`${line} 0px 0px 0px 1px`), width: element.clientWidth }
  }, theme)
  const [light, dark] = [await look('light'), await look('dark')]
  expect([light.line, dark.line]).toEqual([false, true])
  expect(dark.width).toBe(light.width)
})

test('a ball dragged pulls its neighbors and is let go', async ({ page }) => {
  await open(page, '/groups?view=map')
  await settled(page)
  const start = await middle(page, 'Test Agent')
  const hub = await middle(page, 'Engineering')
  await page.mouse.move(start.x, start.y)
  await page.mouse.down()
  await page.mouse.move(start.x + 150, start.y + 60, { steps: 8 })
  await expect.poll(async () => { const now = await middle(page, 'Engineering'); return Math.hypot(now.x - hub.x, now.y - hub.y) }).toBeGreaterThan(5)
  // It is under the pointer with the next step of the movement.
  await expect.poll(async () => { const now = await middle(page, 'Test Agent'); return Math.hypot(now.x - start.x - 150, now.y - start.y - 60) }).toBeLessThan(1)
  const held = await middle(page, 'Test Agent')
  await page.mouse.up()
  await expect.poll(async () => { const now = await middle(page, 'Test Agent'); return Math.hypot(now.x - held.x, now.y - held.y) }).toBeGreaterThan(3)
  await expect(page.getByRole('dialog')).toHaveCount(0)
})

for (const width of [1440, 900, 390]) {
  test(`the map and the pane at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 844 })
    await open(page, '/groups?view=map')
    await settled(page)
    const before = await drawn(page)
    const at = await middle(page, 'Engineering')
    await page.mouse.click(at.x, at.y)
    const pane = page.getByRole('dialog', { name: 'Group Engineering' })
    await expect(pane).toBeVisible()
    await settled(page)
    const { left } = (await pane.evaluate(element => ({ left: (element as HTMLElement).offsetLeft })))
    if (width === 1440) {
      const { balls } = await drawn(page)
      for (const id of ['ball-group:g1', 'ball-agent:a1', 'ball-agent:a2', 'ball-agent:a3']) expect(balls.find(ball => ball.id === id)!.name.right).toBeLessThan(left)
    } else expect(await drawn(page)).toEqual(before)
    // Only the chosen ball and its neighbors are bright.
    await expect(page.locator('.ball.dim')).toHaveCount(5)
    // With the mouse: after a key the focused ball stays bright.
    await pane.getByRole('button', { name: 'Close' }).click()
    await expect(pane).toHaveCount(0)
    await expect(ball(page, 'Engineering')).toBeFocused()
    await page.mouse.move(2, 2)
    await expect(page.locator('.ball.dim')).toHaveCount(0)
    await settled(page)
    expect(await drawn(page)).toEqual(before)
  })
}

test.describe('with touch', () => {
  test.use({ hasTouch: true, viewport: { width: 390, height: 844 } })

  test('a tap on a ball does not press the pane that opens over it', async ({ page }) => {
    await open(page, '/groups?view=map')
    await settled(page)
    await page.evaluate(() => document.addEventListener('click', event => {
      if ((event.target as Element).closest('[role="dialog"]')) document.body.dataset.pressed = 'pane'
    }, true))
    const at = await middle(page, 'Engineering')
    await page.touchscreen.tap(at.x, at.y)
    const pane = page.getByRole('dialog', { name: 'Group Engineering' })
    await expect(pane).toBeVisible()
    // The browser sends the click of a tap after it.
    await page.waitForTimeout(300)
    await expect(page.locator('body')).not.toHaveAttribute('data-pressed')
    await expect(pane).toBeVisible()
  })
})

test('the map opens agents too, and closes with the list', async ({ page }) => {
  await open(page, '/groups')
  await page.getByRole('radio', { name: 'Map' }).click()
  await expect(page).toHaveURL('/groups?view=map')
  await settled(page)
  await ball(page, 'Travel').focus()
  await page.keyboard.press('Enter')
  await expect(page.getByRole('dialog', { name: 'Group Travel' })).toBeFocused()
  await ball(page, 'Billing Agent').focus()
  await page.keyboard.press('Enter')
  const pane = page.getByRole('dialog', { name: 'Agent Billing Agent' })
  await expect(pane).toBeFocused()
  // The pane covers the switch, so only the keyboard gets there.
  await page.getByRole('radio', { name: 'Map' }).focus()
  await page.keyboard.press('ArrowLeft')
  await expect(pane).toHaveCount(0)
  await expect(page.getByRole('radio', { name: 'List' })).toBeFocused()
  await expect(page).toHaveURL('/groups')
  await expect(row(page, 'Engineering')).toBeVisible()
})
