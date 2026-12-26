import { expect, test, type Page } from '@playwright/test'
import { mockApi, stopAnimations } from './fixtures/mock-api'

// Layout only, with mocked API answers: it needs no backend and no account.
const WIDTHS = [375, 768, 900, 1024, 1440]
const WORD = 'x'.repeat(3000)
const LINK = `https://example.com/${'path'.repeat(56)}`
const NORMAL = 'Plan a trip of three days with temples, food and one free evening. '.repeat(6).trim()
const REPLY = [
  `Reply ${WORD}`,
  LINK,
  `\`${WORD}\``,
  '```text\n' + 'code '.repeat(100) + '\n```',
  `| Column | ${'Heading'.repeat(20)} |\n| --- | --- |\n| ${'cell'.repeat(20)} | ${'value'.repeat(40)} |`,
].join('\n\n')

function step(overrides: Record<string, unknown>) {
  return {
    step_id: 'step-1', client_id: 'client-1', prompt: 'Plan a trip', files: [], agent_id: 'agent-1', agent_name: 'Travel Planner Agent',
    skill: null, chosen_by: 'named', state: 'completed', reason: null, result: 'Done.', reply_files: [],
    sent_at: '2026-12-23T22:48:00Z', started_at: '2026-12-23T22:48:01Z', finished_at: '2026-12-23T22:49:00Z', duration_ms: 59000,
    questions: [], ...overrides,
  }
}

function question(overrides: Record<string, unknown>) {
  return {
    question_id: 'question-1', asked_by: 'agent', prompt_type: 'information', asked_at: '2026-12-23T22:48:02Z', items: [],
    outcome: 'answered', resolved_at: '2026-12-23T22:48:30Z', answers: [], answered_by: 'client', answered_by_client_id: 'client-1', ...overrides,
  }
}

const file = (id: string, name: string) => ({ file_id: id.padEnd(32, '0'), name, mime_type: 'text/plain', size_bytes: 1229 })

function session(text: string, overrides: Record<string, unknown> = {}) {
  return {
    session_id: 'session-1', state: 'waiting_on_owner', paused_agent_id: null, reason: null,
    agents: [{ agent_id: 'agent-1', name: text }], opened_at: '2026-12-23T22:48:00Z', last_activity_at: '2026-12-23T22:49:00Z',
    client_label: text, client: { client_id: 'client-1', name: text, has_token: true }, title: text,
    status: 'open', conversation_id: null, closed_at: null,
    waiting_question: { question_id: 'question-9', step_id: 'step-4', asked_at: '2026-12-23T22:49:00Z', text: `Allow this call?\n\n${text}` },
    ...overrides,
  }
}

async function openSession(page: Page, record: unknown, steps: unknown[], query = '') {
  await mockApi(page, {
    'sessions/session-1/record': record,
    'sessions/session-1/steps': { session_id: 'session-1', steps, total_steps: steps.length },
  })
  await page.goto(`/sessions/session-1${query}`)
  await expect(page.getByRole('list', { name: 'Session record' })).toBeVisible()
  await stopAnimations(page)
}

/** The texts drawn outside their column, except inside a box that scrolls or cuts them itself. */
function measure(page: Page) {
  return page.evaluate(() => {
    const outside: string[] = []
    for (const column of document.querySelectorAll('main header, section[aria-label="Conversation"], aside[aria-label="Details"]')) {
      const box = column.getBoundingClientRect()
      if (box.left < 0 || box.right > window.innerWidth + 1) outside.push(`${column.tagName} column`)
      const walker = document.createTreeWalker(column, NodeFilter.SHOW_TEXT)
      while (walker.nextNode()) {
        const text = walker.currentNode
        let clipped = false
        for (let parent = text.parentElement; parent && parent !== column; parent = parent.parentElement) {
          const style = getComputedStyle(parent)
          clipped ||= style.overflowX === 'auto' || style.overflowX === 'scroll' || style.textOverflow === 'ellipsis' || parent.classList.contains('sr-only')
        }
        if (clipped) continue
        const range = document.createRange()
        range.selectNodeContents(text)
        // The space at the end of a kept line hangs past the edge; it draws nothing.
        if ([...range.getClientRects()].some(rect => rect.right > box.right + 5)) outside.push(text.textContent!.slice(0, 30))
      }
    }
    return { outside, pageOverflow: document.documentElement.scrollWidth - window.innerWidth }
  })
}

