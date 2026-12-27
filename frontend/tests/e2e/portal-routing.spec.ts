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

  // One step to an address that redirects no more, so nothing can loop, and Back skips the old one.
  for (const [from, to] of [
    ['/manage', '/agents'],
    ['/manage/agents', '/agents'],
    ['/agents/new', '/agents?add=1'],
    ['/manage/agents/new', '/agents?add=1'],
    ['/network', '/groups?view=map'],
    ['/network?view=structure&scope=subnet%3Ag1&q=x', '/groups?view=map'],
    ['/network?select=subnet%3Ag%2F1&view=structure', '/groups/g%2F1'],
    ['/network?select=agent%3Aa%3Ab', '/agents/a%3Ab'],
    ['/network/agents/new', '/agents?add=1'],
    ['/network/agents/a%3Ab', '/agents/a%3Ab'],
    ['/manage/agents/a%3Ab', '/agents/a%3Ab'],
    ['/connect/clients', '/clients'],
    ['/rules', '/permissions'],
    ['/rules?add=a%26b', '/permissions?add=a%26b'],
    ['/connect/mcp', '/connect'],
    ['/connect/api', '/connect?with=http'],
  ]) {
    test(`redirects ${from}`, async ({ page }) => {
      const visited: string[] = []
      page.on('framenavigated', frame => {
        const at = frame.url().replace(/^https?:\/\/[^/]+/, '')
        if (at !== visited.at(-1)) visited.push(at)
      })
      await mockApi(page, {})
      await page.goto('/about')
      await page.goto(from)
      await expect(page).toHaveURL(to)
      // An open window hides the menu from the roles.
      await expect(page.getByRole('link', { name: 'Agents', includeHidden: true }).first()).toBeVisible()
      expect(visited).toEqual(['/about', from, to])
      await page.goBack()
      await expect(page).toHaveURL('/about')
    })
  }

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
      '/access/mcp',
      '/c',
      '/c/chat',
      '/core',
      '/d',
      '/d/agents',
      '/hub',
      '/manage/api-keys',
      '/manage/inspector',
      '/network/agents',
      '/networks',
    ]) {
      const response = await request.get(path)
      expect(response.status(), `${path} should be retired`).toBe(404)
    }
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

      await page.goto('/about')
      await expect(page.getByRole('main')).toHaveCount(1)
      await openMenu()
      await expect(menu).toHaveCount(1)
      await expect(menu.locator('[aria-current]')).toHaveCount(0)
      await expect(page.getByRole('button', { name: /sidebar/i })).toHaveCount(0)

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
})
