// tests/e2e/sessions.spec.ts
// A client opens a session through the API. The owner approves a check rule's
// question on the session page or in Notifications. An agent's question is
// answered by the client over the API, and the page shows it with the answer.
// Requires the live stack (./scripts/hybro start).
import { type APIRequestContext, type Page } from '@playwright/test'
import { expect, test } from './fixtures/auth'

const BACKEND_URL = process.env.NEXT_PUBLIC_API_BASE_URL || 'http://localhost:8000/api/v1'
const ANSWER = 'Kyoto, Japan, 3 days starting next Monday, budget $1500, mid-range hotels, temples and food'

async function travelPlannerId(request: APIRequestContext): Promise<string> {
  const resp = await request.get(`${BACKEND_URL}/agent/getAllAgents?active_only=true`)
  expect(resp.ok()).toBeTruthy()
  const agents = ((await resp.json()).agents || []) as { agent_id: string; name?: string }[]
  const agent = agents.find(a => /travel|planner/i.test(a.name || ''))
  if (!agent) throw new Error('Travel Planner Agent is not registered')
  return agent.agent_id
}

interface ClientItem {
  item_id: string
  answer_kind: string
  choices: { value: string }[]
  allow_other: boolean
}

interface ClientSession {
  state: string
  history: { reply: string | null; question: { question_id: string; items: ClientItem[] } | null }[]
}

async function sendRequest(request: APIRequestContext, agentId: string, label: string): Promise<string> {
  const send = await request.post(`${BACKEND_URL}/sessions/messages`, {
    data: {
      agent_id: agentId,
      text: 'Generate a travel plan',
      client_request_id: crypto.randomUUID(),
      client_label: label,
    },
    timeout: 60_000,
  })
  expect(send.ok()).toBeTruthy()
  return (await send.json()).session_id
}

// The prepared text where the item takes it, else its first choice.
function answerTo(item: ClientItem): { item_id: string; value: unknown } {
  const [choice] = item.choices
  const value = (() => {
    if (item.answer_kind === 'confirmation') return true
    if (item.answer_kind === 'single_choice') return item.allow_other ? { other: ANSWER } : { choice: choice.value }
    if (item.answer_kind === 'multi_choice') return item.allow_other ? { choices: [], other: ANSWER } : { choices: [choice.value] }
    return ANSWER
  })()
  return { item_id: item.item_id, value }
}

// The first rule that matches decides: one of the owner's own that already
// matches the agent would decide in place of the test's.
async function expectNoRuleFor(request: APIRequestContext, agentId: string): Promise<void> {
  const resp = await request.get(`${BACKEND_URL}/rules`)
  expect(resp.ok()).toBeTruthy()
  const rules = ((await resp.json()).rules || []) as { agent_id: string | null; enabled: boolean }[]
  const matching = rules.filter(rule => rule.enabled && (rule.agent_id === agentId || rule.agent_id === null))
  if (matching.length) throw new Error('An enabled check rule already matches the Travel Planner Agent; disable it to run this test')
}

async function sessionState(request: APIRequestContext, sessionId: string): Promise<ClientSession> {
  const resp = await request.get(`${BACKEND_URL}/sessions/${sessionId}`)
  expect(resp.ok()).toBeTruthy()
  return resp.json()
}

async function approveOnTheSessionPage(page: Page, request: APIRequestContext, sessionId: string, label: string) {
  await page.goto('/sessions')
  await expect(page.getByRole('button', { name: /^Notifications, \d+ waiting/ })).toBeVisible({ timeout: 30_000 })
  // The list: filter by status, search, and open the session.
  await page.getByRole('combobox', { name: 'Status' }).selectOption('Needs approval')
  await page.getByRole('searchbox', { name: 'Search sessions' }).fill(label)
  const table = page.getByRole('table', { name: 'Sessions' })
  await expect(table.getByRole('row')).toHaveCount(2)
  // The client CI created. The name the program gave itself shows only without a token.
  await expect(table.getByRole('cell', { name: 'CI', exact: true })).toBeVisible()
  await table.getByRole('link', { name: 'Generate a travel plan' }).click()
  await expect(page.getByRole('heading', { level: 1, name: 'Generate a travel plan' })).toBeVisible()
  await expect(page.getByRole('complementary', { name: 'Details' }).getByText('CI', { exact: true })).toBeVisible()
  // The session record is not a chat: no message composer.
  await expect(page.getByPlaceholder(/message/i)).toHaveCount(0)

  const thread = page.getByRole('list', { name: 'Session record' })
  await expect(thread.getByText('This message needs your approval.')).toBeVisible({ timeout: 30_000 })
  await expect(thread.getByText(/^Allow this call to Travel Planner Agent/)).toBeVisible()
  await thread.getByRole('button', { name: 'Approve' }).click()
  await expect(thread.getByText('You approved this message')).toBeVisible({ timeout: 30_000 })
  await expect(thread.getByRole('button', { name: 'Approve' })).toHaveCount(0)
  // The call went to the agent, which now asks the client and not the owner.
  await expect.poll(async () => (await sessionState(request, sessionId)).state, { timeout: 60_000 })
    .toBe('waiting_on_client')

  // The breadcrumb returns to the same filtered list.
  await page.getByRole('main').getByRole('link', { name: 'Sessions', exact: true }).click()
  await expect(page.getByRole('searchbox', { name: 'Search sessions' })).toHaveValue(label)
  await expect(page).toHaveURL(/status=waiting_on_owner/)

  // The session is not a chat: it has no room.
  const record = await request.get(`${BACKEND_URL}/sessions/${sessionId}/record`)
  expect(record.ok()).toBeTruthy()
  expect((await record.json()).conversation_id).toBeNull()
}

