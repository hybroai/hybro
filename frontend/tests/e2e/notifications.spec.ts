import { expect, test, type Page } from '@playwright/test'
import { settingsView } from '../fixtures/instance-settings'
import { mockApi, stopAnimations } from './fixtures/mock-api'

// The bell and its pane with mocked API answers: it needs no backend and no account.
const AT = '2026-12-23T22:48:00Z'
const CLIENT = { client_id: 'client-1', name: 'CI bot', has_token: true }

/** What waits, for every tab that uses it, as one backend. An answer is saved once. */
function backend() {
  const held = [1, 2, 3].map(number => ({ number, open: true }))
  const asked = [
    { id: 'destination', type: 'text', prompts: ['Where to?', 'How many days?'], choices: [] as string[], open: true },
    { id: 'format', type: 'single_choice', prompts: ['Which format?'], choices: ['PDF', 'Slides'], open: true },
    { id: 'push', type: 'approval', prompts: ['May I push to main?'], choices: [], open: true },
    { id: 'login', type: 'authentication', prompts: ['Sign in to the ticket shop.'], choices: [], open: true },
  ]
  const state = (open: boolean) => open ? 'waiting_on_owner' : 'working'
  const session = ({ number, open }: typeof held[number]) => ({
    session_id: `s${number}`, title: `Session ${number}`, client: CLIENT, client_label: null, agents: [{ agent_id: 'agent-1', name: 'Deploy Agent' }],
    state: state(open), reason: null, paused_agent_id: null, conversation_id: null, opened_at: AT, last_activity_at: AT, closed_at: null,
    total_steps: 1, steps: [{ step_id: `step-${number}`, number: 1, agent_id: 'agent-1', state: state(open), reason: null }],
  })
  const answers: Record<string, unknown> = {
    settings: settingsView(),
    sessions: () => ({ sessions: held.map(session) }),
    rooms: () => ({
      items: asked.map(({ id, open }) => ({
        conversation_id: id, title: `Chat ${id}`, last_activity_at: AT, is_pinned: false, status: open ? 'awaiting_input' : 'processing',
      })),
    }),
  }
  for (const item of held) {
    const { number } = item
    answers[`sessions/s${number}/record`] = () => ({
      ...session(item), status: 'open', waiting_question: item.open ? { step_id: `step-${number}`, question_id: `question-${number}` } : null,
    })
    answers[`sessions/s${number}/steps`] = () => ({
      session_id: `s${number}`, total_steps: 1,
      steps: [{
        step_id: `step-${number}`, client_id: 'client-1', prompt: `Deploy build ${number}.`, files: [], agent_id: 'agent-1', agent_name: 'Deploy Agent',
        skill: null, chosen_by: 'named', state: state(item.open), reason: null, agent_message: null, result: null, reply_files: [],
        sent_at: AT, started_at: null, finished_at: null, duration_ms: null,
        questions: [{
          question_id: `question-${number}`, asked_by: 'system', prompt_type: 'approval', asked_at: AT,
          items: [{ label: null, text: `Allow this call ${number}?` }], outcome: item.open ? 'pending' : 'answered', resolved_at: null, answers: [],
          answered_by: item.open ? null : 'owner', answered_by_client_id: null,
        }],
      }],
    })
  }
  for (const item of asked) {
    answers[`rooms/${item.id}/hitl/pending`] = () => ({
      requests: item.open ? item.prompts.map((prompt, index) => ({
        request_id: `${item.id}-${index}`, message_id: 'm', source: 'supervisor', prompt, prompt_type: item.type, choices: item.choices, required: true,
        allow_other: false, status: 'pending', interaction_id: item.id, interaction_version: 1, question_count: item.prompts.length, question_index: index,
        client_request_id: `run-${item.id}`, created_at: AT,
      })) : [],
    })
  }
  const sent: unknown[] = []
  /** Opens a page of this backend. */
  const use = async (page: Page) => {
    await mockApi(page, answers)
    await page.route(/\/(questions\/question-\d\/answer|hitl\/respond-batch)$/, route => {
      const [, kind, id] = /\/(sessions\/s|rooms\/)(\w+)\//.exec(route.request().url())!
      const item = kind === 'rooms/' ? asked.find(other => other.id === id)! : held[Number(id) - 1]
      if (!item.open) return route.fulfill({ status: 409, json: { detail: { code: 'question_not_pending', message: 'Not pending' } } })
      item.open = false
      sent.push(route.request().postDataJSON())
      return route.fulfill({ json: { status: 'accepted', success: true } })
    })
  }
  return { use, sent, held, asked }
}

const bell = (page: Page) => page.getByRole('button', { name: /^Notifications/ })
const pane = (page: Page) => page.getByRole('dialog', { name: 'Notifications', exact: true })
const card = (page: Page, title: string) => pane(page).getByRole('listitem', { name: title, exact: true })

async function openPane(page: Page, path = '/permissions') {
  await page.goto(path)
  await stopAnimations(page)
  await bell(page).click()
  await expect(card(page, 'Session 1')).toBeVisible()
}

