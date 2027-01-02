import { expect, test } from '@playwright/test'
import { settingsView } from '../fixtures/instance-settings'
import { mockApi } from './fixtures/mock-api'

test.describe('Unified portal routing', () => {
  test('serves canonical routes', async ({ request }) => {
    for (const path of [
      '/',
      '/chat',
      '/groups',
      '/groups/group-1',
      '/clients',
      '/connect',
      '/agents',
      '/agents/agent-1',
    ]) {
      const response = await request.get(path)
      expect(response.status(), `${path} should resolve`).toBe(200)
    }
  })

  test('opens the Overview at the root', async ({ page }) => {
    await mockApi(page, {})
    await page.goto('/')
    await expect(page).toHaveURL(/\/$/)
    await expect(page.getByRole('heading', { level: 1, name: 'Overview' })).toBeVisible()
  })

  test('signing in comes back to the window "Add agent"', async ({ page }) => {
    await mockApi(page, { 'auth/status': { account_exists: true, owner: null } })
    await page.goto('/agents?add=1')
    await expect(page).toHaveURL('/sign-in?redirect_url=%2Fagents%3Fadd%3D1')
  })

  test('does not retain retired routes', async ({ request }) => {
    for (const path of [
      '/access/api',
      '/about',
      '/access/mcp',
      '/c',
      '/c/chat',
      '/connect/api',
      '/connect/clients',
      '/connect/mcp',
      '/core',
      '/d',
      '/d/agents',
      '/hub',
      '/manage',
      '/manage/agents',
      '/manage/agents/agent-1',
      '/manage/agents/new',
      '/manage/api-keys',
      '/manage/inspector',
      '/network',
      '/network/agents',
      '/network/agents/agent-1',
      '/network/agents/new',
      '/networks',
      '/pricing',
      '/robots.txt',
      '/rules',
      '/sitemap.xml',
    ]) {
      const response = await request.get(path)
      expect(response.status(), `${path} should be retired`).toBe(404)
    }
  })

  // No page of its own anymore, so it reads as the id of an agent that is not there.
  test('/agents/new is like any unknown agent', async ({ page }) => {
    await mockApi(page, {})
    await page.goto('/agents/new')
    await expect(page.getByRole('heading', { level: 1, name: "This agent isn't here anymore." })).toBeVisible()
    await expect(page.getByRole('main').getByRole('link', { name: 'All agents' })).toHaveAttribute('href', '/agents')
  })

  test("Chat's menu has the places of the drawing", async ({ page }) => {
    await mockApi(page, { rooms: { items: ['Pinned chat', 'Recent chat'].map((title, index) => ({
      conversation_id: `room-${index}`,
      title,
      last_activity_at: '2026-08-01T00:00:00Z',
      is_pinned: index === 0,
      pin_order: index === 0 ? 0 : null,
      status: 'idle',
    })) } })
    await page.setViewportSize({ width: 1440, height: 900 })
    await page.goto('/chat')
    const menu = page.getByRole('navigation', { name: 'Console' })
    // The middle of each text from the top, and its left edge.
    for (const [text, middle, left] of [
      ['Chat', 82, null], ['New chat', 128, 47], ['History', 174, 20], ['Pinned', 219, 20], ['Pinned chat', 252, 20],
      ['Recent', 297, 20], ['Recent chat', 330, 20], ['Documentation', 765, null],
    ] as const) {
      const box = await menu.getByText(text, { exact: true }).evaluate(element => {
        const range = document.createRange()
        range.selectNodeContents(element)
        const { x, y, height } = range.getBoundingClientRect()
        return { x, y, height }
      })
      expect(Math.abs(box.y + box.height / 2 - middle), `${text}: height`).toBeLessThanOrEqual(1)
      if (left) expect(Math.abs(box.x - left), `${text}: left edge`).toBeLessThanOrEqual(1)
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

      // The user menu opens this page; the menu has no entry for it.
      await page.goto('/account')
      await expect(page.getByRole('main')).toHaveCount(1)
      await openMenu()
      await expect(menu).toHaveCount(1)
      await expect(menu.locator('a[aria-current]')).toHaveCount(0)
      await expect(page.getByRole('button', { name: 'Collapse sidebar' })).toHaveCount(phone ? 0 : 1)

      for (const [name, url] of [
        ['Overview', '/'], ['Sessions', '/sessions'], ['Agents', '/agents'], ['Groups', '/groups'], ['Clients', '/clients'], ['Connect', '/connect'], ['Permissions', '/permissions'],
      ] as const) {
        await openMenu()
        // The page below an open entry can have its name.
        await entry(name).first().click()
        await expect(page).toHaveURL(url)
        // On a phone the menu stays open for the pages below Agents and Clients.
        if (phone && (name === 'Agents' || name === 'Clients')) continue
        if (phone) await expect(page.getByRole('dialog')).toHaveCount(0)
        await expectFrame()
        if (name !== 'Groups') continue
        await page.getByRole('radio', { name: 'Map' }).click()
        await expect(page).toHaveURL('/groups?view=map')
        await expectFrame()
        expect(await fitsWindow()).toBe(true)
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
      await entry('General').click()
      await expect(page).toHaveURL('/settings/configuration')

      // A new page starts at its top, and Back finds the old place.
      await expect(page.getByRole('textbox', { name: 'Time between checks (seconds)' })).toBeVisible()
      await page.setViewportSize({ width, height: 400 })
      await page.evaluate(() => window.scrollTo(0, document.documentElement.scrollHeight))
      const place = await page.evaluate(() => window.scrollY)
      expect(place).toBeGreaterThan(100)
      expect((await page.getByRole('banner').boundingBox())!.y).toBe(0)
      // A page whose height is not a whole number moves the menu by a part of a pixel.
      if (!phone) expect(Math.abs((await menu.boundingBox())!.y - 54)).toBeLessThan(1)
      await page.getByRole('link', { name: 'Hybro, go to Overview' }).focus()
      expect(await page.evaluate(() => window.scrollY)).toBe(place)
      await openMenu()
      await entry('System').click()
      await expect(page.getByRole('heading', { level: 1, name: 'System' })).toBeVisible()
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
      await expect(entry('Permissions')).toHaveCount(0)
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

  test('the desktop sidebar collapses to an icon rail and persists across reload', async ({ page }) => {
    await page.setViewportSize({ width: 1440, height: 900 })
    await mockApi(page, { rooms: { items: ROOMS }, settings: settingsView() })
    await page.goto('/settings/configuration')

    const menu = page.getByRole('navigation', { name: 'Console' })
    await expect.poll(async () => (await menu.boundingBox())?.width).toBe(248)

    await page.getByRole('button', { name: 'Collapse sidebar' }).click()
    await expect(menu).toHaveAttribute('data-collapsed', 'true')
    await expect.poll(async () => (await menu.boundingBox())?.width).toBe(56)
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)

    // Sub-pages are hidden and the parent icon stays highlighted.
    await expect(menu.getByRole('link', { name: 'General' })).toHaveCount(0)
    await expect(menu.getByRole('link', { name: 'Settings' })).toHaveAttribute('aria-current', 'page')
    // All 7 nav links + Documentation + 4 Community links are present as icon links, plus the account button.
    await expect(menu.getByRole('link')).toHaveCount(12)
    await expect(menu.getByRole('button', { name: /Account menu/ })).toBeVisible()

    // Every collapsed link fits inside the 56px rail without overflow.
    const maxLinkWidth = await menu.getByRole('link').evaluateAll(els =>
      Math.max(...els.map(el => el.getBoundingClientRect().width)),
    )
    expect(maxLinkWidth).toBeLessThanOrEqual(40)

    // Opening the account menu from the collapsed avatar works cleanly and keeps full menu width.
    // Activate by keyboard so Next.js's bottom-left dev overlay badge does not intercept the pointer in `next dev`.
    const accountTrigger = menu.getByRole('button', { name: /Account menu/ })
    await accountTrigger.focus()
    await page.keyboard.press('Enter')
    const accountItem = page.getByRole('menuitem', { name: 'Account' })
    await expect(accountItem).toBeVisible()
    expect((await page.getByRole('menu').boundingBox())!.width).toBeGreaterThanOrEqual(180)
    await page.keyboard.press('Escape')

    // Collapsed state persists across page reload.
    await page.reload()
    await expect(menu).toHaveAttribute('data-collapsed', 'true')
    await expect.poll(async () => (await menu.boundingBox())?.width).toBe(56)

    // Clicking the active section expands the sidebar back to full width.
    await menu.getByRole('link', { name: 'Settings' }).click()
    await expect(menu).not.toHaveAttribute('data-collapsed')
    await expect.poll(async () => (await menu.boundingBox())?.width).toBe(248)
    await expect(menu.getByRole('link', { name: 'General' })).toHaveAttribute('aria-current', 'page')

    // Collapsing on Chat shows the main icon rail; expanding restores Chat's menu.
    await menu.getByRole('link', { name: 'Chat' }).click()
    await expect(page).toHaveURL('/chat')
    await expect(menu.getByRole('region', { name: 'History' })).toBeVisible()
    await page.getByRole('button', { name: 'Collapse sidebar' }).click()
    await expect(menu.getByRole('region', { name: 'History' })).toHaveCount(0)
    await expect(menu.getByRole('link', { name: 'Chat' })).toHaveAttribute('aria-current', 'page')
    await page.getByRole('button', { name: 'Expand sidebar' }).click()
    await expect(menu.getByRole('region', { name: 'History' })).toBeVisible()
  })
})
