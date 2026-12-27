import { expect, test, type Page, type Route } from '@playwright/test'
import { FIELDS, settingsView } from '../fixtures/instance-settings'
import { mockApi, type Answers } from './fixtures/mock-api'
import type { SettingsView } from '../../src/lib/api/settings'

// The settings and setup routes are mocked in the browser; nothing reaches a backend.
async function mockSettings(page: Page, answers: Answers = {}) {
  let view: SettingsView = settingsView()
  let polls = 0
  const puts: unknown[] = []
  const json = (route: Route, body: unknown, code = 200) => route.fulfill({ status: code, contentType: 'application/json', body: JSON.stringify(body) })

  await mockApi(page, answers)
  await page.route(url => url.pathname.endsWith('/setup/status'), route => json(route, { state: 'configured', provider: 'deepseek', auth: 'api_key', text_model: 'deepseek-flash', image_model: null, image_size: '1024x1024', last_error: null }))
  await page.route(url => /\/api\/v1\/settings(\/restart)?$/.test(url.pathname), async route => {
    const request = route.request()
    if (request.method() === 'PUT') {
      const body = request.postDataJSON() as { values: Record<string, never> }
      puts.push(body)
      const waits = FIELDS.some(f => f.key in body.values && f.apply === 'restart')
      view = settingsView({ revision: 'rev-2', restart_pending: waits }, FIELDS.map(f => (
        f.key in body.values ? { ...f, value: body.values[f.key], source: 'config', restart_pending: f.apply === 'restart' } : f
      )))
      return json(route, { changed: Object.keys(body.values), restart_required: waits, settings: view })
    }
    if (request.method() === 'POST') {
      view = { ...view, restart: { available: true, state: 'requested', error: null, updated_at: 1 } }
      return json(route, { restart: view.restart }, 202)
    }
    // The backend is down for two polls, then reports the finished restart.
    if (view.restart.state === 'requested') {
      polls += 1
      if (polls <= 2) return route.abort('connectionrefused')
      view = settingsView({ revision: 'rev-3', restart: { available: true, state: 'completed', error: null, updated_at: 2 } }, view.fields.map(f => ({ ...f, restart_pending: false })))
    }
    return json(route, view)
  })
  return { puts }
}

/** Comes to General from Sessions, so there is a page before it. */
async function openGeneral(page: Page, viewport = { width: 1280, height: 800 }, answers: Answers = {}) {
  await page.setViewportSize(viewport)
  const { puts } = await mockSettings(page, { sessions: { sessions: [], has_more: false }, clients: { clients: [] }, 'agent/getAllAgents': { success: true, agents: [] }, ...answers })
  await page.goto('/sessions')
  await expect(page.getByRole('heading', { level: 1, name: 'Sessions' })).toBeVisible()
  await page.evaluate(() => { (window as { next?: { router: { push: (url: string) => void } } }).next!.router.push('/settings/configuration') })
  await expect(deadline(page)).toHaveValue('168')
  return { puts }
}
const deadline = (page: Page) => page.getByRole('textbox', { name: 'Approval deadline (hours)' })
const bar = (page: Page) => page.getByRole('region', { name: 'Unsaved changes' })
const question = (page: Page) => page.getByRole('alertdialog', { name: 'Leave without saving?' })
const answer = (page: Page, name: 'Stay' | 'Leave') => question(page).getByRole('button', { name }).click()
/** Radix must not leave the page without mouse and touch. */
const expectUsable = (page: Page) => expect.poll(() => page.evaluate(() => document.body.style.pointerEvents)).toBe('')

