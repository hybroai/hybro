import { expect, test, type Page, type Route } from '@playwright/test'
import { mockApi, stopAnimations } from './fixtures/mock-api'

// Mocked API answers: a real rule would stop the other tests of the same run.
interface Rule { rule_id: string; kind: 'check'; agent_id: string | null; answer: 'ask' | 'deny' | 'allow'; enabled: boolean; created_at: string; updated_at: string }
const AT = '2026-12-01T10:00:00Z'
const rule = (rule_id: string, agent_id: string | null, answer: Rule['answer'], enabled = true): Rule => ({ rule_id, kind: 'check', agent_id, answer, enabled, created_at: AT, updated_at: AT })

const LONG = 'An agent with a very long name '.repeat(4).trim()
const agent = (agent_id: string, name: string) => ({
  agent_id, name, description: `${name} does one thing.`, version: '1.0.0', provider_organization: null, icon_url: null, documentation_url: null,
  provider_id: 'owner', status: 'active', source: 'cloud', inactive_reason: null, is_public: false, call_count: 0,
  capabilities: { streaming: false, push_notifications: false, state_transition_history: false, extensions: false },
  default_input_modes: ['text'], default_output_modes: ['text'], skills: [],
})
const AGENTS = [agent('deploy', 'Deploy Agent'), agent('billing', 'Billing Agent'), agent('docs', 'Docs Agent'), agent('long', LONG)]
const used = (rule_id: string, asked: number, waiting: number, refused: number, denied: number) => ({ rule_id, asked, waiting, refused, denied })
const RULES = [rule('r1', 'deploy', 'ask'), rule('r2', 'billing', 'deny'), rule('r3', 'long', 'ask', false), rule('r4', null, 'allow')]

/** The stored rules, for every page that uses them. */
function store(rules: Rule[]) {
  return {
    rules,
    requests: [] as string[],
    /** Gives a status for a request that is refused. */
    refuse: undefined as ((request: string) => number | undefined) | undefined,
  }
}
type Store = ReturnType<typeof store>

function answer(route: Route, state: Store) {
  const request = route.request()
  const id = new URL(request.url()).pathname.split('/rules/')[1]
  const name = `${request.method()}${id ? ` ${id}` : ''}`
  const status = state.refuse?.(name)
  if (status) return route.fulfill({ status, json: { detail: { code: 'rule_order_mismatch', message: 'Backend text' } } })
  if (request.method() === 'GET') return route.fulfill({ json: { rules: state.rules } })
  state.requests.push(name)
  const body = request.postDataJSON() as Partial<Rule> & { rule_ids?: string[] } | null
  if (request.method() === 'DELETE') {
    state.rules = state.rules.filter(item => item.rule_id !== id)
    return route.fulfill({ status: 204 })
  }
  if (id === 'order') {
    state.rules = body!.rule_ids!.map(ruleId => state.rules.find(item => item.rule_id === ruleId)!)
    return route.fulfill({ json: { rules: state.rules } })
  }
  const stored = request.method() === 'POST'
    ? { ...rule(`new${state.requests.length}`, null, 'ask'), ...body } as Rule
    : { ...state.rules.find(item => item.rule_id === id)!, ...body } as Rule
  state.rules = request.method() === 'POST' ? [...state.rules, stored] : state.rules.map(item => item.rule_id === id ? stored : item)
  return route.fulfill({ status: request.method() === 'POST' ? 201 : 200, json: stored })
}

async function open(page: Page, state: Store, path = '/permissions') {
  await mockApi(page, {
    'agent/getAllAgents': { success: true, agents: AGENTS },
    'agent/getAgent/me': { success: true, agents: [] },
    'agent/getAgent/docs': { success: true, agent: AGENTS[2] },
    agentGroups: { success: true, groups: [] },
    'sessions/usage': { days: [], agents: [], clients: [], sessions: 0, finished: 0, failed: 0, rules: [used('r1', 12, 2, 1, 0), used('r2', 0, 0, 0, 4)] },
    sessions: { sessions: [], has_more: false, total: 0, next_cursor: null },
    clients: { clients: [] },
  })
  await page.route(/\/api\/v1\/rules(\/[^/]+)?$/, route => answer(route, state))
  await page.goto(path)
}
const answerFor = (page: Page, who: string) => page.getByRole('combobox', { name: `Answer for ${who}`, exact: true })
const switchFor = (page: Page, who: string) => page.getByRole('switch', { name: `Permission for ${who}`, exact: true })
const names = (page: Page) => page.getByRole('table', { name: 'Permissions' }).locator('tbody tr td:first-child [title]').allTextContents()

