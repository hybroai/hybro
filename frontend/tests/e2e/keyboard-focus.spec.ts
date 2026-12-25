import { expect, test, type Page } from '@playwright/test'
import { mockApi } from './fixtures/mock-api'

// Where the keyboard focus goes, with mocked API answers: it needs no backend
// and no account. A browser drops the focus of a button that turns disabled;
// jsdom does not.
const CLIENT = {
  client_id: 'client-1', name: 'CI bot', has_token: true, token_last4: 'WxYz', created_at: '2026-12-23T22:48:00Z',
  last_used_at: null, last_used_via: null, revoked_at: null, managed: false,
}

async function openClients(page: Page) {
  await mockApi(page, {
    // The list and the create share this path; each reads its own fields.
    clients: { ...CLIENT, client_id: 'client-2', name: 'Nightly job', token: 'hybro_client_fake-token', clients: [CLIENT] },
    'clients/token-requirement': { required: true, started_off: false, updated_at: '2026-12-23T22:48:00Z' },
  })
  await page.goto('/connect/clients')
  await expect(page.getByRole('button', { name: 'Actions for CI bot' })).toBeVisible()
}

async function openCreateDialog(page: Page) {
  await openClients(page)
  const create = page.getByRole('button', { name: 'Create client' })
  await create.focus()
  await page.keyboard.press('Enter')
  await expect(page.getByLabel('Name')).toBeFocused()
  return create
}

test('closing the create client dialog returns the focus to its button', async ({ page }) => {
  const create = await openCreateDialog(page)
  await page.keyboard.press('Escape')
  await expect(page.getByRole('dialog')).toHaveCount(0)
  await expect(create).toBeFocused()
})

test('creating a client returns the focus to the button too', async ({ page }) => {
  const create = await openCreateDialog(page)
  await page.keyboard.type('Nightly job')
  await page.keyboard.press('Enter')
  const done = page.getByRole('button', { name: 'Done' })
  await expect(done).toBeVisible()
  await done.focus()
  await page.keyboard.press('Enter')
  await expect(page.getByRole('dialog')).toHaveCount(0)
  await expect(create).toBeFocused()
})

for (const action of ['Rename', 'Rotate token', 'Revoke']) {
  test(`closing the ${action} dialog returns the focus to the client's Actions button`, async ({ page }) => {
    await openClients(page)
    const actions = page.getByRole('button', { name: 'Actions for CI bot' })
    await actions.focus()
    await page.keyboard.press('Enter')
    await page.getByRole('menuitem', { name: action }).focus()
    await page.keyboard.press('Enter')
    await expect(page.getByRole(action === 'Rename' ? 'dialog' : 'alertdialog')).toBeVisible()
    await page.keyboard.press('Escape')
    await expect(page.locator('[role=dialog], [role=alertdialog]')).toHaveCount(0)
    await expect(actions).toBeFocused()
  })
}

const waitingOn = (number: number) => ({
  question_id: `question-${number}`, step_id: `step-${number}`, asked_at: '2026-12-23T22:48:00Z', text: `Allow call ${number}?`,
})

/** A session whose check rules hold two steps. `answer` moves on to the next question, as an answer from any window does. */
async function openSession(page: Page, waiting: number[], linesPerRequest = () => 1) {
  const open = [...waiting]
  const answer = () => {
    open.shift()
    return { status: 'accepted' }
  }
  await mockApi(page, {
    'sessions/session-1/record': () => ({
      session_id: 'session-1', state: open.length ? 'waiting_on_owner' : 'working', paused_agent_id: null, reason: null, agents: [],
      opened_at: '2026-12-23T22:48:00Z', last_activity_at: '2026-12-23T22:48:00Z', client_label: null,
      client: { client_id: 'client-1', name: 'CI bot', has_token: true }, title: 'Plan a trip', status: 'open', conversation_id: null,
      closed_at: null, waiting_question: open.length ? waitingOn(open[0]) : null,
    }),
    'sessions/session-1/steps': () => ({
      session_id: 'session-1',
      total_steps: 2,
      steps: [1, 2].map(number => ({
        step_id: `step-${number}`, client_id: 'client-1', prompt: `Request ${number}${'\nline'.repeat(linesPerRequest() - 1)}`, files: [], agent_id: 'agent-1', agent_name: 'Travel Planner Agent',
        skill: null, chosen_by: 'named', state: open.includes(number) ? 'waiting_on_owner' : 'working', reason: null, result: null, reply_files: [],
        sent_at: '2026-12-23T22:48:00Z', started_at: null, finished_at: null, duration_ms: null, questions: [],
      })),
    }),
    'sessions/session-1/record/questions/question-1/answer': answer,
    'sessions/session-1/record/questions/question-2/answer': answer,
  })
  await page.goto('/sessions/session-1')
  await expect(page.getByText(`Allow call ${waiting[0]}?`)).toBeVisible()
  await expect(page.getByRole('heading', { name: 'Your check rule needs your approval' })).toBeFocused()
  return answer
}

/** A bar that mounts takes the focus in the next frame. */
const nextFrames = (page: Page) => page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))))

const stepOf = (page: Page, number: number) => page.getByRole('list', { name: 'Session record' }).locator('> li').filter({ hasText: `Request ${number}` })