for (const width of [1440, 900, 375]) {
  test(`both groups fit at ${width}px, and the bar keeps its height`, async ({ page }) => {
    await page.setViewportSize({ width, height: 844 })
    await backend().use(page)
    await openPane(page)
    await expect(bell(page)).toHaveAccessibleName('Notifications, 7 waiting')
    await expect(pane(page).getByRole('heading', { level: 3 })).toHaveText(['Approvals', 'Questions from your chats'])
    expect((await page.getByRole('banner').boundingBox())!.height).toBe(54)
    const box = (await pane(page).boundingBox())!
    expect(box.x).toBeGreaterThanOrEqual(0)
    expect(box.x + box.width).toBeLessThanOrEqual(width)
    expect(await pane(page).evaluate(element => element.scrollWidth - element.clientWidth)).toBe(0)
    expect(await page.evaluate(() => document.documentElement.scrollWidth - innerWidth)).toBeLessThanOrEqual(0)
    // What scrolls stays under the bar with the title, also the dots of a session.
    const dots = card(page, 'Session 2').locator('[data-dot]').first()
    const close = (await pane(page).getByRole('button', { name: 'Close' }).boundingBox())!
    const middle = close.y + close.height / 2
    await dots.evaluate((dot, y) => { dot.closest('[role=dialog]')!.scrollTop += dot.getBoundingClientRect().y - y }, middle)
    const dot = (await dots.boundingBox())!
    expect(Math.abs(dot.y - middle)).toBeLessThanOrEqual(1)
    expect(await page.evaluate(({ x, y }) => document.elementFromPoint(x, y)?.closest('a'), { x: dot.x + 4, y: dot.y + 4 })).toBeNull()
    if (width === 375) {
      for (const button of [bell(page), card(page, 'Session 1').getByRole('button', { name: 'Approve' })]) {
        const size = (await button.boundingBox())!
        expect(Math.min(size.width, size.height)).toBeGreaterThanOrEqual(44)
      }
    }
  })
}

test('everything can be answered by keyboard only', async ({ page }) => {
  const api = backend()
  await api.use(page)
  await page.goto('/permissions')
  await expect(bell(page)).toHaveAccessibleName('Notifications, 7 waiting')
  await bell(page).focus()
  await page.keyboard.press('Enter')
  await expect(pane(page)).toBeFocused()
  await expect(card(page, 'Session 1')).toBeVisible()

  for (const [title, button, result] of [['Session 1', 'Approve', 'You approved this message.'], ['Session 2', 'Reject', 'You rejected this message.']]) {
    await card(page, title).getByRole('button', { name: button }).focus()
    await page.keyboard.press('Enter')
    await expect(card(page, title).getByRole('status')).toHaveText(result)
    // The button is gone, and the pane has the focus.
    await expect(pane(page)).toBeFocused()
  }

  const form = card(page, 'Chat destination')
  await form.getByPlaceholder('Type your answer…').focus()
  await page.keyboard.type('Kyoto')
  await form.getByRole('button', { name: 'Next', exact: true }).focus()
  await page.keyboard.press('Enter')
  await expect(form.getByText('How many days?').first()).toBeVisible()
  await form.getByPlaceholder('Type your answer…').focus()
  await page.keyboard.type('Three')
  await page.keyboard.press('Enter')
  await expect(form.getByRole('status')).toHaveText('Answer sent.')

  for (const [title, choice] of [['Chat format', 'Slides'], ['Chat login', '']]) {
    const choices = card(page, title)
    await choices.getByRole('radio', { name: choice }).first().focus()
    await page.keyboard.press('Space')
    await choices.getByRole('button', { name: 'Send' }).focus()
    await page.keyboard.press('Enter')
    await expect(choices.getByRole('status')).toHaveText('Answer sent.')
  }

  await expect(bell(page)).toHaveAccessibleName('Notifications, 2 waiting')
  expect(api.sent).toHaveLength(5)
  expect(api.sent[2]).toMatchObject({ interaction_id: 'destination', client_request_id: 'run-destination' })
  await page.keyboard.press('Escape')
  await expect(pane(page)).toHaveCount(0)
  await expect(bell(page)).toBeFocused()
})

test('of two tabs only the first answer counts, and the second one is told so', async ({ page, context }) => {
  const api = backend()
  const other = await context.newPage()
  for (const tab of [page, other]) {
    await api.use(tab)
    await openPane(tab)
  }
  await card(page, 'Session 1').getByRole('button', { name: 'Reject' }).click()
  await expect(card(page, 'Session 1').getByRole('status')).toHaveText('You rejected this message.')
  await card(other, 'Session 1').getByRole('button', { name: 'Approve' }).click()
  await expect(card(other, 'Session 1').getByRole('status')).toHaveText('This message no longer waits for you.')
  await expect(other.getByText('You approved')).toHaveCount(0)
  expect(api.sent).toHaveLength(1)
})