for (const viewport of [{ width: 1280, height: 800 }, { width: 390, height: 844 }]) {
  const phone = viewport.width < 768

  test(`General saves and restarts in place at ${viewport.width}px`, async ({ page }) => {
    await page.setViewportSize(viewport)
    const { puts } = await mockSettings(page)
    await page.goto('/settings/configuration')

    // On a phone the menu is closed.
    if (!phone) {
      await expect(page.getByRole('navigation', { name: 'Console' }).getByRole('link', { name: 'General' })).toHaveAttribute('aria-current', 'page')
    }
    const interval = page.getByRole('textbox', { name: 'Time between checks (seconds)' })
    await expect(interval).toHaveValue('1800')

    await interval.fill('600')
    await expect(bar(page)).toContainText('Time between checks (seconds): 1800 → 600')
    await expect(bar(page)).toBeInViewport({ ratio: 1 })
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)
    await bar(page).getByRole('button', { name: 'Save and restart' }).click()

    await expect(page.getByText('Restarting Hybro. This page connects again by itself.')).toBeVisible()
    await expect(interval).toBeDisabled()
    await expect(page.getByText('Hybro restarted.')).toBeVisible({ timeout: 15_000 })
    await expect(interval).toBeEnabled()
    await expect(interval).toHaveValue('600')
    expect(puts).toEqual([{ revision: 'rev-1', values: { 'backend.agent_health_check_interval': 600 } }])
  })

  test(`General asks before Back, a menu link and the user menu lose changes at ${viewport.width}px`, async ({ page }) => {
    await openGeneral(page, viewport)
    const menu = page.getByRole('navigation', { name: 'Console' })
    const openMenu = async () => { if (phone) await page.getByRole('button', { name: 'Menu', exact: true }).click() }
    await deadline(page).fill('48')

    await page.goBack()
    await expect(question(page)).toContainText('Your change on this page is not saved.')
    await expect(question(page).getByRole('button', { name: 'Stay' })).toBeFocused()
    await answer(page, 'Stay')
    await expect(page).toHaveURL('/settings/configuration')
    await expect(deadline(page)).toHaveValue('48')
    await expectUsable(page)

    // Settings only folds its pages here.
    await openMenu()
    await menu.getByRole('link', { name: 'Settings' }).click()
    await expect(menu.getByRole('link', { name: 'System' })).toHaveCount(0)
    await expect(question(page)).toHaveCount(0)

    await menu.getByRole('link', { name: 'Permissions' }).click()
    await expect(question(page)).toBeVisible()
    if (phone) await expect(menu).toHaveCount(0)
    await answer(page, 'Stay')
    await expectUsable(page)

    await openMenu()
    await menu.getByRole('button', { name: /Account menu/ }).click()
    await page.getByRole('menuitem', { name: 'Account' }).click()
    await expect(question(page)).toBeVisible()
    await expect(page.getByRole('menu')).toHaveCount(0)
    if (phone) await expect(menu).toHaveCount(0)
    await answer(page, 'Stay')
    await expectUsable(page)
    await expect(deadline(page)).toHaveValue('48')

    // The page works with the mouse again, and Leave goes where the link went.
    await openMenu()
    await menu.getByRole('button', { name: /Account menu/ }).click()
    await page.getByRole('menuitem', { name: 'Account' }).click()
    await answer(page, 'Leave')
    await expect(page.getByRole('heading', { level: 1, name: 'Account' })).toBeVisible()
    await expectUsable(page)
    await page.goBack()
    await expect(deadline(page)).toHaveValue('168')
    await page.goBack()
    await expect(page).toHaveURL('/sessions')
  })
}

test('Leave after Back goes to the page before', async ({ page }) => {
  await openGeneral(page)
  await deadline(page).fill('48')
  await page.goBack()
  await answer(page, 'Leave')
  await expect(page).toHaveURL('/sessions')
  await expect(page.getByRole('heading', { level: 1, name: 'Sessions' })).toBeVisible()
})

test('a reload with unsaved changes makes the browser ask', async ({ page }) => {
  await openGeneral(page)
  await deadline(page).fill('48')
  // Stay: the page and its changes are still there.
  const dismissed = page.waitForEvent('dialog').then(async dialog => { await dialog.dismiss(); return dialog.type() })
  await page.evaluate(() => { setTimeout(() => window.location.reload()) })
  expect(await dismissed).toBe('beforeunload')
  await expect(deadline(page)).toHaveValue('48')
  // Leave: the page loads again, without the extra history entry.
  page.once('dialog', dialog => dialog.accept())
  await page.reload()
  await expect(deadline(page)).toHaveValue('168')
  await expect.poll(() => page.evaluate(() => (window.history.state as { held?: boolean } | null)?.held ?? false)).toBe(false)
  await page.goBack()
  await expect(page).toHaveURL('/sessions')
})

test('after a save the page has not moved, and one Back is enough', async ({ page }) => {
  await openGeneral(page, { width: 1280, height: 420 })
  await page.getByRole('combobox', { name: 'Log level' }).selectOption('DEBUG')
  await page.evaluate(() => window.scrollTo(0, 120))
  await bar(page).getByRole('button', { name: 'Save', exact: true }).click()
  await expect(bar(page)).toHaveCount(0)
  await expect(page.getByRole('heading', { level: 1, name: 'General' })).toBeFocused()
  await page.waitForTimeout(300)
  expect(await page.evaluate(() => window.scrollY)).toBe(120)
  await page.goBack()
  await expect(page).toHaveURL('/sessions')
})