for (const button of ['Approve', 'Reject']) {
  test(`${button} by keyboard moves the focus to the next question, then to the answered step`, async ({ page }) => {
    await openSession(page, [1, 2])
    await page.getByRole('button', { name: button }).focus()
    await page.keyboard.press('Enter')
    await expect(page.getByText('Allow call 2?')).toBeVisible()
    await expect(page.getByRole('heading', { name: 'Your check rule needs your approval' })).toBeFocused()

    await page.getByRole('button', { name: button }).focus()
    await page.keyboard.press('Enter')
    await expect(page.getByTestId('hitl-response-bar')).toHaveCount(0)
    await expect(stepOf(page, 2)).toBeFocused()
    await expect(stepOf(page, 2)).toHaveAccessibleName(/^CI bot asked Travel Planner Agent/)
  })
}

test('an answer from another window leaves the focus where it is', async ({ page }) => {
  const answerElsewhere = await openSession(page, [1, 2])
  const copy = page.getByRole('button', { name: 'Copy session ID' })
  await copy.focus()
  answerElsewhere()
  await expect(page.getByText('Allow call 2?')).toBeVisible({ timeout: 10_000 })
  await nextFrames(page)
  await expect(copy).toBeFocused()
  answerElsewhere()
  await expect(page.getByTestId('hitl-response-bar')).toHaveCount(0, { timeout: 10_000 })
  await expect(copy).toBeFocused()
})

test('an answer from another window does not move the page of an owner who scrolled up to read', async ({ page }) => {
  const answerElsewhere = await openSession(page, [1, 2], () => 60)
  // The page opens on the question.
  await expect(page.getByRole('button', { name: 'Approve' })).toBeInViewport({ ratio: 1 })
  await page.mouse.move(500, 300)
  await page.mouse.wheel(0, -10_000)
  await expect.poll(() => page.evaluate(() => window.scrollY)).toBe(0)
  answerElsewhere()
  await expect(page.getByText('Allow call 2?')).toBeVisible({ timeout: 10_000 })
  await nextFrames(page)
  expect(await page.evaluate(() => window.scrollY)).toBe(0)
})

/** Holds the reads of the steps until the returned function is called. */
async function holdSteps(page: Page) {
  let release = () => {}
  const released = new Promise<void>(resolve => { release = resolve })
  await page.route('**/sessions/session-1/steps*', async route => {
    await released
    await route.fallback()
  })
  return release
}

test('an owner who answers by keyboard sees the whole next question, and reaches its buttons when the steps above it grow', async ({ page }) => {
  await openSession(page, [1, 2], () => 60)
  const releaseSteps = await holdSteps(page)
  await page.getByRole('button', { name: 'Approve' }).focus()
  await page.keyboard.press('Enter')
  await expect(page.getByText('Allow call 2?')).toBeInViewport({ ratio: 1 })
  await nextFrames(page)
  await expect(page.getByRole('button', { name: 'Approve' })).toBeInViewport({ ratio: 1 })
  releaseSteps()
  await expect(stepOf(page, 1)).toContainText('is working on it')
  const heading = page.getByRole('heading', { name: 'Your check rule needs your approval' })
  await expect(heading).toBeFocused()
  await expect(heading).toBeInViewport({ ratio: 1 })
  // Past the question's text, which takes the focus because it can scroll, and Reject.
  for (let presses = 0; presses < 3; presses++) await page.keyboard.press('Tab')
  await expect(page.getByRole('button', { name: 'Approve' })).toBeFocused()
  await expect(page.getByRole('button', { name: 'Approve' })).toBeInViewport({ ratio: 1 })
})

test('a step that grows in a later poll does not scroll the page', async ({ page }) => {
  let lines = 60
  await openSession(page, [1, 2], () => lines)
  // The steps are read before the record.
  await page.route('**/sessions/session-1/record', async route => {
    await expect(stepOf(page, 1)).toContainText('is working on it')
    await route.fallback()
  })
  await page.getByRole('button', { name: 'Approve' }).focus()
  await page.keyboard.press('Enter')
  await expect(page.getByText('Allow call 2?')).toBeVisible()
  await nextFrames(page)
  const before = await page.evaluate(() => ({ top: window.scrollY, height: document.documentElement.scrollHeight }))
  lines = 80
  await expect.poll(() => page.evaluate(() => document.documentElement.scrollHeight), { timeout: 10_000 }).toBeGreaterThan(before.height)
  await nextFrames(page)
  expect(await page.evaluate(() => window.scrollY)).toBe(before.top)
})

test('the page stays with an owner who scrolls away while the steps are still being read', async ({ page }) => {
  await openSession(page, [1, 2], () => 60)
  const releaseSteps = await holdSteps(page)
  await page.getByRole('button', { name: 'Approve' }).focus()
  await page.keyboard.press('Enter')
  await expect(page.getByText('Allow call 2?')).toBeVisible()
  await nextFrames(page)
  await page.mouse.move(500, 300)
  await page.mouse.wheel(0, -10_000)
  await expect.poll(() => page.evaluate(() => window.scrollY)).toBe(0)
  releaseSteps()
  await expect(stepOf(page, 1)).toContainText('is working on it')
  await nextFrames(page)
  expect(await page.evaluate(() => window.scrollY)).toBe(0)
})

test('the focus stays with an owner who moved on while the answer was saved', async ({ page }) => {
  await openSession(page, [1])
  let save = () => {}
  let asked = () => {}
  const answering = new Promise<void>(resolve => { asked = resolve })
  await page.route('**/questions/question-1/answer', async route => {
    await new Promise<void>(resolve => {
      save = resolve
      asked()
    })
    await route.fallback()
  })
  await page.getByRole('button', { name: 'Approve' }).focus()
  await page.keyboard.press('Enter')
  const copy = page.getByRole('button', { name: 'Copy session ID' })
  await copy.focus()
  await answering
  save()
  await expect(page.getByTestId('hitl-response-bar')).toHaveCount(0)
  await expect(copy).toBeFocused()
})
