import { test, expect } from '@playwright/test'

test.describe('Room for the signed-in owner', () => {
  test('keeps the room route and does not redirect to sign-in', async ({ page }) => {
    await page.goto('/room/test-room-id')

    await expect(page.getByText('Room not found', { exact: true })).toBeVisible({ timeout: 20000 })
    await expect(page).toHaveURL(/\/room\/test-room-id$/)
    await expect(page).not.toHaveURL(/sign-in/)
  })

  test('room page should not throw JS errors', async ({ page }) => {
    const errors: string[] = []
    page.on('pageerror', (err) => errors.push(err.message))

    await page.goto('/room/test-room-id')

    await expect(page.getByText('Room not found', { exact: true })).toBeVisible({ timeout: 20000 })

    expect(errors).toHaveLength(0)
  })
})

test.describe('Agent Selection', () => {
  test('should display the groups page with title', async ({ page }) => {
    await page.goto('/groups')
    await expect(page).toHaveTitle(/Hybro/i)
    await expect(page.getByRole('heading', { name: 'Groups' })).toBeVisible()
  })
})

test.describe('Unknown room subpath', () => {
  test('returns a 404 instead of treating the subpath as a settings route', async ({ request }) => {
    const response = await request.get('/room/test-room/settings')
    expect(response.status()).toBe(404)
  })
})
