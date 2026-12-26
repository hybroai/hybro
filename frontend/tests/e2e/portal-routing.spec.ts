import { expect, test } from '@playwright/test'
import { settingsView } from '../fixtures/instance-settings'
import { mockApi } from './fixtures/mock-api'

test.describe('Unified portal routing', () => {
  test('serves canonical routes and redirects legacy management paths', async ({ page, request }) => {
    for (const path of [
      '/',
      '/about',
      '/pricing',
      '/chat',
      '/network',
      '/network/agents/new',
      '/connect/clients',
      '/connect/mcp',
      '/connect/api',
      '/agents',
      '/agents/new',
    ]) {
      const response = await request.get(path)
      expect(response.status(), `${path} should resolve`).toBe(200)
    }

    await page.goto('/manage')
    await expect(page).toHaveURL(/\/network$/)
  })

  for (const [from, to] of [
    ['/agents', /\/network$/],
    ['/agents/new', /\/network\/agents\/new$/],
    ['/manage/agents/new', /\/network\/agents\/new$/],
  ] as const) {
    test(`redirects ${from}`, async ({ page }) => {
      await page.goto(from)
      await expect(page).toHaveURL(to)
    })
  }

  test('opens the Overview at the root', async ({ page }) => {
    await page.route('**/agent/getAllAgents**', route => route.fulfill({ json: { success: true, agents: [] } }))
    await page.route('**/agent/getAgent/me', route => route.fulfill({ json: { success: true, agents: [] } }))
    await page.route('**/agentGroups**', route => route.fulfill({ json: { success: true, groups: [] } }))
    await page.route('**/api/v1/rooms', route => route.request().method() === 'GET' ? route.fulfill({ json: { items: [] } }) : route.fallback())
    await page.goto('/')
    await expect(page).toHaveURL(/\/$/)
    await expect(page.getByRole('heading', { level: 1, name: 'Overview' })).toBeAttached()
    await expect(page.getByRole('heading', { name: 'Inbox' })).toBeVisible()
    await expect(page.getByRole('heading', { name: 'Recent chats' })).toBeVisible()
  })

  test('does not retain retired routes', async ({ request }) => {
    for (const path of [
      '/access/api',
      '/access/mcp',
      '/c',
      '/c/chat',
      '/core',
      '/d',
      '/d/agents',
      '/hub',
      '/manage/api-keys',
      '/manage/inspector',
      '/networks',
    ]) {
      const response = await request.get(path)
      expect(response.status(), `${path} should be retired`).toBe(404)
    }
  })

  const LONG_TITLE = 'Older chat with a title that is much longer than the menu is wide'
  const ROOMS = [1, 2].map(number => ({
    conversation_id: `room-${number}`,
    title: number === 2 ? LONG_TITLE : `Older chat ${number}`,
    last_activity_at: '2026-08-01T00:00:00Z',
    is_pinned: false,
    pin_order: null,
    status: 'idle',
  }))

  for (const width of [1440, 900, 390]) {
    test(`the frame has one bar and one menu at ${width}px`, async ({ page }) => {
      const phone = width < 768
      await page.setViewportSize({ width, height: 900 })
      await mockApi(page, {
        'agent/getAllAgents': { success: true, agents: [] },
        'agent/getAgent/me': { success: true, agents: [] },
        agentGroups: { success: true, groups: [] },
        rooms: { items: ROOMS },
        sessions: { sessions: [], has_more: false },
        clients: { clients: [] },
        'clients/token-requirement': { required: true, started_off: false, updated_at: '2026-12-23T22:48:00Z' },
        settings: settingsView(),
        'setup/status': { state: 'configured', provider: 'deepseek', auth: 'api_key', text_model: 'deepseek-flash', image_model: null, image_size: '1024x1024', last_error: null },
      })
      const menu = page.getByRole('navigation', { name: 'Console' })
      const entry = (name: string) => menu.getByRole('link', { name, exact: true })
      const back = menu.getByRole('button', { name: 'Back to the main menu' })
      const openMenu = async () => {
        if (phone && !await menu.isVisible()) await page.getByRole('button', { name: 'Menu', exact: true }).click()
      }
      const fitsWindow = () => page.evaluate(() => document.documentElement.scrollHeight <= innerHeight)
      const expectFrame = async () => {
        expect(await page.getByRole('banner').boundingBox()).toEqual({ x: 0, y: 0, width, height: 54 })
        if (!phone) expect(await menu.boundingBox()).toEqual({ x: 0, y: 54, width: width >= 1024 ? 248 : 212, height: 846 })
        expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
      }

      await page.goto('/about')
      await expect(page.getByRole('main')).toHaveCount(1)
      await openMenu()
      await expect(menu).toHaveCount(1)
      await expect(menu.locator('[aria-current]')).toHaveCount(0)
      await expect(page.getByRole('button', { name: /sidebar/i })).toHaveCount(0)

      for (const [name, url] of [
        ['Overview', '/'], ['Inbox', '/sessions'], ['Network', '/network'], ['Access', '/connect/clients'], ['Rules', '/rules'],
      ] as const) {
        await openMenu()
        await entry(name).click()
        await expect(page).toHaveURL(url)
        if (phone) await expect(page.getByRole('dialog')).toHaveCount(0)
        await expectFrame()
        if (name === 'Network') expect(await fitsWindow()).toBe(true)
      }

      // Settings opens its pages below it, and folds them without leaving.
      await openMenu()
      await entry('Settings').click()
      await expect(page).toHaveURL('/settings/model-provider')
      await expect(entry('Model provider')).toHaveAttribute('aria-current', 'page')
      await entry('Settings').click()
      await expect(entry('Model provider')).toHaveCount(0)
      await expect(entry('Settings')).toHaveAttribute('aria-current', 'page')
      await expect(page).toHaveURL('/settings/model-provider')
      await entry('Settings').click()
      await entry('Configuration').click()
      await expect(page).toHaveURL('/settings/configuration')

      // A new page starts at its top, and Back finds the old place.
      await expect(page.getByRole('textbox', { name: 'Health check interval (seconds)' })).toBeVisible()
      await page.setViewportSize({ width, height: 400 })
      await page.evaluate(() => window.scrollTo(0, document.documentElement.scrollHeight))
      const place = await page.evaluate(() => window.scrollY)
      expect(place).toBeGreaterThan(100)
      expect((await page.getByRole('banner').boundingBox())!.y).toBe(0)
      if (!phone) expect((await menu.boundingBox())!.y).toBeCloseTo(54, 0)
      await page.getByRole('link', { name: 'Hybro, go to Overview' }).focus()
      expect(await page.evaluate(() => window.scrollY)).toBe(place)
      await openMenu()
      await entry('System').click()
      await expect(page.getByRole('region', { name: 'System', exact: true })).toBeVisible()
      expect(await page.evaluate(() => window.scrollY)).toBe(0)
      await page.goBack()
      await expect(page).toHaveURL('/settings/configuration')
      await expect.poll(() => page.evaluate(() => window.scrollY)).toBe(place)
      await page.setViewportSize({ width, height: 900 })

      // Chat has its own menu; the arrow shows the main menu without leaving the chat.
      await openMenu()
      await entry('Chat').click()
      await expect(page).toHaveURL('/chat')
      await expect(entry('New chat')).toHaveAttribute('aria-current', 'page')
      await expect(entry('Rules')).toHaveCount(0)
      await entry('Older chat 1').click()
      await expect(page).toHaveURL('/room/room-1')
      expect(await fitsWindow()).toBe(true)
      if (phone) await expect(page.getByRole('dialog')).toHaveCount(0)
      await openMenu()
      await expect(entry('Older chat 1')).toHaveAttribute('aria-current', 'page')
      await back.click()
      await expect(entry('Chat')).toHaveAttribute('aria-current', 'page')
      await expect(page).toHaveURL('/room/room-1')
      await entry('Chat').click()
      const history = menu.getByRole('region', { name: 'History' })
      const historyButton = history.getByRole('button', { name: 'History', exact: true })
      await historyButton.click()
      await expect(entry('Older chat 1')).toHaveCount(0)
      await historyButton.click()
      await expect(entry(LONG_TITLE)).toBeVisible()
      expect((await menu.boundingBox())!.width).toBe(phone ? 268 : width >= 1024 ? 248 : 212)

      // The menu ends above the cookie banner.
      await page.evaluate(() => document.documentElement.style.setProperty('--cookie-banner-height', '90px'))
      const box = (await menu.boundingBox())!
      expect(box.y + box.height).toBe(900 - 90)
    })
  }
})
