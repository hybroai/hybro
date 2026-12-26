import { expect, test, type Page, type Route } from '@playwright/test'
import { mockApi } from './fixtures/mock-api'

// Every setup route is mocked in the browser; nothing reaches a backend or a
// model provider.
type Status = Record<string, unknown>

const UNCONFIGURED: Status = { state: 'unconfigured', image_size: '1024x1024', last_error: null }
const OPENAI_KEY: Status = { state: 'configured', provider: 'openai', auth: 'api_key', text_model: 'gpt-6.1-terra', image_model: 'gpt-image-2.5-flare', image_size: '1024x1024', last_error: null }

async function mockSetup(page: Page, initial: Status) {
  let status = initial
  let login: Status | null = null
  const posted: { path: string; url: string; body: unknown }[] = []
  const json = (route: Route, body: unknown, code = 200) => route.fulfill({ status: code, contentType: 'application/json', body: JSON.stringify(body) })

  await mockApi(page, {})
  await page.route('**/setup/**', async route => {
    const request = route.request()
    const url = new URL(request.url())
    const path = url.pathname.replace(/^.*\/setup\//, '')
    const body = request.postData() ? request.postDataJSON() : null
    if (request.method() !== 'GET') posted.push({ path, url: request.url(), body })

    if (path === 'status') return json(route, status)
    if (path === 'models') {
      const choice = `${url.searchParams.get('provider')}/${url.searchParams.get('auth')}`
      const models: Record<string, { text: string[]; image: string[] }> = {
        'openai/api_key': { text: ['gpt-6.1-terra', 'gpt-6-luna'], image: ['gpt-image-2.5-flare'] },
        'openai/oauth': { text: ['gpt-6.1-sol', 'gpt-6-astra'], image: [] },
        'deepseek/api_key': { text: ['deepseek-flash'], image: [] },
        'anthropic/api_key': { text: ['claude-haiku-4-5-20251001'], image: [] },
      }
      return json(route, models[choice])
    }
    if (path === 'api-key') {
      const request = body as { provider: string; text_model: string; image_model: string | null }
      status = { state: 'configured', provider: request.provider, auth: 'api_key', text_model: request.text_model, image_model: request.image_model, image_size: '1024x1024', last_error: null }
      return json(route, { changed: true, status })
    }
    if (path === 'oauth/start') {
      login = { login_id: 'login-1', state: 'pending', authorization_url: 'https://auth.example.test/oauth/authorize?state=fixture', listener: true, expires_at: 300 }
      return json(route, login)
    }
    if (path === 'oauth/complete') {
      login = { login_id: 'login-1', state: 'authenticated', authorization_url: null, listener: true, expires_at: 300 }
      return json(route, login)
    }
    if (path === 'oauth/login-1') {
      if (request.method() === 'DELETE') return route.fulfill({ status: 204 })
      return login ? json(route, login) : json(route, { detail: 'Unknown sign-in.', code: 'login_not_found' }, 404)
    }
    if (path === 'oauth/models') {
      const request = body as { text_model: string; image_model: string | null }
      login = null
      status = { state: 'configured', provider: 'openai', auth: 'oauth', text_model: request.text_model, image_model: request.image_model, image_size: '1024x1024', last_error: null }
      return json(route, { changed: true, status })
    }
    if (path === 'image-size') {
      const request = body as { image_size: string }
      status = { ...status, image_size: request.image_size }
      return json(route, { image_size: request.image_size, restart_required: true })
    }
    return json(route, { detail: 'Not mocked.', code: 'invalid_request' }, 404)
  })
  return { posted, status: () => status }
}

const noSidewaysScroll = (page: Page) => page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)

for (const viewport of [{ width: 1280, height: 800 }, { width: 390, height: 844 }]) {
  test(`OpenAI stays in use until the last button of the window at ${viewport.width}px`, async ({ page }) => {
    await page.setViewportSize(viewport)
    const { posted, status } = await mockSetup(page, OPENAI_KEY)
    await page.goto('/settings/model-provider')
    const main = page.getByRole('main')
    await expect(main.getByText('Connected with an API key')).toBeVisible()
    expect(await noSidewaysScroll(page)).toBe(true)

    await main.getByRole('button', { name: 'Change provider' }).click()
    const dialog = page.getByRole('dialog', { name: 'Change provider' })
    await expect(dialog.getByRole('radio', { name: /^OpenAI/ })).toBeFocused()
    await dialog.getByText('DeepSeek', { exact: true }).click()
    await dialog.getByLabel('DeepSeek API key').and(page.locator('[type=password]')).fill('sk-e2e-fixture')
    await page.keyboard.press('Enter')

    const models = page.getByRole('dialog', { name: 'Choose the models' })
    await expect(models.getByLabel('Text model')).toHaveValue('deepseek-flash')
    await expect(models.getByText('Images need an OpenAI API key')).toBeVisible()
    expect(posted).toEqual([])
    expect(status()).toEqual(OPENAI_KEY)

    await models.getByRole('button', { name: 'Use DeepSeek' }).click()
    await expect(page.getByText('Hybro uses DeepSeek now.')).toBeVisible()
    await expect(page.getByRole('dialog')).toHaveCount(0)
    await expect(main.locator('section b', { hasText: 'DeepSeek' })).toBeVisible()
    await expect(main.getByRole('button', { name: 'Change provider' })).toBeFocused()
    expect(posted).toHaveLength(1)
    expect(posted[0].body).toEqual({ provider: 'deepseek', api_key: 'sk-e2e-fixture', text_model: 'deepseek-flash', image_model: null })
    expect(posted[0].url).not.toContain('sk-e2e-fixture')
  })
}