for (const [name, text] of [['one long word', WORD], ['a long link', `${LINK} ${NORMAL}`]]) {
  test(`every text of a session stays in its column with ${name}`, async ({ page }) => {
    await openSession(page, session(text), [
      step({ prompt: text, agent_name: text, skill: text, result: REPLY.replaceAll(WORD, text), questions: [question({ items: [{ label: text, text }], answers: [{ label: text, text }] })] }),
      step({ step_id: 'step-2', prompt: text, state: 'failed', reason: text, agent_message: text, result: null, files: [file('f1', text)], reply_files: [] }),
      step({ step_id: 'step-3', prompt: text, state: 'denied', reason: text, result: null }),
      step({ step_id: 'step-4', prompt: text, state: 'waiting_on_owner', result: null, questions: [question({ question_id: 'question-9', asked_by: 'system', outcome: 'pending', items: [{ label: null, text }] })] }),
    ])
    for (const width of WIDTHS) {
      await page.setViewportSize({ width, height: 900 })
      expect(await measure(page), `at ${width} px`).toEqual({ outside: [], pageOverflow: 0 })
      await page.getByRole('tab', { name: 'Files (1)' }).click()
      expect(await measure(page), `the files at ${width} px`).toEqual({ outside: [], pageOverflow: 0 })
      await page.getByRole('tab', { name: 'Session' }).click()
    }
  })
}

test('normal words stay whole, and code blocks and tables scroll inside themselves', async ({ page }) => {
  await openSession(page, session('Plan a trip', { state: 'completed', waiting_question: null }), [step({ prompt: NORMAL, result: REPLY })])
  for (const width of WIDTHS) {
    await page.setViewportSize({ width, height: 900 })
    const at = await page.evaluate(normal => {
      const scrolls = (element: Element) => element.scrollWidth > element.clientWidth
      const text = [...document.querySelectorAll('p')].find(p => p.textContent === normal)!.firstChild!
      const splitWords = [...normal.matchAll(/\S+/g)].filter(word => {
        const range = document.createRange()
        range.setStart(text, word.index)
        range.setEnd(text, word.index + word[0].length)
        return range.getClientRects().length > 1
      })
      return {
        code: scrolls(document.querySelector('ol pre code')!),
        table: scrolls(document.querySelector('ol table')!.parentElement!),
        splitWords: splitWords.map(String),
      }
    }, NORMAL)
    expect(at, `at ${width} px`).toEqual({ code: true, table: true, splitWords: [] })
  }
})

const AGENTS = ['Build Agent', 'Test Agent', 'Security Agent', 'Deploy Agent']

/** 40 finished messages to four agents, and one that a rule holds. */
function longSession() {
  const steps = Array.from({ length: 41 }, (_, index) => step({
    step_id: `step-${index}`, prompt: `Message ${index}`, agent_id: `agent-${index % 4}`, agent_name: AGENTS[index % 4],
    sent_at: new Date(Date.UTC(2026, 11, 23, 10, index)).toISOString(), finished_at: new Date(Date.UTC(2026, 11, 23, 10, index, 40)).toISOString(),
  }))
  Object.assign(steps[20], {
    state: 'waiting_on_owner', result: null, finished_at: null,
    questions: [question({ question_id: 'question-9', asked_by: 'system', outcome: 'pending', items: [{ label: null, text: 'Allow this call?' }] })],
  })
  return steps
}