test('the next Approve stays at the same place when a card before it ends', async ({ page }) => {
  const api = backend()
  await api.use(page)
  await openPane(page)
  const approve = card(page, 'Session 3').getByRole('button', { name: 'Approve' })
  const before = await approve.boundingBox()
  const form = card(page, 'Chat push')
  const below = await form.boundingBox()

  api.held[0].open = false
  await expect(card(page, 'Session 1').getByRole('status')).toHaveText('This message no longer waits for you.', { timeout: 15_000 })
  expect(await approve.boundingBox()).toEqual(before)

  await card(page, 'Session 2').getByRole('button', { name: 'Approve' }).click()
  await expect(card(page, 'Session 2').getByRole('status')).toHaveText('You approved this message.')
  expect(await approve.boundingBox()).toEqual(before)

  // The same for the forms, one that ends elsewhere and one that is sent from here.
  api.asked[1].open = false
  await expect(card(page, 'Chat format').getByText('This question no longer waits for you.')).toBeVisible({ timeout: 15_000 })
  expect(await form.boundingBox()).toEqual(below)
  await form.getByRole('button').last().scrollIntoViewIfNeeded()
  const login = await card(page, 'Chat login').boundingBox()
  await form.getByRole('button', { name: /^(Approve|Allow)/ }).click()
  await expect(form.getByRole('status')).toHaveText('Answer sent.')
  expect(await card(page, 'Chat login').boundingBox()).toEqual(login)
})

for (const width of [1440, 375]) {
  test(`an answer that fails moves nothing at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 844 })
    const api = backend()
    await api.use(page)
    await openPane(page)
    let fail = () => {}
    await page.route(/\/(questions\/question-\d\/answer|hitl\/respond-batch)$/, async route => {
      await new Promise<void>(resolve => { fail = resolve })
      await route.fulfill({ status: 500, json: { detail: 'down' } })
    })
    for (const [title, next, text] of [
      ['Session 1', 'Session 2', "Hybro couldn't confirm your answer. Try again."],
      ['Chat push', 'Chat login', "Hybro couldn't confirm your answers. Send them again."],
    ]) {
      const failed = card(page, title)
      const asked = page.waitForRequest(request => /answer$|respond-batch$/.test(request.url()))
      await failed.getByRole('button', { name: /^(Approve|Allow)/ }).click()
      await asked
      // The owner goes on to another card while it is on its way.
      await card(page, title === 'Session 1' ? 'Chat login' : 'Session 1').scrollIntoViewIfNeeded()
      const before = await card(page, next).boundingBox()
      fail()
      await expect(failed.getByRole('alert')).toHaveText(text)
      await page.waitForTimeout(200)
      expect(await card(page, next).boundingBox()).toEqual(before)
      // The text stands in the free space at the end of its own card, and covers nothing.
      const alert = (await failed.getByRole('alert').boundingBox())!
      const own = (await failed.boundingBox())!
      const link = (await failed.getByRole('link', { name: /^(View session|Open chat)$/ }).boundingBox())!
      expect(alert.y + alert.height).toBeLessThanOrEqual(own.y + own.height)
      if (title === 'Chat push') expect(alert.x).toBeGreaterThanOrEqual(link.x + link.width)
      else expect(alert.y).toBeGreaterThanOrEqual((await failed.getByRole('button', { name: 'Approve' }).boundingBox())!.y + 34)
    }
    // The other answer counted: nothing asks the owner to send this one again.
    api.asked[2].open = false
    await expect(card(page, 'Chat push').getByText('This question no longer waits for you.')).toBeVisible({ timeout: 15_000 })
    await expect(card(page, 'Chat push').getByText('Send them again')).toBeHidden()
  })
}

for (const path of ['/', '/sessions/s3', '/room/format']) {
  test(`opens over ${path}, which can still be used`, async ({ page }) => {
    const api = backend()
    await api.use(page)
    await openPane(page, path)
    await card(page, 'Session 3').getByRole('button', { name: 'Approve' }).click()
    await expect(card(page, 'Session 3').getByRole('status')).toHaveText('You approved this message.')
    await expect(bell(page)).toHaveAccessibleName('Notifications, 6 waiting')
    // Its link closes it, also when it leads to the page that is open.
    await card(page, 'Session 3').getByRole('link', { name: 'View session' }).click()
    await expect(page).toHaveURL(/\/sessions\/s3\?message=step-3$/)
    await expect(pane(page)).toHaveCount(0)
  })
}

test('the sessions pane and this one never hide each other', async ({ page }) => {
  await backend().use(page)
  await openPane(page, '/sessions')
  // The pane lies over the button, but the keyboard reaches it.
  await page.getByRole('button', { name: 'Quickview of Session 1' }).focus()
  await page.keyboard.press('Enter')
  const session = page.getByRole('dialog', { name: 'Session Session 1' })
  await expect(session).toBeFocused()
  await expect(pane(page)).toHaveCount(0)
  await bell(page).click()
  await expect(card(page, 'Session 1')).toBeVisible()
  // On top of the other one, and Escape closes only this one.
  await card(page, 'Session 1').getByRole('button', { name: 'Reject' }).click({ trial: true })
  await pane(page).focus()
  await page.keyboard.press('Escape')
  await expect(pane(page)).toHaveCount(0)
  await expect(session).toBeVisible()
})
