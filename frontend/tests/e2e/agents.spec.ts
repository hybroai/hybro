import { createServer, type RequestListener } from 'node:http'
import type { AddressInfo } from 'node:net'
import { expect, test, type Page, type Request } from '@playwright/test'
import { mockApi, stopAnimations } from './fixtures/mock-api'

// Mocked API answers: it needs no backend, no account and no agent.
const SECRET = 'https://agents.example.com/secret-path'
const HOUR = 3_600_000
const ago = (ms: number) => new Date(Date.now() - ms).toISOString()

const agent = (agent_id: string, name: string, more: object = {}) => ({
  agent_id, name, description: `${name} does one thing and says so in a sentence.`, version: '1.0.0', provider_organization: null, icon_url: null,
  documentation_url: null, provider_id: 'owner', status: 'active', source: 'cloud', inactive_reason: null, is_public: false, call_count: 0,
  capabilities: { streaming: false, push_notifications: false, state_transition_history: false, extensions: false },
  default_input_modes: ['text'], default_output_modes: ['text'],
  skills: [{ id: 'one', name: 'Do the one thing', description: 'It does it.', tags: [], examples: ['Do it for the release.'] }], ...more,
})
const AGENTS = [
  agent('agent:1', 'Test Agent'),
  agent('agent-2', 'Docs Agent', { status: 'inactive' }),
  agent('agent-3', 'Weather Agent', { source: 'bundled', provider_id: null, status: 'inactive', inactive_reason: 'provider_not_configured' }),
  agent('agent-4', 'An agent with a very long name that does not fit into the table', { source: 'local' }),
]
const DAYS = 30
const perDay = (last: number) => [...Array.from({ length: DAYS - 1 }, () => 0), last]
const USAGE = {
  since: ago(29 * 24 * HOUR), days: Array.from({ length: DAYS }, (_, index) => ago((DAYS - 1 - index) * 24 * HOUR).slice(0, 10)),
  sessions: 50, finished: 46, failed: 3, sessions_by_day: perDay(50), failed_by_day: perDay(3), clients: [], rules: [],
  agents: [{ agent_id: 'agent:1', sessions: 46, finished: 44, failed: 1, last_session_at: ago(2 * HOUR), sessions_by_day: perDay(46), failed_by_day: perDay(2) }],
}
const session = (index: number) => ({
  session_id: `session-${index}`, state: 'completed', reason: null, title: `Release ${index}`, status: 'open', conversation_id: null,
  agents: [{ agent_id: 'agent:1', name: 'Test Agent' }], client_label: null, client: { client_id: 'c', name: 'CI', has_token: true },
  opened_at: ago(3 * HOUR), last_activity_at: ago((2 + index) * HOUR), closed_at: null, paused_agent_id: null, waiting_question: null, total_steps: 1, steps: [],
})
/** How many sessions fit, as the backend counts them. */
const totalOf = (query: URLSearchParams) => (query.get('failed') === 'true' ? 3 : query.get('agent_id') === 'agent:1' ? 46 : query.has('active_since') ? 50 : 60)

/** Answers for the pages; returns the queries of the sessions list so far. */
async function open(page: Page, path: string, answers: object = {}) {
  const queries: URLSearchParams[] = []
  await mockApi(page, {
    'agent/getAllAgents': { success: true, agents: AGENTS },
    'agent/getAgent/me': { success: true, agents: [] },
    ...Object.fromEntries(AGENTS.map(item => [`agent/getAgent/${encodeURIComponent(item.agent_id)}`, { success: true, agent: item }])),
    agentGroups: { success: true, groups: [{ group_id: 'g1', name: 'Engineering', type: 'user', owner_id: 'owner', agents: ['agent:1', 'agent-3'] }] },
    'sessions/usage': USAGE,
    sessions: (request: Request) => {
      const query = new URL(request.url()).searchParams
      queries.push(query)
      return { sessions: Array.from({ length: 5 }, (_, index) => session(index)), has_more: false, total: totalOf(query), next_cursor: null }
    },
    'agent/agent%3A1/address': { address: SECRET },
    clients: { clients: [] },
    'setup/status': { state: 'configured', provider: 'deepseek', auth: 'api_key', text_model: 'deepseek-flash', image_model: null, image_size: '1024x1024', last_error: null },
    ...answers,
  })
  await page.goto(path)
  return queries
}
const row = (page: Page, name: string) => page.getByRole('row').filter({ has: page.getByRole('link', { name, exact: true }) })
const names = (page: Page) => page.getByRole('table', { name: 'Agents' }).getByRole('row').getByRole('link').allTextContents()
/** Midnight 29 days ago in the browser's zone, where the figures start. */
const start = (page: Page) => page.evaluate(() => {
  const day = new Date()
  return new Date(day.getFullYear(), day.getMonth(), day.getDate() - 29).toISOString()
})