test('a ChatGPT sign-in goes on after the window was closed and the page reloaded', async ({ page }) => {
  const { posted } = await mockSetup(page, UNCONFIGURED)
  await page.context().route('https://auth.example.test/**', route => route.fulfill({ body: 'sign in here' }))
  await page.goto('/settings/model-provider')
  const connect = page.getByRole('main').getByRole('button', { name: 'Connect a provider' })
  const dialog = page.getByRole('dialog')

  await connect.click()
  const tab = page.waitForEvent('popup')
  await dialog.getByRole('button', { name: 'Sign in with ChatGPT' }).click()
  await expect(await tab).toHaveURL(/^https:\/\/auth\.example\.test\/oauth\/authorize/)
  await expect(dialog.getByText('Waiting for you to finish signing in')).toBeVisible()

  await page.keyboard.press('Escape')
  await expect(dialog).toHaveCount(0)
  await page.reload()
  await connect.click()
  await expect(dialog.getByText('Waiting for you to finish signing in')).toBeVisible()
  await dialog.getByText('The sign-in tab ended on an error page?').click()
  await dialog.getByLabel('Address from the sign-in tab').fill('http://localhost:1455/auth/callback?code=fixture&state=fixture')
  await dialog.getByRole('button', { name: 'Finish sign-in' }).click()

  await expect(dialog.getByLabel('Text model')).toHaveValue('gpt-6.1-sol')
  expect(posted.map(({ path }) => path)).toEqual(['oauth/start', 'oauth/complete'])
  await dialog.getByRole('button', { name: 'Use OpenAI' }).click()
  await expect(page.getByText('Connected with a ChatGPT account')).toBeVisible()
  expect(posted.at(-1)!.body).toEqual({ login_id: 'login-1', text_model: 'gpt-6.1-sol', image_model: null })
})

test('the banner leads to the page, and goes away once a provider is connected', async ({ page }) => {
  await mockSetup(page, UNCONFIGURED)
  await page.goto('/')
  const banner = page.getByTestId('setup-banner')
  await expect(banner).toContainText('Connect a model provider')
  await banner.getByRole('link', { name: 'Set up provider' }).click()
  await expect(page).toHaveURL(/\/settings\/model-provider$/)
  await expect(page.getByRole('navigation', { name: 'Console' }).getByRole('link', { name: 'Model provider' })).toHaveAttribute('aria-current', 'page')

  await page.getByRole('main').getByRole('button', { name: 'Connect a provider' }).click()
  const dialog = page.getByRole('dialog')
  await dialog.getByText('Anthropic', { exact: true }).click()
  await dialog.getByLabel('Anthropic API key').and(page.locator('[type=password]')).fill('sk-e2e-fixture')
  await dialog.getByRole('button', { name: 'Continue' }).click()
  await dialog.getByRole('button', { name: 'Use Anthropic' }).click()
  await expect(page.getByText('Connected with an API key')).toBeVisible()

  await page.goto('/')
  await expect(page.getByRole('heading', { name: 'Overview' })).toBeVisible()
  await expect(banner).toHaveCount(0)
})

test('Room Chat keeps a permanent banner and a disabled composer while unconfigured', async ({ page }) => {
  await mockSetup(page, UNCONFIGURED)
  await page.goto('/chat')
  const banner = page.getByTestId('setup-banner')
  await expect(banner).toContainText('Connect a model provider')
  await expect(banner.getByRole('button', { name: 'Dismiss' })).toHaveCount(0)
  await expect(page.locator('[contenteditable="false"]').first()).toBeVisible()
  await banner.getByRole('link', { name: 'Set up provider' }).click()
  await expect(page).toHaveURL(/\/settings\/model-provider$/)
  await expect(page.getByRole('main')).toBeVisible()
})
