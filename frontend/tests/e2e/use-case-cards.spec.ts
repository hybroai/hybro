import { expect, test, type Page } from '@playwright/test'
import { mockApi, stopAnimations } from './fixtures/mock-api'

// Layout only, with mocked API answers: it needs no backend and no account.
const WIDTHS = [375, 768, 900, 1024, 1440]
const AGENTS = ['Weather Agent', 'Travel Planner Agent', 'Story Agent', 'Image Generator Agent'].map((name, index) => ({
  agent_id: `agent-${index}`, name, status: 'active', inactive_reason: null, source: 'bundled', skills: [],
}))

/** Each card: is the title inside it, and does the text end on a whole line, clear of the title above and the avatars below? */
function measure(page: Page) {
  return page.locator('button:has(p.line-clamp-2)').evaluateAll(cards => cards.map(card => {
    const text = card.querySelector('p')!
    const title = [...card.querySelectorAll('span')].find(span => span.textContent && span.nextElementSibling === null && span.previousElementSibling)!
    const box = text.getBoundingClientRect()
    const avatars = card.querySelector('img')!.getBoundingClientRect()
    const words = document.createRange()
    words.selectNodeContents(title)
    const lines = box.height / parseFloat(getComputedStyle(text).lineHeight)
    return {
      wholeTitle: words.getBoundingClientRect().right <= box.right,
      wholeLines: Math.abs(lines - Math.round(lines)) < 0.05 && [1, 2].includes(Math.round(lines)),
      clear: title.getBoundingClientRect().bottom <= box.top && box.bottom <= avatars.top,
      insideCard: avatars.bottom <= card.getBoundingClientRect().bottom - parseFloat(getComputedStyle(card).paddingBottom),
    }
  }))
}

for (const sidebar of ['open', 'closed'] as const) {
  test(`the use case cards show whole lines with the sidebar ${sidebar}`, async ({ page }) => {
    await mockApi(page, { 'agent/getAllAgents': { success: true, agents: AGENTS }, agentGroups: { success: true, groups: [] } })
    await page.setViewportSize({ width: 1440, height: 900 })
    await page.goto('/chat')
    await expect(page.getByText('Travel Planner', { exact: true })).toBeVisible()
    if (sidebar === 'closed') await page.getByRole('button', { name: 'Collapse sidebar', exact: true }).click()
    await stopAnimations(page)
    for (const width of WIDTHS) {
      await page.setViewportSize({ width, height: 900 })
      // Below 768 px the sidebar leaves the page and becomes a sheet; wait for that switch.
      await expect(page.locator('[data-slot="sidebar"][data-state]')).toHaveCount(width < 768 ? 0 : 1)
      const whole = { wholeTitle: true, wholeLines: true, clear: true, insideCard: true }
      expect(await measure(page), `at ${width} px`).toEqual([whole, whole])
    }
  })
}
