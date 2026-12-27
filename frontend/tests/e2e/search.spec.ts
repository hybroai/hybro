import { expect, test, type Page } from '@playwright/test'
import { settingsView } from '../fixtures/instance-settings'
import { mockApi, stopAnimations } from './fixtures/mock-api'

// Mocked API answers: it needs no backend, no account and no agent.
const AT = '2026-12-23T22:48:00Z'
const AGENT = {
  agent_id: 'deploy', name: 'Deploy Agent', description: 'It ships.', version: '1.0.0', provider_organization: null, icon_url: null, documentation_url: null,
  provider_id: 'owner', status: 'active', source: 'cloud', inactive_reason: null, is_public: false, call_count: 0,
  capabilities: { streaming: false, push_notifications: false, state_transition_history: false, extensions: false },
  default_input_modes: ['text'], default_output_modes: ['text'], skills: [],
}
const CLIENT = { client_id: 'ci', name: 'Nightly bot', has_token: true, token_last4: 'WxYz', created_at: AT, last_used_at: AT, last_used_via: 'api', revoked_at: null, managed: false }
const SESSION = {
  session_id: 'session-1', state: 'completed', reason: null, title: 'Release the checkout', status: 'open', conversation_id: null, agents: [{ agent_id: 'deploy', name: 'Deploy Agent' }],
  client_label: null, client: { client_id: 'ci', name: 'Nightly bot', has_token: true }, opened_at: AT, last_activity_at: AT, closed_at: null, paused_agent_id: null, waiting_question: null, total_steps: 0, steps: [],
}

async function open(page: Page, path: string, size = { width: 1440, height: 900 }) {
  await page.setViewportSize(size)
  await mockApi(page, {
    'agent/getAllAgents': { success: true, agents: [AGENT, { ...AGENT, agent_id: 'docs', name: 'Docs Agent' }] },
    'agent/getAgent/me': { success: true, agents: [] },
    'agent/getAgent/deploy': { success: true, agent: AGENT },
    agentGroups: { success: true, groups: [{ group_id: 'g1', name: 'Engineering', type: 'user', owner_id: 'owner', agents: ['deploy'] }] },
    clients: { clients: [CLIENT] },
    'clients/token-requirement': { required: true, started_off: false, updated_at: AT },
    rules: { rules: [{ rule_id: 'r1', kind: 'check', agent_id: 'deploy', answer: 'ask', enabled: true, created_at: AT, updated_at: AT }] },
    sessions: { sessions: [SESSION], has_more: false, total: 1, next_cursor: null },
    'sessions/session-1': SESSION,
    'sessions/usage': { since: AT, days: [], sessions: 0, finished: 0, failed: 0, sessions_by_day: [], failed_by_day: [], clients: [], agents: [], rules: [] },
    settings: settingsView(),
    'setup/status': { state: 'configured', provider: 'deepseek', auth: 'api_key', text_model: 'deepseek-flash', image_model: null, image_size: '1024x1024', last_error: null },
  })
  await page.goto(path)
}
const field = (page: Page) => page.getByRole('banner').getByRole('button', { name: 'Search Console...' })
const search = (page: Page) => page.getByRole('dialog', { name: 'Search Console' })
const input = (page: Page) => page.getByRole('combobox', { name: 'Search Console' })
/** Radix must not leave the page without mouse and touch. */
const expectUsable = (page: Page) => expect.poll(() => page.evaluate(() => document.body.style.pointerEvents)).toBe('')
/** The shortcut works once the page has its scripts. */
async function openByKey(page: Page) {
  await expect(async () => {
    if (!await search(page).isVisible()) await page.keyboard.press('ControlOrMeta+k')
    await expect(search(page)).toBeVisible({ timeout: 500 })
  }).toPass()
  await expect(input(page)).toBeFocused()
}

test('finds and opens one of each kind', async ({ page }) => {
  await open(page, '/permissions')
  await field(page).click()
  await expect(input(page)).toBeFocused()
  await page.keyboard.press('Escape')
  await expect(search(page)).toHaveCount(0)
  await expect(field(page)).toBeFocused()

  for (const [text, name, url] of [
    ['general', 'General Settings', '/settings/configuration'],
    ['failed', 'See failed sessions', '/sessions?updated=30d&failed=1'],
    ['deploy', 'Deploy Agent Remote', '/agents/deploy'],
    ['engin', 'Engineering 1 agent', '/groups/g1'],
    ['nightly', 'Nightly bot Active', '/clients/ci'],
    ['checkout', 'Release the checkout Completed', '/sessions/session-1'],
    ['every other', 'Every other agent: allow', '/permissions'],
  ]) {
    await openByKey(page)
    await input(page).fill(text)
    const option = search(page).getByRole('option', { name, exact: true })
    await expect(option).toBeVisible()
    if (text === 'deploy' || text === 'nightly') await page.keyboard.press('Enter')
    else await option.click()
    await expect(page).toHaveURL(url)
    await expect(search(page)).toHaveCount(0)
    await expectUsable(page)
  }
})