test('the strip sticks under the top bar, and what is jumped to or focused stays clear of it', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 })
  await openSession(page, session('Release'), longSession())
  const strip = page.getByRole('searchbox', { name: 'Find in session' }).locator('xpath=../../..')
  const messages = page.getByRole('list', { name: 'Session record' }).locator('> li')

  await page.getByRole('button', { name: 'Review request' }).click()
  await expect(messages.nth(20)).toBeFocused()
  const bar = (await page.getByRole('banner').first().boundingBox())!
  const top = (await strip.boundingBox())!
  expect(top.y).toBeCloseTo(bar.y + bar.height, 0)
  const bottom = top.y + top.height
  const reached = (await messages.nth(20).boundingBox())!.y
  expect(reached).toBeGreaterThanOrEqual(bottom - 1)
  expect(reached).toBeLessThan(bottom + 40)

  // Backwards through the page: the browser scrolls up to each control.
  await page.getByRole('button', { name: 'Refuse' }).focus()
  await page.evaluate(() => window.scrollBy(0, 5_000))
  await page.getByRole('tab', { name: 'Session' }).focus()
  await page.keyboard.press('Shift+Tab')
  await expect(page.getByRole('button', { name: 'Approve' })).toBeFocused()
  await page.evaluate(() => window.scrollBy(0, 300))
  await page.keyboard.press('Shift+Tab')
  await expect(page.getByRole('button', { name: 'Refuse' })).toBeFocused()
  expect((await page.getByRole('button', { name: 'Refuse' }).boundingBox())!.y).toBeGreaterThanOrEqual(bottom - 1)

  // Already inside the window, but under the strip: here the browser does not scroll.
  await page.getByRole('button', { name: 'Approve' }).focus()
  await page.evaluate(by => window.scrollBy(0, by), (await page.getByRole('button', { name: 'Refuse' }).boundingBox())!.y - bottom + 60)
  await page.keyboard.press('Shift+Tab')
  await expect(page.getByRole('button', { name: 'Refuse' })).toBeFocused()
  expect((await page.getByRole('button', { name: 'Refuse' }).boundingBox())!.y).toBeGreaterThanOrEqual(bottom - 1)
})

test('wide code and tables that get the focus stay clear of the strip', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 })
  const steps = longSession()
  Object.assign(steps[10], { result: REPLY, reply_files: [file('f1', 'after.txt')] })
  await openSession(page, session('Release'), steps)
  const strip = page.getByRole('searchbox', { name: 'Find in session' }).locator('xpath=../../..')
  const list = page.getByRole('list', { name: 'Session record' })
  // Each with the stop after it.
  const wide = [
    [list.locator('table').locator('xpath=..'), list.getByRole('button', { name: /after\.txt/ })],
    [list.locator('pre code'), list.getByRole('button', { name: 'Copy', exact: true })],
  ]

  for (const [element, next] of wide) {
    await next.focus()
    // Inside the window, but with its top under the strip.
    const { y, height } = (await strip.boundingBox())!
    await element.evaluate((node, bottom) => window.scrollBy(0, node.getBoundingClientRect().top - bottom + 30), y + height)
    await page.keyboard.press('Shift+Tab')
    await expect(element).toBeFocused()
    expect((await element.boundingBox())!.y).toBeGreaterThanOrEqual(y + height - 1)
  }
})

test('coming back to the window does not scroll to the control that has the focus', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 })
  await openSession(page, session('Release'), longSession())
  await page.getByRole('button', { name: 'Refuse' }).focus()
  await page.keyboard.press('Tab')
  const approve = page.getByRole('button', { name: 'Approve' })
  await expect(approve).toBeFocused()
  await page.evaluate(() => window.scrollBy(0, 1_000))
  const before = await page.evaluate(() => window.scrollY)
  // What the browser sends again when its window becomes active.
  await approve.evaluate(node => node.dispatchEvent(new FocusEvent('focusin', { bubbles: true })))
  expect(await page.evaluate(() => window.scrollY)).toBe(before)
})

test('on a phone the strip scrolls away', async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 812 })
  await openSession(page, session('Release'), longSession())
  await page.getByRole('button', { name: 'Review request' }).click()
  await expect(page.getByRole('searchbox', { name: 'Find in session' })).not.toBeInViewport()
  await expect(page.getByRole('button', { name: 'Approve' })).toBeInViewport({ ratio: 1 })
})

test('a click on a block goes to its message', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 })
  await openSession(page, session('Release'), longSession())
  await page.locator('[data-block="step-30"]').click()
  await expect(page.getByRole('listitem', { name: /^Message 31, / })).toBeFocused()
  await expect(page.getByRole('listitem', { name: /^Message 31, / }).getByText('Message 30')).toBeInViewport()
})

test('a link to a message opens the page at it', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 })
  await openSession(page, session('Release'), longSession(), '?message=step-30')
  await expect(page.getByRole('listitem', { name: /^Message 31, / })).toBeFocused()
  const strip = (await page.getByRole('searchbox', { name: 'Find in session' }).locator('xpath=../../..').boundingBox())!
  const reached = (await page.getByRole('listitem', { name: /^Message 31, / }).boundingBox())!.y
  expect(reached).toBeGreaterThanOrEqual(strip.y + strip.height - 1)
  expect(reached).toBeLessThan(strip.y + strip.height + 40)
})
