import { expect, test, type Page } from '@playwright/test'
import { settingsView } from '../fixtures/instance-settings'
import { mockApi } from './fixtures/mock-api'

// Where the keyboard focus goes, with mocked API answers: it needs no backend
// and no account. A browser drops the focus of a button that turns disabled;
// jsdom does not.
const CLIENT = {
  client_id: 'client-1', name: 'CI bot', has_token: true, token_last4: 'WxYz', created_at: '2026-12-23T22:48:00Z',
  last_used_at: null, last_used_via: null, revoked_at: null, managed: false,
}

async function openClients(page: Page, path = '/clients') {
  await mockApi(page, {
    // The list and the create share this path; each reads its own fields.
    clients: { ...CLIENT, client_id: 'client-2', name: 'Nightly job', token: 'hybro_client_fake-token', clients: [CLIENT] },
    'clients/token-requirement': { required: true, started_off: false, updated_at: '2026-12-23T22:48:00Z' },
  })
  await page.goto(path)
  // Its row, or its page.
  await expect(page.getByRole('main').getByText('CI bot').first()).toBeVisible()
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
    await openClients(page, '/clients/client-1')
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

/** A session whose check rules hold messages. `answer` decides one of them, as an answer from any window does. */
async function openSession(page: Page, waiting: number[], linesPerMessage = () => 1) {
  const open = new Set(waiting)
  const answer = (number: number) => {
    open.delete(number)
    return { status: 'accepted' }
  }
  await mockApi(page, {
    'sessions/session-1/record': () => ({
      session_id: 'session-1', state: open.size ? 'waiting_on_owner' : 'working', paused_agent_id: null, reason: null, agents: [],
      opened_at: '2026-12-23T22:48:00Z', last_activity_at: '2026-12-23T22:48:00Z', client_label: null,
      client: { client_id: 'client-1', name: 'CI bot', has_token: true }, title: 'Plan a trip', status: 'open', conversation_id: null,
      closed_at: null, waiting_question: null,
    }),
    'sessions/session-1/steps': () => ({
      session_id: 'session-1',
      total_steps: 2,
      steps: [1, 2].map(number => ({
        step_id: `step-${number}`, client_id: 'client-1', prompt: `Request ${number}${'\nline'.repeat(linesPerMessage() - 1)}`, files: [], agent_id: 'agent-1', agent_name: 'Travel Planner Agent',
        skill: null, chosen_by: 'named', state: open.has(number) ? 'waiting_on_owner' : 'working', reason: null, result: null, reply_files: [],
        sent_at: '2026-12-23T22:48:00Z', started_at: null, finished_at: null, duration_ms: null,
        questions: open.has(number) ? [{
          question_id: `question-${number}`, asked_by: 'system', prompt_type: 'approval', asked_at: '2026-12-23T22:48:00Z',
          items: [{ label: null, text: `Allow call ${number}?` }], outcome: 'pending', resolved_at: null, answers: [], answered_by: null, answered_by_client_id: null,
        }] : [],
      })),
    }),
    'sessions/session-1/record/questions/question-1/answer': () => answer(1),
    'sessions/session-1/record/questions/question-2/answer': () => answer(2),
  })
  await page.goto('/sessions/session-1')
  await expect(page.getByText(`Allow call ${waiting[0]}?`)).toBeVisible()
  return answer
}

/** What the page does after a change is done two frames later. */
const nextFrames = (page: Page) => page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))))

const messageOf = (page: Page, number: number) => page.getByRole('list', { name: 'Session record' }).locator('> li').nth(number - 1)

for (const button of ['Approve', 'Reject']) {
  test(`${button} by keyboard gives the focus to the message, and Tab goes on from there`, async ({ page }) => {
    await openSession(page, [1, 2])
    for (const number of [1, 2]) {
      await messageOf(page, number).getByRole('button', { name: button }).focus()
      await page.keyboard.press('Enter')
      await expect(messageOf(page, number)).toContainText('Working on it')
      await expect(messageOf(page, number)).toBeFocused()
      await expect(messageOf(page, number)).toHaveAccessibleName(`Message ${number}, CI bot to Travel Planner Agent`)
      if (number === 1) {
        await page.keyboard.press('Tab')
        await expect(messageOf(page, 2).getByRole('button', { name: 'Reject' })).toBeFocused()
      }
    }
  })
}