test('goes away from General only after its question', async ({ page }) => {
  await open(page, '/settings/configuration')
  const deadline = page.getByRole('textbox', { name: 'Approval deadline (hours)' })
  const question = page.getByRole('alertdialog', { name: 'Leave without saving?' })
  await deadline.fill('48')
  for (const answer of ['Stay', 'Leave']) {
    await openByKey(page)
    await input(page).fill('system')
    await page.keyboard.press('Enter')
    await expect(search(page)).toHaveCount(0)
    await question.getByRole('button', { name: answer }).click()
    await expect(question).toHaveCount(0)
    await expectUsable(page)
    if (answer === 'Leave') break
    await expect(page).toHaveURL('/settings/configuration')
    await expect(deadline).toHaveValue('48')
    await deadline.click()
    await expect(deadline).toBeFocused()
  }
  await expect(page).toHaveURL('/settings/system')
})

for (const [action, path, title] of [['Add agent', '/agents', 'Add agent'], ['Create client', '/clients', 'Create client'], ['Add permission', '/permissions', 'Add permission']]) {
  test(`"${action}" opens its window from its own page and from another`, async ({ page }) => {
    await open(page, path)
    const window = page.getByRole('dialog', { name: title })
    for (const from of [path, path, '/sessions']) {
      if (from === '/sessions') await page.getByRole('navigation', { name: 'Console' }).getByRole('link', { name: 'Sessions' }).click()
      await expect(page).toHaveURL(from)
      await openByKey(page)
      await input(page).fill(action)
      await page.keyboard.press('Enter')
      await expect(window).toBeVisible()
      await expect.poll(() => window.evaluate(element => element.contains(document.activeElement))).toBe(true)
      // Still there once the search has gone.
      await expect(search(page)).toHaveCount(0)
      await expect(window).toBeVisible()
      // The shortcut does nothing over it.
      await page.keyboard.press('ControlOrMeta+k')
      await expect(search(page)).toHaveCount(0)
      await page.keyboard.press('Escape')
      await expect(window).toHaveCount(0)
      await expect(page).toHaveURL(path)
      await expectUsable(page)
    }
  })
}

test('opens the notifications beside the page, and closes alone over them', async ({ page }) => {
  await open(page, '/permissions')
  await openByKey(page)
  await input(page).fill('inbox')
  await page.keyboard.press('Enter')
  const pane = page.getByRole('dialog', { name: 'Notifications' })
  await expect(pane).toBeFocused()
  await openByKey(page)
  await page.keyboard.press('Escape')
  await expect(search(page)).toHaveCount(0)
  await expect(pane).toBeVisible()
  await expect(pane).toBeFocused()
})

for (const theme of ['light', 'dark']) {
  for (const [width, height] of [[1440, 900], [900, 800], [375, 667]]) {
    test(`fits at ${width}px, ${theme}`, async ({ page }) => {
      await page.addInitScript(value => localStorage.setItem('theme', value), theme)
      await open(page, '/sessions', { width, height })
      await stopAnimations(page)
      await expect(page.locator('html')).toHaveClass(new RegExp(theme))
      const phone = width < 768
      expect((await field(page).boundingBox())?.height).toBe(phone ? 44 : 32)
      await field(page).click()
      await input(page).fill('a')
      await expect(search(page).getByRole('option', { name: 'Deploy Agent Remote' })).toBeVisible()
      const sizes = await page.evaluate(() => {
        const box = (selector: string) => document.querySelector(selector)!.getBoundingClientRect()
        const [bar, panel, option] = ['header', '[role=dialog]', '[role=option]'].map(box)
        const input = document.querySelector('[role=combobox]')!
        return {
          sideways: document.documentElement.scrollWidth - window.innerWidth, bar: bar.right, left: panel.left, right: window.innerWidth - panel.right, top: panel.top,
          width: panel.width, bottom: panel.bottom, option: option.height, font: parseFloat(getComputedStyle(input).fontSize), list: input.closest('[role=dialog]')!.scrollWidth - panel.width,
        }
      })
      expect(sizes.sideways).toBe(0)
      expect(sizes.list).toBeLessThanOrEqual(0)
      expect(sizes).toMatchObject({ bar: width, top: 11, width: Math.min(600, width - 24), option: phone ? 44 : 38, font: phone ? 16 : 15 })
      expect(sizes.left).toBeCloseTo(sizes.right, 0)
      // The keyboard of a phone covers the lower half.
      expect(sizes.bottom).toBeLessThanOrEqual(phone ? 11 + height / 2 : 571)
    })
  }
}
