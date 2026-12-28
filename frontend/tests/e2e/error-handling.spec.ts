import { test, expect } from '@playwright/test'
import { mockApi } from './fixtures/mock-api'

test.describe('Error Handling', () => {
  test('an unknown address answers 404 and says so', async ({ page }) => {
    const response = await page.goto('/non-existent-page-12345')

    expect(response?.status()).toBe(404)
    await expect(page.getByText('This page could not be found.')).toBeVisible()
  })

  test('says that Hybro is not reachable when no request gets through', async ({ page }) => {
    await page.route('**/api/**', route => route.abort())

    await page.goto('/')

    await expect(page.getByText('Hybro is not reachable.')).toBeVisible()
  })
})

test.describe('Loading States', () => {
  test('shows a loading sign until the sign-in is known', async ({ page }) => {
    await mockApi(page, {})
    let release!: () => void
    const released = new Promise<void>(resolve => { release = resolve })
    await page.route('**/api/v1/auth/status', async route => {
      await released
      await route.fallback()
    })

    await page.goto('/')

    const loading = page.getByLabel('Loading', { exact: true })
    const overview = page.getByRole('heading', { level: 1, name: 'Overview' })
    await expect(loading).toBeVisible()
    await expect(overview).toHaveCount(0)
    release()
    await expect(overview).toBeVisible()
    await expect(loading).toHaveCount(0)
  })
})

test.describe('Accessibility', () => {
  test('should have an h1 heading on about page', async ({ page }) => {
    await page.goto('/about')

    await expect(page.getByRole('heading', { level: 1 })).toBeVisible()
  })

  test('should have alt text on images', async ({ page }) => {
    await page.goto('/chat')

    // The avatars of the quick-start cards.
    await expect(page.locator('img').first()).toBeVisible({ timeout: 15000 })
    await expect(page.locator('img:not([alt]):not([aria-label]):not([role="presentation"])')).toHaveCount(0)
  })

  test('should be keyboard navigable', async ({ page }) => {
    await page.goto('/')
    await expect(page.getByRole('heading', { level: 1, name: 'Overview' })).toBeVisible()

    await page.keyboard.press('Tab')

    // Without a focused element the browser reports the body.
    const focusedElement = await page.evaluate(() => document.activeElement?.tagName)
    expect(['A', 'BUTTON', 'INPUT']).toContain(focusedElement)
  })
})

test.describe('Performance', () => {
  test('should load main page within acceptable time', async ({ page }) => {
    const startTime = Date.now()

    await page.goto('/')

    const loadTime = Date.now() - startTime

    expect(loadTime).toBeLessThan(10000)
  })

  test('should not have console errors on page load', async ({ page }) => {
    const errors: string[] = []

    page.on('console', msg => {
      if (msg.type() === 'error') {
        errors.push(msg.text())
      }
    })

    await page.goto('/')

    await page.waitForTimeout(2000)

    const criticalErrors = errors.filter(
      e => !e.includes('favicon') && !e.includes('404') && !e.includes('hydration')
    )

    expect(criticalErrors.length).toBe(0)
  })
})