test('a sign-in that ends goes to the sign-in page, also with unsaved changes', async ({ page }) => {
  await openGeneral(page)
  await deadline(page).fill('48')
  await page.route('**/api/v1/**', route => (new URL(route.request().url()).pathname.endsWith('/auth/status')
    ? route.fulfill({ json: { account_exists: true, owner: null } })
    : route.fulfill({ status: 401, json: { detail: { code: 'not_signed_in', message: 'Sign in first.' } } })))
  await bar(page).getByRole('button', { name: 'Save', exact: true }).click()
  await expect(page).toHaveURL(/\/sign-in/)
  await expect(question(page)).toHaveCount(0)
})

const ENTRIES = Array.from({ length: 60 }, (_, index) => ({
  id: String(900 - index),
  timestamp: '2026-08-01T10:00:00Z',
  level: index === 0 ? 'warning' : 'info',
  event: index === 0 ? 'agent_deactivated' : 'job_run_completed',
  trace_id: null,
  fields: index === 0 ? { agent_id: 'agent-1', trigger: 'health_check' } : { job: 'agent_health_check', duration_ms: 1904 },
}))

/** Both stores, as the backend answers them. Every warning is in both. */
async function mockLog(page: Page) {
  await page.route(url => /\/diagnostics\/(events|logs)$/.test(url.pathname), route => {
    const { pathname, searchParams } = new URL(route.request().url())
    const [limit, before, level] = [Number(searchParams.get('limit')), searchParams.get('before'), searchParams.get('level')]
    const items = ENTRIES
      .filter(entry => (!before || entry.id < before) && (entry.level === 'warning' || (!level && pathname.endsWith('events'))))
      .slice(0, limit)
    return route.fulfill({ json: { items, next_before: items.length === limit ? items.at(-1)!.id : null } })
  })
}

for (const viewport of [{ width: 1280, height: 800 }, { width: 390, height: 844 }]) {
  test(`System shows what works, how it runs and the log at ${viewport.width}px`, async ({ page }) => {
    await page.setViewportSize(viewport)
    await mockSettings(page, {
      'agent/getAllAgents': { success: true, agents: [] }, 'agent/getAgent/me': { success: true, agents: [] },
      agentGroups: { success: true, groups: [] }, sessions: { sessions: [], has_more: false },
    })
    await mockLog(page)
    let database = true
    await page.route('**/api/v1/auth/status', route => (database
      ? route.fulfill({ json: { account_exists: true, owner: { user_id: 'owner', name: 'Owner', email: 'owner@example.com' } } })
      : route.fulfill({ status: 503, json: { detail: 'Down' } })))
    await page.route(url => url.pathname === '/health', route => route.fulfill({ json: { status: 'healthy' } }))
    await page.route('**/hybro-mcp', route => route.fulfill({ json: { service: 'hybro-mcp', status: 'ready' } }))

    await page.goto('/settings/system')
    await expect(page.getByText('Everything is working')).toBeVisible()
    await expect(page.getByText('Hybro 0.4.7')).toBeVisible()
    database = false
    await page.evaluate(() => { window.dispatchEvent(new Event('visibilitychange')) })
    await expect(page.getByText('Something is not working')).toBeVisible()
    await expect(page.getByText('Not ready')).toHaveCount(1)
    await expect(page.getByRole('button', { name: 'Restart', exact: true })).toBeVisible()

    // The tab has an address of its own, so Back goes to the one before. The arrow keys work too.
    await page.getByRole('tab', { name: 'Status' }).focus()
    await page.keyboard.press('ArrowRight')
    await expect(page).toHaveURL('/settings/system?tab=logs')
    const rows = page.getByRole('table', { name: 'Log' }).getByRole('row')
    await expect(rows).toHaveCount(51)
    await expect(rows.nth(1)).toContainText('Agent went offline')
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)

    const older = page.getByRole('button', { name: 'Load older entries' })
    await older.click()
    await expect(rows).toHaveCount(61)
    await expect(page.getByText('10 older entries loaded')).toBeAttached()

    await page.getByLabel('Level').selectOption('warning')
    await expect(page).toHaveURL('/settings/system?tab=logs&level=warning')
    await expect(rows).toHaveCount(2)
    const entry = rows.nth(1).getByRole('button')
    await rows.nth(1).click()
    const shown = page.getByRole('dialog', { name: 'Agent went offline' })
    await expect(shown.getByText('health_check')).toBeVisible()
    await page.keyboard.press('Escape')
    await expect(shown).toHaveCount(0)
    await expect(entry).toBeFocused()
    await expectUsable(page)

    await page.goBack()
    await expect(page.getByText('Hybro 0.4.7')).toBeVisible()
  })
}

test('settings opens on the model provider', async ({ page }) => {
  await mockSettings(page)
  await page.goto('/settings')
  await expect(page).toHaveURL(/\/settings\/model-provider$/)
  await expect(page.getByRole('heading', { level: 1, name: 'Model provider' })).toBeVisible()
})