test('an answer, a switch and a delete are stored, and the page says so', async ({ page }) => {
  const state = store(RULES)
  await open(page, state)
  await expect(answerFor(page, 'every other agent')).toBeVisible()
  expect(await names(page)).toEqual([LONG, 'Billing Agent', 'Deploy Agent', 'Every other agent'])

  await answerFor(page, 'Deploy Agent').selectOption('Deny')
  await expect(page.getByText('Hybro now denies every message to Deploy Agent.')).toBeVisible()
  await switchFor(page, 'Deploy Agent').click()
  await expect(page.getByText('Messages to Deploy Agent now go through without asking you.')).toBeVisible()
  await expect(switchFor(page, 'Deploy Agent')).toBeFocused()

  await page.getByRole('row').filter({ hasText: 'Billing Agent' }).hover()
  await page.getByRole('button', { name: 'Delete the permission for Billing Agent' }).click()
  await page.getByRole('alertdialog').getByRole('button', { name: 'Delete' }).click()
  await expect(page.getByText('Permission deleted.')).toBeVisible()
  await expect(page.getByRole('heading', { level: 1, name: 'Permissions' })).toBeFocused()
  expect(state.requests).toEqual(['PUT r1', 'PUT r1', 'DELETE r2'])
  expect(state.rules).toEqual([{ ...RULES[0], answer: 'deny', enabled: false }, RULES[2], RULES[3]])
})

test('a rule is added from the page of an agent, above the one for every other agent', async ({ page }) => {
  const state = store(RULES)
  await open(page, state, '/agents/docs')
  const section = page.getByRole('region', { name: 'Permission' })
  await expect(section).toContainText('It has no permission of its own. Hybro lets every message through, as for every other agent.')
  await section.getByRole('link', { name: 'Add a permission' }).click()
  const dialog = page.getByRole('dialog', { name: 'Add permission' })
  await expect(dialog.getByLabel('When a message goes to')).toHaveValue('docs')
  await dialog.getByLabel('Hybro should').selectOption('Deny')
  await dialog.getByRole('button', { name: 'Add permission' }).click()
  await expect(page.getByText('Hybro now denies every message to Docs Agent.')).toBeVisible()
  await expect(dialog).toHaveCount(0)
  await expect(page).toHaveURL(/\/permissions$/)
  expect(state.rules.map(item => [item.agent_id, item.answer, item.enabled])).toEqual([
    ['deploy', 'ask', true], ['billing', 'deny', true], ['long', 'ask', false], ['docs', 'deny', true], [null, 'allow', true],
  ])
  await page.goto('/agents/docs')
  await expect(section).toContainText('Hybro denies every message.')
})

test('an add that stops at the order leaves a rule that is off, and its switch does the rest', async ({ page }) => {
  const state = store(RULES)
  state.refuse = request => (request === 'PUT order' ? 409 : undefined)
  await open(page, state, '/permissions?add=docs')
  await page.getByRole('dialog').getByRole('button', { name: 'Add permission' }).click()
  await expect(page.getByRole('main').getByRole('alert')).toHaveText('Your permissions were changed somewhere else. Look at them again before you change one.')
  await expect(page.getByRole('dialog')).toHaveCount(0)
  await expect(switchFor(page, 'Docs Agent')).not.toBeChecked()
  state.refuse = undefined
  await switchFor(page, 'Docs Agent').click()
  await expect(page.getByText('Hybro now asks you before each message to Docs Agent.')).toBeVisible()
  expect(state.rules.map(item => item.agent_id)).toEqual(['deploy', 'billing', 'long', 'docs', null])
})

test('rules that never apply lock the page until they are deleted', async ({ page }) => {
  const state = store([rule('any', null, 'deny'), rule('late', 'docs', 'allow')])
  await open(page, state)
  await expect(page.getByText('1 permission never applies. Delete it to change your permissions. What Hybro answers stays the same.')).toBeVisible()
  await expect(answerFor(page, 'every other agent')).toBeDisabled()
  await expect(page.getByRole('button', { name: 'Add permission' })).toBeDisabled()
  await page.getByRole('button', { name: 'Delete 1 permission' }).click()
  await expect(page.getByRole('alertdialog')).toContainText('Docs Agent: Allow')
  await page.getByRole('button', { name: 'Delete', exact: true }).click()
  await expect(page.getByText('1 permission deleted.')).toBeVisible()
  await expect(answerFor(page, 'every other agent')).toBeEnabled()
  expect(state.rules.map(item => item.rule_id)).toEqual(['any'])
})

