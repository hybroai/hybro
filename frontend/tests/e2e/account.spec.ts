import { expect, test } from '@playwright/test'
import { mockApi } from './fixtures/mock-api'

// Every account route is mocked in the browser, so no real browser is signed out.
const MAC = 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) Chrome/140.0 Safari/537.36'
const IPHONE = 'Mozilla/5.0 (iPhone; CPU iPhone OS 26_0 like Mac OS X) Version/26.0 Safari/604.1'
const WINDOWS = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) Firefox/140.0'

for (const viewport of [{ width: 1280, height: 800 }, { width: 375, height: 812 }]) {
  test(`the owner changes the name and signs out all others at ${viewport.width}px`, async ({ page }) => {
    await page.setViewportSize(viewport)
    let owner = { user_id: 'owner', name: 'Owner', email: 'owner@example.com' }
    let browsers = [MAC, IPHONE, WINDOWS].map((user_agent, at) => ({
      id: `b-${at}`, user_agent, current: at === 0, created_at: '2026-12-02T10:00:00Z', last_used_at: '2026-12-14T10:00:00Z',
    }))
    const asked: string[] = []
    await mockApi(page, {
      'auth/status': () => ({ account_exists: true, owner }),
      'auth/browsers': () => ({ items: browsers }),
    })
    await page.route('**/api/v1/auth/profile', route => {
      owner = { ...owner, ...route.request().postDataJSON() }
      return route.fulfill({ json: owner })
    })
    await page.route('**/api/v1/auth/browsers/*', route => {
      const id = new URL(route.request().url()).pathname.split('/').at(-1)!
      asked.push(`${route.request().method()} ${id}`)
      browsers = browsers.filter(browser => browser.id !== id)
      return route.fulfill({ status: 204 })
    })

    await page.goto('/permissions')
    if (viewport.width < 768) await page.getByRole('button', { name: 'Menu' }).click()
    const user = page.getByRole('button', { name: /Account menu$/ })
    await user.click()
    await page.getByRole('menuitem', { name: 'Account' }).click()
    await expect(page).toHaveURL(/\/account$/)
    await expect(page.getByRole('menu')).toHaveCount(0)
    const main = page.getByRole('main')
    await expect(main.getByRole('heading', { name: 'Account' })).toBeVisible()
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)

    await main.getByLabel('Name').fill('Alex Morgan')
    await page.keyboard.press('Enter')
    await expect(page.getByText('Saved.')).toBeVisible()
    if (viewport.width >= 768) await expect(page.getByRole('button', { name: 'Alex Morgan Owner Account menu' })).toBeVisible()

    const list = main.getByRole('list', { name: 'Signed-in browsers' })
    await expect(list.getByRole('listitem').first()).toContainText('Chrome on Mac')
    await expect(list.getByRole('listitem').first().getByRole('button')).toHaveCount(0)
    await main.getByRole('button', { name: 'Sign out all others' }).click()
    await page.getByRole('alertdialog').getByRole('button', { name: 'Sign out' }).click()
    await expect(page.getByText('Every other browser is signed out.')).toBeVisible()
    await expect(list.getByRole('listitem')).toHaveCount(1)
    expect(asked).toEqual(['DELETE b-1', 'DELETE b-2'])
  })
}