async function approveInNotifications(page: Page, request: APIRequestContext, sessionId: string) {
  await page.goto('/')
  const bell = page.getByRole('button', { name: /^Notifications, \d+ waiting/ })
  await expect(bell).toBeVisible({ timeout: 30_000 })
  await bell.click()
  const card = page.getByRole('dialog', { name: 'Notifications' }).getByRole('listitem')
    .filter({ has: page.locator(`a[href^="/sessions/${sessionId}?message="]`) })
  await expect(card.getByText(/^Allow this call to Travel Planner Agent/)).toBeVisible()
  await expect(card.getByText('Generate a travel plan', { exact: true })).toHaveCount(2)
  await card.getByRole('button', { name: 'Approve' }).click()
  await expect(card.getByRole('status')).toHaveText('You approved this message.')
  await expect.poll(async () => (await sessionState(request, sessionId)).state, { timeout: 60_000 })
    .toBe('waiting_on_client')
}

test.describe('Sessions', () => {
  test.setTimeout(180_000)

  for (const [place, approve] of [['on the session page', approveOnTheSessionPage], ['in Notifications', approveInNotifications]] as const) {
    test(`the owner approves a rule's question ${place}`, async ({ page, request }) => {
      const agentId = await travelPlannerId(request)
      await expectNoRuleFor(request, agentId)
      const label = `E2E client ${Date.now()}`
      const created = await request.post(`${BACKEND_URL}/rules`, { data: { agent_id: agentId, answer: 'ask', enabled: true } })
      expect(created.ok()).toBeTruthy()
      const rule = await created.json()
      let sessionId = ''
      try {
        try {
          sessionId = await sendRequest(request, agentId, label)
          await expect.poll(async () => (await sessionState(request, sessionId)).state, { timeout: 60_000 })
            .toBe('waiting_on_owner')
        } finally {
          await request.delete(`${BACKEND_URL}/rules/${rule.rule_id}`)
        }
        await approve(page, request, sessionId, label)
      } finally {
        // The agent's question stays pending: close the session, ending its call.
        if (sessionId) await request.post(`${BACKEND_URL}/sessions/${sessionId}/close`)
      }
    })
  }

  test("an agent's question is answered by the client and shown to the owner", async ({ page, request }) => {
    const agentId = await travelPlannerId(request)
    await expectNoRuleFor(request, agentId)
    const sessionId = await sendRequest(request, agentId, `E2E client ${Date.now()}`)
    await expect.poll(async () => (await sessionState(request, sessionId)).state, { timeout: 60_000 })
      .toBe('waiting_on_client')

    await page.goto(`/sessions/${sessionId}`)
    const thread = page.getByRole('list', { name: 'Session record' })
    await expect(thread.getByText('Waiting for CI to answer')).toBeVisible({ timeout: 30_000 })
    // The owner sees the question and cannot answer it.
    await expect(thread.getByRole('button')).toHaveCount(0)

    // The agent may ask again before it replies.
    for (let round = 0; round < 4; round += 1) {
      await expect.poll(async () => (await sessionState(request, sessionId)).state, { timeout: 120_000 })
        .toMatch(/^(waiting_on_client|completed)$/)
      const question = (await sessionState(request, sessionId)).history.at(-1)?.question
      if (!question) break
      const answer = question.items.length ? { items: question.items.map(answerTo) } : { text: ANSWER }
      const answered = await request.post(
        `${BACKEND_URL}/sessions/${sessionId}/questions/${question.question_id}/answer`,
        { data: answer },
      )
      expect(answered.ok()).toBeTruthy()
    }

    const client = await sessionState(request, sessionId)
    expect(client.state).toBe('completed')
    expect(client.history.at(-1)?.reply).toBeTruthy()
    await expect(thread.getByText('asked a question').first()).toBeVisible({ timeout: 30_000 })
    await expect(thread.getByText('answered').first()).toBeVisible({ timeout: 30_000 })
    await expect(thread.getByText(ANSWER).first()).toBeVisible()
    await expect(thread.getByText(/^took \d/)).toBeVisible({ timeout: 30_000 })
    await expect(thread.getByText('Waiting for CI to answer')).toHaveCount(0)
  })
})