test('filters live in the address, and Back leaves the list', async ({ page }) => {
  await open(page, '/sessions')
  await page.getByRole('navigation', { name: 'Console' }).getByRole('link', { name: 'Agents' }).click()
  await expect(row(page, 'Test Agent')).toContainText('2 h ago')
  await expect(row(page, 'Docs Agent')).toContainText('Not in the last 30 days')
  await page.getByRole('combobox', { name: 'Group' }).selectOption({ label: 'Engineering' })
  await page.getByRole('combobox', { name: 'Sort' }).selectOption({ label: 'Last used' })
  await expect(page).toHaveURL('/agents?group=g1&sort=used&dir=desc')
  expect(await names(page)).toEqual(['Test Agent', 'Weather Agent'])
  await page.reload()
  await expect(row(page, 'Weather Agent')).toBeVisible()
  expect(await names(page)).toEqual(['Test Agent', 'Weather Agent'])
  await page.goBack()
  await expect(page).toHaveURL('/sessions')
})

test('the row, the side pane and the page of an agent show the same figures', async ({ page }) => {
  const queries = await open(page, '/agents')
  await row(page, 'Test Agent').getByRole('link').focus()
  await page.keyboard.press('Space')
  const pane = page.getByRole('dialog', { name: 'Agent Test Agent' })
  for (const text of ['46 in the last 30 days', '2.3%', '2 h ago', 'Engineering', 'Release 0', 'Release 3']) await expect(pane.getByText(text)).toBeVisible()
  await expect(pane.getByText('Release 4')).toHaveCount(0)
  await pane.getByRole('link', { name: 'Open' }).click()

  await expect(page).toHaveURL('/agents/agent%3A1')
  await expect(page.getByRole('region', { name: 'Sessions' })).toContainText('46')
  await expect(page.getByRole('region', { name: 'Error rate' })).toContainText('2.3%1 of 44 finished sessions')
  await expect(page.getByRole('region', { name: 'Last used' })).toContainText('2 h agoRelease 0')
  await page.getByRole('tab', { name: 'Sessions (46)' }).click()
  await expect(page).toHaveURL('/agents/agent%3A1?tab=sessions')
  await expect(page.getByRole('table', { name: 'Sessions' }).getByRole('row')).toHaveCount(6)
  // The tab lists what the figure counts.
  const asked = queries.filter(query => query.has('agent_id'))
  expect(new Set(asked.map(query => `${query.get('agent_id')} ${query.get('active_since')}`))).toEqual(new Set([`agent:1 ${await start(page)}`]))
  await page.reload()
  await expect(page.getByRole('tab', { name: 'Sessions (46)' })).toHaveAttribute('aria-selected', 'true')
})

test('the address is read only when asked for, and stays nowhere', async ({ page }) => {
  const lines: string[] = []
  const reads: string[] = []
  page.on('console', line => lines.push(line.text()))
  page.on('request', request => { if (request.url().endsWith('/address')) reads.push(request.url()) })
  await open(page, '/agents/agent%3A1')
  await expect(page.getByRole('button', { name: 'Show address' })).toBeVisible()
  expect(reads).toHaveLength(0)
  await page.getByRole('button', { name: 'Show address' }).click()
  await expect(page.getByText(SECRET)).toBeVisible()
  await page.getByRole('button', { name: 'Hide address' }).click()
  await expect(page.getByText(SECRET)).toHaveCount(0)
  const kept = await page.evaluate(() => JSON.stringify([location.href, history.state, { ...localStorage }, { ...sessionStorage }, document.documentElement.outerHTML]))
  expect(kept + lines.join()).not.toContain('secret-path')
})

