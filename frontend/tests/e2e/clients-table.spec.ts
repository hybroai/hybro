import { expect, test, type Page } from '@playwright/test'

// Layout only, with mocked API answers: it needs no backend and no account.
const NAMES = ['Claude Code', 'A client with a very long name '.repeat(4).trim()]
const WIDTHS = Array.from({ length: (1440 - 360) / 8 + 1 }, (_, index) => 360 + index * 8)
// About a dozen letters.
const MIN_NAME_WIDTH = 100

async function openClients(page: Page) {
  const clients = NAMES.map((name, index) => ({
    client_id: `client-${index}`,
    name,
    has_token: true,
    token_last4: 'WxYz',
    created_at: '2026-12-23T22:48:00Z',
    last_used_at: '2026-12-23T22:58:00Z',
    last_used_via: 'mcp',
    revoked_at: null,
    managed: false,
  }))
  const answers: Record<string, unknown> = {
    'auth/status': { account_exists: true, owner: { user_id: 'owner', name: 'Owner', email: 'owner@example.com' } },
    clients: { clients },
    'clients/token-requirement': { required: true, started_off: false, updated_at: '2026-12-23T22:48:00Z' },
  }
  await page.route('**/api/v1/**', route => {
    const answer = answers[new URL(route.request().url()).pathname.split('/api/v1/')[1]]
    return answer ? route.fulfill({ json: answer }) : route.fulfill({ status: 404, json: { detail: 'Not mocked' } })
  })
  await page.goto('/connect/clients')
  await expect(page.getByRole('button', { name: `Actions for ${NAMES[0]}` })).toBeVisible()
}

/** What the table shows at the current window width. */
function measure(page: Page) {
  return page.getByRole('table', { name: 'Clients' }).evaluate(table => {
    const panel = table.parentElement!
    const box = panel.getBoundingClientRect()
    const rows = [...table.querySelectorAll('tbody tr')]
    return {
      panel: Math.round(box.width),
      name: Math.min(...rows.map(row => Math.round(row.querySelector('td span')!.getBoundingClientRect().width))),
      columns: [...table.querySelectorAll('thead th')].filter(cell => getComputedStyle(cell).display !== 'none').map(cell => cell.textContent),
      overflow: panel.scrollWidth - panel.clientWidth,
      actionsInside: rows.every(row => {
        const button = row.querySelector('button')!.getBoundingClientRect()
        return button.width > 0 && button.right <= box.right
      }),
      pageOverflow: document.documentElement.scrollWidth - window.innerWidth,
    }
  })
}

for (const sidebar of ['open', 'closed'] as const) {
  test(`the clients table shows every name with the sidebar ${sidebar}`, async ({ page }, testInfo) => {
    await page.setViewportSize({ width: 1440, height: 900 })
    await openClients(page)
    if (sidebar === 'closed') await page.getByRole('button', { name: 'Collapse sidebar', exact: true }).click()
    // The sidebar's width is animated; only the settled layout counts.
    await page.addStyleTag({ content: '*, *::before, *::after { transition: none !important; animation: none !important }' })

    const measured = []
    for (const width of WIDTHS) {
      await page.setViewportSize({ width, height: 900 })
      // Below 768 px the sidebar leaves the page and becomes a sheet; wait for that switch.
      await expect(page.locator('[data-slot="sidebar"][data-state]')).toHaveCount(width < 768 ? 0 : 1)
      measured.push({ width, ...await measure(page) })
    }
    await testInfo.attach('widths', { body: JSON.stringify(measured, null, 1), contentType: 'application/json' })

    const broken = measured.filter(at => at.name < MIN_NAME_WIDTH || at.overflow > 0 || at.pageOverflow > 0 || !at.actionsInside)
    expect(broken).toEqual([])
    // A wide window shows every column.
    expect(measured.at(-1)!.columns).toEqual(['Name', 'Token', 'Last used', 'Connects through', 'Created', 'Actions'])
  })
}
