import { test, expect } from '@playwright/test'

test.describe('Chat Flow', () => {
  test('should display the main page', async ({ page }) => {
    await page.goto('/')
    await expect(page).toHaveTitle(/Hybro/i)
  })

  test('should have responsive layout on mobile', async ({ page }) => {
    await page.setViewportSize({ width: 375, height: 667 })
    await page.goto('/')
    await expect(page.getByRole('table', { name: 'Agents' }).getByRole('link').first()).toBeVisible({ timeout: 15000 })
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
  })

  test('should have responsive layout on desktop', async ({ page }) => {
    await page.setViewportSize({ width: 1920, height: 1080 })
    await page.goto('/')
    await expect(page.getByRole('table', { name: 'Agents' }).getByRole('link').first()).toBeVisible({ timeout: 15000 })
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
  })
})

test.describe('Chat Page for the signed-in owner', () => {
  test('should render chat page with quick-start templates', async ({ page }) => {
    await page.goto('/chat')

    // Wait for the local auth adapter to load (the spinner disappears).
    await page.waitForFunction(
      () => !document.querySelector('.animate-spin'),
      { timeout: 15000 },
    )

    // Quick-start templates should be visible
    const templates = page.locator('text=Travel Plan')
    await expect(templates.first()).toBeVisible({ timeout: 5000 })
  })

  test('submitting creates a room and navigates without a sign-in redirect', async ({ page }) => {
    await page.route('**/api/v1/rooms', async (route) => {
      if (route.request().method() !== 'POST') return route.fallback()
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          success: true,
          room: { conversation_id: 'e2e-created-room' },
        }),
      })
    })
    await page.goto('/chat')

    await page.waitForFunction(
      () => !document.querySelector('.animate-spin'),
      { timeout: 15000 },
    )

    // The chat page uses a contenteditable div, not a textarea.
    const chatInput = page.locator('[contenteditable="true"]')
    await expect(chatInput).toBeVisible({ timeout: 5000 })

    // Type a message and submit
    await chatInput.click()
    await page.keyboard.type('Test message from local user')
    await page.keyboard.press('Enter')

    await expect(page).toHaveURL(/\/room\/e2e-created-room$/, { timeout: 10000 })
    await expect(page).not.toHaveURL(/sign-in/)
  })
})

test.describe('Page Content', () => {
  test('should render about page with main content area', async ({ page }) => {
    await page.goto('/about')

    await expect(page.getByRole('main')).toBeVisible()
  })
})

test.describe('Theme Toggle', () => {
  test('should toggle between light and dark themes', async ({ page }) => {
    await page.goto('/chat')
    const accountMenu = page.getByRole('button', { name: /Account menu/ })
    await expect(accountMenu).toBeVisible({ timeout: 15000 })

    // Dismiss the cookie consent banner if present.
    const declineBtn = page.getByRole('button', { name: 'Decline' })
    if (await declineBtn.isVisible({ timeout: 2000 }).catch(() => false)) {
      await declineBtn.click()
    }

    const htmlElement = page.locator('html')
    const initialClass = await htmlElement.getAttribute('class')

    await accountMenu.click()
    await page.getByRole('menuitem', { name: 'Theme' }).click()
    await page.getByRole('menuitemradio', { name: initialClass?.includes('dark') ? 'Light' : 'Dark' }).click()

    await page.waitForTimeout(500)

    const newClass = await htmlElement.getAttribute('class')
    expect(newClass).not.toBe(initialClass)
  })
})