test('adding an agent checks it first, and Back does not open the window again', async ({ page }) => {
  const lines: string[] = []
  const urls: string[] = []
  page.on('console', line => lines.push(line.text()))
  page.on('request', request => urls.push(request.url()))
  let problems = ["Field 'skills' array is empty."]
  const added = agent('agent-9', 'Support Agent')
  await open(page, '/', {
    'inspectionCenter/inspectAgentCard': () => ({ agent_url: SECRET, agent_card: { ...added, url: SECRET }, result: problems, status_code: problems.length ? 422 : 200 }),
    'agent/registerAgent': { success: true, agent: added },
    'agent/getAgent/agent-9': { success: true, agent: added },
  })
  await page.getByRole('navigation', { name: 'Console' }).getByRole('link', { name: 'Agents' }).click()
  await page.getByRole('button', { name: 'Add agent' }).click()
  await expect(page).toHaveURL('/agents?add=1')
  const window_ = page.getByRole('dialog', { name: 'Add agent' })
  await expect(window_.getByLabel('Agent address')).toBeFocused()
  await page.keyboard.press('Escape')
  await expect(page).toHaveURL('/agents')
  await expect(page.getByRole('button', { name: 'Add agent' })).toBeFocused()

  await page.keyboard.press('Enter')
  await page.keyboard.type(SECRET)
  await page.keyboard.press('Enter')
  await expect(window_).toContainText("This agent's card has problems:")
  problems = []
  await window_.getByRole('button', { name: 'Check again' }).click()
  await expect(window_).toContainText('Skills: Do the one thing')
  await window_.getByRole('button', { name: 'Add agent' }).click()
  await expect(page).toHaveURL('/agents/agent-9')
  await expect(page.getByRole('heading', { level: 1, name: 'Support Agent' })).toBeVisible()
  await expect(page.getByText('Support Agent added.')).toBeVisible()
  const kept = await page.evaluate(() => JSON.stringify([{ ...localStorage }, { ...sessionStorage }, document.documentElement.outerHTML]))
  expect(kept + lines.join() + urls.join()).not.toContain('secret-path')
  await page.goBack()
  await expect(page).toHaveURL('/')
})

test('deleting an agent asks first and goes back to the list', async ({ page }) => {
  let there = true
  await open(page, '/agents/agent%3A1', {
    'agent/getAllAgents': () => ({ success: true, agents: there ? AGENTS : AGENTS.slice(1) }),
    'agent/getAgent/agent%3A1': () => (there ? { success: true, agent: AGENTS[0] } : { success: false, error: 'Agent not found', status_code: 404 }),
    'agent/deleteAgent': () => {
      there = false
      return { success: true }
    },
  })
  const menu = page.getByRole('button', { name: 'Actions for Test Agent' })
  await menu.click()
  await page.getByRole('menuitem', { name: 'Delete' }).click()
  const question = page.getByRole('alertdialog', { name: 'Delete Test Agent?' })
  await question.getByRole('button', { name: 'Cancel' }).click()
  await expect(menu).toBeFocused()
  await menu.click()
  await page.getByRole('menuitem', { name: 'Delete' }).click()
  await question.getByRole('button', { name: 'Delete' }).click()
  await expect(page).toHaveURL('/agents')
  await expect(page.getByText('Test Agent deleted.')).toBeVisible()
  await expect(row(page, 'Docs Agent')).toBeVisible()
  await expect(row(page, 'Test Agent')).toHaveCount(0)
  await page.goto('/agents/agent%3A1')
  await expect(page.getByText("This agent isn't here anymore.")).toBeVisible()
})

test('an example starts a chat with the agent', async ({ page }) => {
  await open(page, '/agents/agent%3A1')
  await page.getByRole('button', { name: 'Do it for the release.' }).click()
  await expect(page).toHaveURL('/chat')
  await expect(page.getByRole('main').getByText('Do it for the release.')).toBeVisible()
  await expect(page.getByRole('main').getByRole('button', { name: 'Test Agent' })).toBeVisible()
})

