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

test('a mention typed in one go reaches the agent it names', async ({ page }) => {
  await openChat(page)
  await page.getByTestId('chat-input').pressSequentially('@Researcher One do this')
  const created = page.waitForRequest(request => request.method() === 'POST' && request.url().endsWith('/api/v1/rooms'))
  await page.keyboard.press('Enter')
  expect(JSON.stringify((await created).postDataJSON())).toContain('agent-1')
})