test('a change on a page that is behind another one is not sent', async ({ page, context }) => {
  const state = store(RULES)
  const other = await context.newPage()
  await open(other, state)
  await expect(answerFor(other, 'Billing Agent')).toBeVisible()
  await open(page, state)
  await answerFor(page, 'Billing Agent').selectOption('Allow')
  await expect(page.getByText('Messages to Billing Agent now go through without asking you.')).toBeVisible()

  // Set by script, so that the page is not brought to the front, which would read the rules again.
  await other.getByRole('switch', { name: 'Permission for Billing Agent' }).evaluate((element: HTMLElement) => element.click())
  await expect(other.getByRole('main').getByRole('alert')).toHaveText('Your permissions were changed somewhere else. Look at them again before you change one.')
  await expect(answerFor(other, 'Billing Agent')).toHaveValue('allow')
  expect(state.requests).toEqual(['PUT r2'])
})

test('the bin is faint until the pointer or the keyboard is on its row', async ({ page }) => {
  await open(page, store(RULES))
  const bin = page.getByRole('button', { name: 'Delete the permission for Billing Agent' })
  const light = () => bin.evaluate(element => getComputedStyle(element.parentElement!).opacity)
  await page.mouse.move(0, 0)
  await expect.poll(light).toBe('0.65')
  await bin.hover()
  await expect.poll(light).toBe('1')
  await page.mouse.move(0, 0)
  await expect.poll(light).toBe('0.65')
  await answerFor(page, 'Billing Agent').focus()
  await page.keyboard.press('Tab')
  await expect.poll(light).toBe('1')
})

test('the figures of a rule open its sessions', async ({ page }) => {
  await open(page, store(RULES))
  await page.getByRole('link', { name: 'Deploy Agent, 12 asked, 2 waiting, 1 rejected. Open the sessions' }).click()
  await expect(page).toHaveURL(/\/sessions\?(?=.*rule=r1)(?=.*updated=30d)/)
})

for (const theme of ['light', 'dark'] as const) {
  for (const width of [1440, 900, 768, 390]) {
    test(`fits ${width}px, ${theme}`, async ({ page }, testInfo) => {
      await page.addInitScript(value => localStorage.setItem('theme', value), theme)
      await page.setViewportSize({ width, height: 900 })
      await open(page, store([...RULES.slice(0, 3), rule('r5', 'gone-agent-with-a-long-id-of-its-own', 'ask', false), RULES[3]]))
      await expect(page.getByText('Deleted agent')).toBeVisible()
      await expect(page.getByRole('link', { name: /^Deploy Agent, 12 asked/ })).toBeVisible()
      await expect(page.locator('html')).toHaveClass(new RegExp(`(^| )${theme}( |$)`))
      await stopAnimations(page)
      const measured = await page.getByRole('table', { name: 'Permissions' }).evaluate(table => {
        const shown = (element: Element) => element.getClientRects().length > 0
        const rows = [...table.querySelectorAll('tbody tr')]
        return {
          page: document.documentElement.scrollWidth - window.innerWidth,
          table: table.parentElement!.scrollWidth - table.parentElement!.clientWidth,
          name: Math.min(...rows.map(row => row.querySelector('[title]')!.parentElement!.getBoundingClientRect().width)),
          // Every control lies inside the table, and none lies on another one.
          outside: [...table.querySelectorAll('select, [role=switch], tbody button')].filter(shown).filter(control => {
            const box = control.getBoundingClientRect(), all = table.getBoundingClientRect()
            return box.left < all.left - 1 || box.right > all.right + 1
          }).length,
          // The text of a line stays inside it.
          tight: rows.filter(row => [...row.querySelectorAll('[title], [title] ~ span')].filter(shown).some(text => {
            const box = text.getBoundingClientRect(), line = row.getBoundingClientRect()
            return box.top < line.top + 4 || box.bottom > line.bottom - 4
          })).length,
          // What a hidden column said stands below the name, once.
          state: rows.map(row => [...row.querySelectorAll('span')].filter(span => !span.children.length && shown(span) && span.textContent === 'Off, so Allow applies').length),
          figures: [...table.querySelectorAll('a')].filter(link => shown(link) && link.textContent!.startsWith('12 asked')).length,
        }
      })
      expect(measured.page).toBeLessThanOrEqual(0)
      expect(measured.table).toBeLessThanOrEqual(0)
      expect(measured.name).toBeGreaterThan(100)
      expect(measured.outside).toBe(0)
      expect(measured.tight).toBe(0)
      expect(measured.state).toEqual([1, 0, 1, 0, 0])
      expect(measured.figures).toBe(1)
      await testInfo.attach('page', { body: await page.screenshot(), contentType: 'image/png' })
    })
  }
}