test('the agents table shows every name and status, at every width', async ({ page }) => {
  test.slow()
  await page.setViewportSize({ width: 1440, height: 900 })
  await open(page, '/agents')
  await expect(row(page, 'Test Agent')).toContainText('2 h ago')
  await stopAnimations(page)
  const broken = []
  for (let width = 1440; width >= 360; width -= 24) {
    await page.setViewportSize({ width, height: 900 })
    await expect(page.getByRole('navigation', { name: 'Console' })).toHaveCount(width < 768 ? 0 : 1)
    const at = await page.getByRole('table', { name: 'Agents' }).evaluate(table => {
      const shown = (element: Element) => element.getClientRects().length > 0
      const rows = [...table.querySelectorAll('tbody tr')]
      return {
        // A name is cut only when it has no room.
        name: Math.min(...rows.map(line => line.querySelector('a')!.getBoundingClientRect().width)),
        cut: rows.some(line => { const cell = line.querySelector('td.whitespace-nowrap')!; return cell.scrollWidth > cell.clientWidth }),
        // One agent was used: the time is in its column or below the name.
        times: [...table.querySelectorAll('time')].filter(shown).length,
        overflow: Math.max(table.parentElement!.scrollWidth - table.parentElement!.clientWidth, document.documentElement.scrollWidth - innerWidth),
      }
    })
    if (at.name < 120 || at.cut || at.times !== 1 || at.overflow > 0) broken.push({ width, ...at })
  }
  expect(broken).toEqual([])
})

for (const width of [1440, 900, 390]) {
  test(`one agent and the window fit at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 800 })
    const long = { ...AGENTS[0], name: 'Averylongnamewithoutanyspaceinit'.repeat(3), skills: [{ id: 'x', name: 'Skill', description: 'Text', tags: [], examples: ['A long example '.repeat(12)] }] }
    await open(page, '/agents/agent%3A1', { 'agent/getAgent/agent%3A1': { success: true, agent: long } })
    const fits = () => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)
    await expect(page.getByRole('button', { name: /A long example/ })).toBeVisible()
    expect(await fits()).toBe(true)
    await page.getByRole('tab', { name: 'Sessions (46)' }).click()
    await expect(page.getByRole('table', { name: 'Sessions' })).toBeVisible()
    expect(await fits()).toBe(true)
    await page.goto('/agents?add=1')
    const box = (await page.getByRole('dialog', { name: 'Add agent' }).boundingBox())!
    expect(box.width).toBeLessThanOrEqual(Math.min(520, width - 24))
    expect(box.x).toBeGreaterThanOrEqual(12)
  })
}

test('the Overview counts what its links list', async ({ page }) => {
  const queries = await open(page, '/')
  await expect(page.getByRole('region', { name: 'Sessions', exact: true })).toContainText('50')
  await expect(page.getByRole('region', { name: 'Agents' })).toContainText('1With sessions in the last 30 days')
  expect(await names(page)).toEqual(['Test Agent', AGENTS[3].name, 'Docs Agent', 'Weather Agent'])
  await page.getByRole('link', { name: '3 of 46 finished sessions' }).click()
  await expect(page).toHaveURL('/sessions?updated=30d&failed=1')
  await expect(page.getByRole('button', { name: 'Remove filter: Failed' })).toBeVisible()
  // The list asks from where the figure starts, and says the same number.
  await expect(page.getByRole('status').filter({ hasText: /^3 sessions$/ })).toBeAttached()
  expect(queries.find(query => query.has('failed'))?.toString()).toBe(new URLSearchParams({ active_since: await start(page), failed: 'true' }).toString())
  await page.goBack()
  await page.getByRole('combobox', { name: 'Agent' }).selectOption({ label: 'Test Agent' })
  await expect(page.getByRole('img', { name: '46 sessions in the last 30 days, per day' })).toBeVisible()
  await page.getByRole('link', { name: 'View sessions' }).click()
  await expect(page).toHaveURL('/sessions?agent=agent%3A1&updated=30d')
  await expect(page.getByRole('status').filter({ hasText: /^46 sessions$/ })).toBeAttached()
  expect(queries.find(query => query.has('agent_id'))?.toString()).toBe(new URLSearchParams({ agent_id: 'agent:1', active_since: await start(page) }).toString())
})

for (const width of [1440, 900, 640, 390]) {
  test(`the Overview fits at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 })
    await open(page, '/')
    await stopAnimations(page)
    const chart = page.getByRole('img', { name: '50 sessions in the last 30 days, per day' })
    await expect(chart).toBeVisible()
    await expect(row(page, 'Test Agent')).toContainText('2 h ago')
    const at = await chart.evaluate(element => {
      const box = element.getBoundingClientRect()
      const labels = [...element.querySelectorAll('[data-day-label]')].map(label => label.getBoundingClientRect()).filter(label => label.width)
      const bars = [...element.querySelectorAll('[data-day]')].at(-1)!.firstElementChild!.getBoundingClientRect()
      return {
        overflow: document.documentElement.scrollWidth - innerWidth,
        apart: labels.every((label, index) => !index || label.left > labels[index - 1].right + 4),
        inside: labels.every(label => label.right <= innerWidth),
        // 50 of the highest line, 60.
        height: Math.abs(bars.height / box.height - 50 / 60) < 0.01,
      }
    })
    expect(at).toEqual({ overflow: 0, apart: true, inside: true, height: true })
    const today = chart.locator('[data-day]').last()
    await today.hover()
    await expect(page.getByRole('tooltip')).toContainText('Today50 sessions, 3 failed')
  })
}