test('an answer from another window moves neither the focus nor the page', async ({ page }) => {
  const answerElsewhere = await openSession(page, [1, 2], () => 60)
  const find = page.getByRole('searchbox', { name: 'Find in session' })
  await find.focus()
  await page.mouse.move(500, 600)
  await page.mouse.wheel(0, 200)
  await expect.poll(() => page.evaluate(() => window.scrollY)).toBe(200)
  answerElsewhere(1)
  await expect(messageOf(page, 1)).toContainText('Working on it', { timeout: 10_000 })
  await nextFrames(page)
  await expect(find).toBeFocused()
  expect(await page.evaluate(() => window.scrollY)).toBe(200)
})

test('a message that grows in a later poll does not scroll the page', async ({ page }) => {
  let lines = 60
  await openSession(page, [1, 2], () => lines)
  await messageOf(page, 1).getByRole('button', { name: 'Approve' }).focus()
  await page.keyboard.press('Enter')
  await expect(messageOf(page, 1)).toBeFocused()
  await nextFrames(page)
  const before = await page.evaluate(() => ({ top: window.scrollY, height: document.documentElement.scrollHeight }))
  expect(before.top).toBeGreaterThan(0)
  lines = 80
  await expect.poll(() => page.evaluate(() => document.documentElement.scrollHeight), { timeout: 10_000 }).toBeGreaterThan(before.height)
  await nextFrames(page)
  expect(await page.evaluate(() => window.scrollY)).toBe(before.top)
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
  await answering
  // The button is off, and keeps the focus.
  await expect(page.getByRole('button', { name: 'Approve' })).toBeFocused()
  const copy = page.getByRole('button', { name: 'Copy session ID' })
  await copy.focus()
  save()
  await expect(page.getByRole('button', { name: 'Approve' })).toHaveCount(0)
  await expect(copy).toBeFocused()
})

const pinnedChat = (number: number) => ({
  conversation_id: `room-${number}`, title: `Chat ${number}`, last_activity_at: '2026-12-23T22:48:00Z',
  is_pinned: true, pin_order: number, status: 'idle',
})

/** The frame at `path`, with the menu of this window size on screen. */
async function openFrame(page: Page, path: string, size: 'phone' | 'wide') {
  if (size === 'phone') await page.setViewportSize({ width: 390, height: 844 })
  await mockApi(page, {
    rooms: { items: [1, 2, 3].map(pinnedChat) }, 'rooms/pinned-order': { success: true }, settings: settingsView(),
  })
  await page.goto(path)
  const menu = page.getByRole('navigation', { name: 'Console' })
  const button = page.getByRole('button', { name: 'Menu', exact: true })
  if (size === 'phone') {
    await button.focus()
    await page.keyboard.press('Enter')
  }
  await expect(menu).toBeVisible()
  return { menu, button }
}

test('closing the window "Add permission" returns the focus to its button', async ({ page }) => {
  await mockApi(page, {
    rules: { rules: [] },
    'agent/getAllAgents': { success: true, agents: [{ agent_id: 'a', name: 'Test Agent', description: '', version: '1', provider_id: 'owner', status: 'active', source: 'cloud', capabilities: {}, skills: [], default_input_modes: [], default_output_modes: [] }] },
    'agent/getAgent/me': { success: true, agents: [] },
    agentGroups: { success: true, groups: [] },
  })
  await page.goto('/permissions')
  const add = page.getByRole('button', { name: 'Add permission' })
  await add.focus()
  await page.keyboard.press('Enter')
  await expect(page.getByLabel('When a message goes to')).toBeFocused()
  await page.keyboard.press('Escape')
  await expect(page.getByRole('dialog')).toHaveCount(0)
  await expect(add).toBeFocused()
})

test('the phone menu starts at its first entry and gives the focus back', async ({ page }) => {
  const { menu, button } = await openFrame(page, '/permissions', 'phone')
  await expect(page.getByRole('dialog', { name: 'Menu' })).toBeFocused()
  await page.keyboard.press('Tab')
  await expect(menu.getByRole('link', { name: 'Overview' })).toBeFocused()
  await page.keyboard.press('Escape')
  await expect(menu).toHaveCount(0)
  await expect(button).toBeFocused()
})

