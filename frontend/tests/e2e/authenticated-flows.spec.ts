// The owner chats in a room of the live stack, whose model is the mock LLM
// (scripts/mock_llm_server.py). Each test makes its own room and deletes it.
import type { APIRequestContext, Page } from '@playwright/test'
import { test, expect } from './fixtures/auth'
import { API_BASE_URL } from './owner-sign-in'

/** Makes a room with one agent and opens it. */
async function openRoom(page: Page, request: APIRequestContext, agentName: string): Promise<void> {
  const list = await request.get(`${API_BASE_URL}/agent/getAllAgents?active_only=true`)
  expect(list.ok()).toBeTruthy()
  const agents = (await list.json()).agents as { agent_id: string; name: string }[]
  const agent = agents.find(({ name }) => name === agentName)
  if (!agent) throw new Error(`${agentName} is not registered`)
  const created = await request.post(`${API_BASE_URL}/rooms`, {
    data: {
      room_name: 'E2E chat',
      room_owner_name: 'Owner',
      membership_seed_input: 'manual',
      room_agent_ids: [agent.agent_id],
      extend_info: { use_supervisor: true },
    },
  })
  expect(created.ok()).toBeTruthy()
  rooms.push((await created.json()).conversation_id)
  await page.goto(`/room/${rooms.at(-1)}`)
  await expect(page.getByTestId('chat-input')).toBeVisible({ timeout: 15_000 })
}

const rooms: string[] = []

async function send(page: Page, text: string) {
  await page.getByTestId('chat-input').fill(text)
  await page.keyboard.press('Enter')
  await expect(page.locator('.conversation-turn')).toHaveCount(1, { timeout: 30_000 })
}

async function expectAnswer(page: Page) {
  const turn = page.locator('.conversation-turn')
  await expect(turn.getByText('Finished')).toBeVisible({ timeout: 60_000 })
  // "Finished" also labels failed turns, so require the answer of the mock LLM.
  await expect(turn.locator('[data-turn-slot="final"]')).toContainText('Final Synthesized Trip Plan')
}

test.describe('Authenticated flows', () => {
  test.setTimeout(120_000)

  test.afterEach(async ({ request }) => {
    for (const room of rooms.splice(0)) {
      expect((await request.delete(`${API_BASE_URL}/rooms/${room}`)).ok()).toBeTruthy()
    }
  })

  test('send message and see agent response', async ({ page, request }) => {
    await openRoom(page, request, 'Echo Agent')
    await send(page, 'Hello, test message')
    await expectAnswer(page)
  })

  test('cancel in-flight message', async ({ page, request }) => {
    await openRoom(page, request, 'Echo Agent')
    await send(page, 'Write a long essay [mock: answer slowly]')
    // Only a run that started ends as "Stopped"; the page shows Stop before that.
    await expect(page.locator('[data-turn-kind="canonical"]')).toBeVisible({ timeout: 15_000 })

    const stop = page.getByTestId('stop-processing')
    await stop.click({ timeout: 10_000 })

    await expect(stop).toBeHidden({ timeout: 10_000 })
    await expect(page.getByText('Stopped', { exact: true })).toHaveCount(1, { timeout: 10_000 })
  })

  test("answer an agent's question in the room", async ({ page, request }) => {
    await openRoom(page, request, 'Travel Planner Agent')
    await send(page, 'Generate a travel plan')

    const question = page.getByTestId('hitl-response-bar')
    await question.getByRole('textbox').fill('Kyoto, 3 days, $1500 budget', { timeout: 30_000 })
    await page.keyboard.press('Enter')

    await expect(question).toHaveCount(0, { timeout: 30_000 })
    await expectAnswer(page)
  })

  test('file attachment upload and send', async ({ page, request }) => {
    await openRoom(page, request, 'Echo Agent')

    // The attach button opens a hidden file input directly.
    await page.locator('input[type="file"]').first().setInputFiles({
      name: 'test-upload.txt',
      mimeType: 'text/plain',
      buffer: Buffer.from('Test file content for upload'),
    })
    const preview = page.getByTestId('attachment-preview')
    await expect(preview.getByText('test-upload.txt')).toBeVisible({ timeout: 10_000 })

    await send(page, 'See attached file')
    await expect(preview).toBeHidden({ timeout: 10_000 })

    // Sent attachments render as a download button on the user message.
    const sent = page.locator('.conversation-turn').getByRole('button', { name: /test-upload\.txt/ })
    await expect(sent).toBeVisible({ timeout: 15_000 })
    await expectAnswer(page)

    // After a reload the attachment comes from the persisted message, not the
    // optimistic local copy.
    await page.reload()
    await expect(sent).toBeVisible({ timeout: 15_000 })
  })
})
