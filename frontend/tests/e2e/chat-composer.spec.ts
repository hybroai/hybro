import { expect, test, type Page } from '@playwright/test'
import { mockApi } from './fixtures/mock-api'

// The composer of the new chat page with mocked API answers: it needs no backend and no account.
const AGENTS = ['Researcher', 'Researcher One'].map((name, index) => ({
  agent_id: `agent-${index}`, name, status: 'active', inactive_reason: null, source: 'bundled', skills: [],
}))

async function openChat(page: Page) {
  await mockApi(page, { 'agent/getAllAgents': { success: true, agents: AGENTS }, agentGroups: { success: true, groups: [] } })
  await page.goto('/chat')
  // The agents are loaded once the mention list shows them.
  await page.getByTestId('chat-input').pressSequentially('@')
  await expect(page.getByRole('button', { name: 'Researcher One' })).toBeVisible()
  await page.keyboard.press('Backspace')
}

const attach = (page: Page, ...names: string[]) => page.locator('input[type="file"]').first()
  .setInputFiles(names.map(name => ({ name, mimeType: 'text/plain', buffer: Buffer.from('text') })))

test('a mention typed in one go reaches the agent it names', async ({ page }) => {
  await openChat(page)
  await page.getByTestId('chat-input').pressSequentially('@Researcher One do this')
  const created = page.waitForRequest(request => request.method() === 'POST' && request.url().endsWith('/api/v1/rooms'))
  await page.keyboard.press('Enter')
  expect(JSON.stringify((await created).postDataJSON())).toContain('agent-1')
})

test('the keyboard reaches, shows and uses the button that removes an attachment', async ({ page }) => {
  await openChat(page)
  await attach(page, 'notes.txt', 'plan.txt')
  const remove = page.getByRole('button', { name: 'Remove notes.txt' })
  await expect(remove).toHaveCSS('opacity', '0')
  await page.getByText('notes.txt').hover()
  await expect(remove).toHaveCSS('opacity', '1')
  await page.mouse.move(0, 0)
  await expect(remove).toHaveCSS('opacity', '0')
  await page.getByTestId('chat-input').focus()
  await page.keyboard.press('Shift+Tab')
  await expect(page.getByRole('button', { name: 'Remove plan.txt' })).toBeFocused()
  await page.keyboard.press('Shift+Tab')
  await expect(remove).toBeFocused()
  await expect(remove).toHaveCSS('opacity', '1')
  await page.keyboard.press('Enter')
  await expect(remove).toHaveCount(0)
  await expect(page.getByText('plan.txt')).toBeVisible()
  await expect(page.getByTestId('chat-input')).toBeFocused()
})

test.describe('on a touch screen', () => {
  test.use({ hasTouch: true, isMobile: true, viewport: { width: 375, height: 800 } })

  test('the button that removes an attachment is visible and works', async ({ page }) => {
    await openChat(page)
    await attach(page, 'notes.txt')
    const remove = page.getByRole('button', { name: 'Remove notes.txt' })
    await expect(remove).toHaveCSS('opacity', '1')
    await remove.tap()
    await expect(page.getByText('notes.txt')).toHaveCount(0)
  })
})
