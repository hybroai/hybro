import { expect, test } from '@playwright/test'
import { mockApi } from './fixtures/mock-api'

for (const viewport of [{ width: 1280, height: 800 }, { width: 390, height: 844 }]) {
  test(`Connect stays readable and copyable at ${viewport.width}px`, async ({ page, context }, testInfo) => {
    await context.grantPermissions(['clipboard-read', 'clipboard-write'])
    await page.setViewportSize(viewport)
    await mockApi(page, {})
    await page.goto('/connect')
    const { origin } = new URL(page.url())
    const copied = () => page.evaluate(() => navigator.clipboard.readText())
    const copy = async (name: string) => {
      await page.getByRole('button', { name: `Copy ${name}` }).click()
      await expect(page.getByText(`${name[0].toUpperCase()}${name.slice(1)} copied`, { exact: true })).toBeAttached()
      return copied()
    }
    const open = async (name: string) => {
      await page.getByRole('tab', { name }).click()
      await expect(page.getByRole('tab', { name })).toHaveAttribute('aria-selected', 'true')
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)
      // A long line wraps in its box.
      expect(await page.locator('pre').evaluateAll(boxes => boxes.every(box => box.scrollWidth <= box.clientWidth))).toBe(true)
    }

    await expect(page.getByRole('heading', { level: 1, name: 'Connect' })).toBeVisible()
    await expect(page.getByRole('tab', { name: 'Claude Code' })).toHaveAttribute('aria-selected', 'true')
    expect(await copy('address')).toBe(`${origin}/mcp`)
    expect(await copy('Claude Code setup')).toBe(`claude mcp add --transport http hybro ${origin}/mcp --header 'Authorization: Bearer <client token>'`)
    for (const name of ['Cursor', 'Codex', 'VS Code']) {
      await open(name)
      expect(await copy(`${name} setup`)).toContain('Bearer <client token>')
    }
    await open('Other')
    expect(JSON.parse(await copy('Other setup'))).toEqual({
      mcpServers: { hybro: { type: 'http', url: `${origin}/mcp`, headers: { Authorization: 'Bearer <client token>' } } },
    })
    await expect(page.getByRole('heading', { name: 'What the assistant can do' })).toBeVisible()
    await page.screenshot({ path: testInfo.outputPath(`mcp-${viewport.width}.png`), fullPage: true })

    await open('HTTP API')
    await expect(page).toHaveURL(/\/connect\?with=http$/)
    const request = await copy('Find an agent')
    expect(request).toContain('/agents/search')
    // Only the placeholder, never a real token.
    expect(request).toContain("--header 'Authorization: Bearer <client token>'")
    expect(request).not.toMatch(/hybro_client_|access_token|group_id/i)
    // On a phone the row of tabs is longer than the window.
    await page.reload()
    await expect(page.getByRole('tab', { name: 'HTTP API' })).toBeInViewport({ ratio: 1 })
    await page.screenshot({ path: testInfo.outputPath(`api-${viewport.width}.png`), fullPage: true })
  })
}