for (const size of ['phone', 'wide'] as const) {
  test(`the focus stays in the menu between Chat and the main menu (${size})`, async ({ page }) => {
    const { menu } = await openFrame(page, '/permissions', size)
    const back = menu.getByRole('button', { name: 'Back to the main menu' })
    const chat = menu.getByRole('link', { name: 'Chat', exact: true })
    await chat.focus()
    await page.keyboard.press('Enter')
    await expect(page).toHaveURL('/chat')
    await expect(back).toBeFocused()
    await page.keyboard.press('Enter')
    await expect(chat).toBeFocused()
    await page.keyboard.press('Enter')
    await expect(back).toBeFocused()
  })
}

test('Tab goes through the bar, then the menu from top to bottom, then the page', async ({ page }) => {
  await openFrame(page, '/settings/system', 'wide')
  await expect(page.getByRole('main').getByRole('button').first()).toBeVisible()
  const order: string[] = []
  for (let presses = 0; presses < 21; presses++) {
    await page.keyboard.press('Tab')
    order.push(await page.evaluate(() => {
      const element = document.activeElement!
      return element.closest('main') ? 'page' : element.getAttribute('aria-label') ?? element.textContent!.replace(/(⌘|Ctrl) K$/, '')
    }))
  }
  expect(order).toEqual([
    'Collapse sidebar', 'Hybro, go to Overview', 'Search Console...', 'Notifications', 'Overview', 'Sessions', 'Chat', 'Agents', 'Clients', 'Permissions', 'Settings', 'Model provider', 'General', 'System',
    ...['Documentation', 'Discord', 'X', 'LinkedIn', 'GitHub'].map(name => `${name}, opens in a new tab`),
    expect.stringMatching(/Owner Account menu$/), 'page',
  ])
})

test('a pinned chat moves with the keyboard', async ({ page }) => {
  const { menu } = await openFrame(page, '/chat', 'wide')
  await menu.getByRole('button', { name: 'Reorder Chat 1' }).focus()
  await page.keyboard.press('Space')
  await expect(page.getByText('Draggable item room-1 was moved over droppable area room-1.')).toBeAttached()
  // dnd-kit measures the picked row before it can move it.
  await nextFrames(page)
  await page.keyboard.press('ArrowDown')
  await expect(page.getByText('Draggable item room-1 was moved over droppable area room-2.')).toBeAttached()
  const saved = page.waitForRequest(request => request.method() !== 'GET' && request.url().includes('/rooms'))
  await page.keyboard.press('Space')
  expect((await saved).postDataJSON()).toEqual({ conversation_ids: ['room-2', 'room-1', 'room-3'] })
})

test('a pinned chat moves with the mouse', async ({ page }) => {
  const { menu } = await openFrame(page, '/chat', 'wide')
  const handle = (await menu.getByRole('button', { name: 'Reorder Chat 1' }).boundingBox())!
  const x = handle.x + handle.width / 2
  const y = handle.y + handle.height / 2
  const saved = page.waitForRequest(request => request.method() !== 'GET' && request.url().includes('/rooms'))
  await page.mouse.move(x, y)
  await page.mouse.down()
  await page.mouse.move(x, y + handle.height, { steps: 5 })
  await nextFrames(page)
  await page.mouse.up()
  expect((await saved).postDataJSON()).toEqual({ conversation_ids: ['room-2', 'room-1', 'room-3'] })
})

test.describe('with touch', () => {
  test.use({ hasTouch: true })

  test('the user menu works inside the phone menu', async ({ page }) => {
    const { menu } = await openFrame(page, '/permissions', 'phone')
    await menu.getByRole('button', { name: /Account menu/ }).click()
    const theme = page.getByRole('menuitem', { name: 'Theme' })
    await theme.tap()
    await page.getByRole('menuitemradio', { name: 'Dark' }).tap()
    await expect(page.locator('html')).toHaveClass(/dark/)
    await theme.tap()
    await page.getByRole('menuitemradio', { name: 'Light' }).tap()
    await expect(page.locator('html')).not.toHaveClass(/dark/)

    await page.getByRole('menuitem', { name: 'Account' }).click()
    await expect(menu).toHaveCount(0)
    await expect(page).toHaveURL(/\/account$/)
    const name = page.getByRole('main').getByLabel('Name')
    await name.click()
    await page.keyboard.type(' the owner')
    await expect(name).toHaveValue(/ the owner$/)
    await expect(name).toBeFocused()
  })
})