// A 48 x 24 picture, so that a wide icon is there too.
const PICTURE = '<svg xmlns="http://www.w3.org/2000/svg" width="48" height="24"><rect width="48" height="24" fill="teal"/></svg>'

/** A server of an agent on this computer: another port of the host that the console's cookie belongs to. */
async function agentServer(answer: RequestListener) {
  const cookies: (string | undefined)[] = []
  const server = createServer((request, response) => {
    cookies.push(request.headers.cookie)
    answer(request, response)
  })
  await new Promise<void>(resolve => { server.listen(0, resolve) })
  return { cookies, port: (server.address() as AddressInfo).port, close: () => server.close() }
}

test('an agent shows its own icon, and its server never gets the sign-in cookie', async ({ page, context, baseURL }) => {
  const host = new URL(baseURL!).hostname
  const icons = await agentServer((_request, response) => {
    response.writeHead(200, { 'Content-Type': 'image/svg+xml', 'Access-Control-Allow-Origin': '*', 'Cache-Control': 'no-store' }).end(PICTURE)
  })
  const closed = await agentServer((_request, response) => { response.writeHead(200, { 'Content-Type': 'image/svg+xml' }).end(PICTURE) })
  // Sends the browser on to the first one.
  const other = await agentServer((_request, response) => {
    response.writeHead(302, { Location: `http://${host}:${icons.port}/by-way-of`, 'Access-Control-Allow-Origin': '*' }).end()
  })
  try {
    // Obviously made up; like the real one it belongs to the host, whatever the port.
    await context.addCookies([{ name: 'hybro_made_up', value: 'not-a-secret', domain: host, path: '/', httpOnly: true, sameSite: 'Lax' }])
    const seen = page.waitForResponse(`http://${host}:${icons.port}/by-way-of`)
    await open(page, '/agents', { 'agent/getAllAgents': { success: true, agents: [
      agent('own', 'Own icon', { icon_url: `http://${host}:${icons.port}/own` }),
      agent('sent-on', 'Sent on', { icon_url: `http://127.0.0.1:${other.port}/icon` }),
      agent('closed', 'Not allowed', { icon_url: `http://${host}:${closed.port}/closed` }),
      agent('broken', 'Broken icon', { icon_url: 'data:image/png;base64,AAAA' }),
      agent('robot', 'No icon'),
    ] } })
    await seen
    /** The picture that is seen, in short. */
    const shown = (name: string) => row(page, name).evaluate(element => {
      const seen = [...element.querySelectorAll('img')].filter(img => img.getClientRects().length)
      return seen.length === 1 ? seen[0].crossOrigin ? 'icon' : 'robot' : `${seen.length} pictures`
    })
    for (const name of ['Own icon', 'Sent on']) await expect.poll(() => shown(name)).toBe('icon')
    await expect.poll(() => closed.cookies.length).toBeGreaterThan(0)
    for (const name of ['Not allowed', 'Broken icon', 'No icon']) await expect.poll(() => shown(name)).toBe('robot')
    const sizes = await page.getByRole('table', { name: 'Agents' }).locator('tbody tr').evaluateAll(rows => rows.map(element => {
      const tile = [...element.querySelectorAll('img')].find(img => img.getClientRects().length)!.parentElement!.getBoundingClientRect()
      return [element.getBoundingClientRect().height, tile.width, tile.height].map(Math.round).join()
    }))
    expect(sizes).toHaveLength(5)
    expect(new Set(sizes).size).toBe(1)
    const cookies = [icons, closed, other].flatMap(server => server.cookies)
    expect(cookies.length).toBeGreaterThanOrEqual(4)
    expect(cookies.filter(Boolean)).toEqual([])
  } finally {
    for (const server of [icons, closed, other]) server.close()
  }
})
