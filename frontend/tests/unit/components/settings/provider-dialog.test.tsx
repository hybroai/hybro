import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { HttpResponse, delay, http } from 'msw'
import { cleanup, fireEvent, screen, waitFor, within } from '@testing-library/react'
import { toast } from 'sonner'
import { CHATGPT, OPENAI_KEY, UNCONFIGURED, api, mockSetupApi, refuse, renderProviderPage, saves, settle } from './setup-api-mock'
import { setupStatusQueryKey } from '@/hooks/useSetupStatus'
import type { SetupStatus } from '@/lib/api/setup'
import { getApiUrl } from '@/lib/utils'
import { server } from '../../../setup/msw-server'

const KEY = 'sk-e2e-fixture'
const STORED = 'hybro.chatgpt-login'
const LONG = { timeout: 4000 }
const WAITING = /^Waiting for you to finish signing in on chatgpt\.com\./
const DEEPSEEK: SetupStatus = { ...OPENAI_KEY, provider: 'deepseek', text_model: 'deepseek-pro', image_model: null }

const dialog = () => within(screen.getByRole('dialog'))
const click = (name: string) => fireEvent.click(dialog().getByRole('button', { name }))
// A provider card reads "Anthropic API key" too.
const KEY_FIELD = { selector: 'input:not([type=radio]), select' }
const pick = (name: RegExp) => fireEvent.click(dialog().getByRole('radio', { name }))
const type = (label: string, value: string) => fireEvent.change(dialog().getByLabelText(label, KEY_FIELD), { target: { value } })
const closed = () => waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
const modelsReady = async () => {
  expect(await dialog().findByRole('heading', { name: 'Choose the models' }, LONG)).toBeInTheDocument()
  await waitFor(() => expect(dialog().getByLabelText('Text model')).toBeInTheDocument())
}

async function openWindow(status: SetupStatus, button = 'Change provider') {
  mockSetupApi(status)
  const view = renderProviderPage()
  fireEvent.click(await screen.findByRole('button', { name: button }))
  await screen.findByRole('dialog')
  return view
}

async function reopen(button = 'Change provider') {
  await closed()
  fireEvent.click(await screen.findByRole('button', { name: button }))
  await screen.findByRole('dialog')
}

/** From step 1 to step 2 with a key for DeepSeek. */
async function toDeepSeekModels() {
  pick(/^DeepSeek/)
  type('DeepSeek API key', KEY)
  click('Continue')
  await modelsReady()
}

async function signIn() {
  click('Sign in with ChatGPT')
  expect(await dialog().findByText(WAITING)).toBeInTheDocument()
}

beforeEach(() => { vi.spyOn(window, 'open').mockReturnValue(null) })

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  sessionStorage.clear()
})

describe('step 1', () => {
  it('starts at what is in use, and says that it stays', async () => {
    await openWindow(OPENAI_KEY)
    expect(dialog().getByRole('heading', { name: 'Change provider' })).toBeInTheDocument()
    expect(dialog().getByText('Step 1 of 2. OpenAI stays in use until you finish.')).toBeInTheDocument()
    expect(dialog().getByRole('radio', { name: /^OpenAI/ })).toBeChecked()
    expect(dialog().getByRole('radio', { name: /^API key/ })).toBeChecked()
    expect(dialog().getByLabelText('OpenAI API key', KEY_FIELD)).toHaveAttribute('type', 'password')
    expect(dialog().getByLabelText('OpenAI API key', KEY_FIELD)).toHaveAttribute('autocomplete', 'off')
    expect(dialog().getByText('Stored on this machine only, and never shown again.')).toBeInTheDocument()
    expect(dialog().getByRole('radio', { name: /^OpenAI/ })).toHaveFocus()
  })

  it('offers a ChatGPT account first when there is no provider', async () => {
    await openWindow(UNCONFIGURED, 'Connect a provider')
    expect(dialog().getByRole('heading', { name: 'Connect a provider' })).toBeInTheDocument()
    expect(dialog().getByText('Step 1 of 2. Next, you choose the models.')).toBeInTheDocument()
    expect(dialog().getByRole('radio', { name: /^ChatGPT account/ })).toBeChecked()
    expect(dialog().getByText('This opens chatgpt.com in a new tab. Come back here when you finish.')).toBeInTheDocument()
    pick(/^Anthropic/)
    expect(dialog().queryByRole('radiogroup', { name: 'How to connect' })).not.toBeInTheDocument()
    expect(dialog().getByLabelText('Anthropic API key', KEY_FIELD)).toBeInTheDocument()
  })

  it('asks for the key', async () => {
    await openWindow(OPENAI_KEY)
    click('Continue')
    expect(await dialog().findByText('Paste the key.')).toHaveAttribute('role', 'alert')
    expect(dialog().getByLabelText('OpenAI API key', KEY_FIELD)).toHaveAttribute('aria-invalid', 'true')
  })

  it('does not follow a new status while it is open', async () => {
    const { queryClient } = await openWindow(OPENAI_KEY)
    type('OpenAI API key', KEY)
    api.status = DEEPSEEK
    await queryClient.refetchQueries({ queryKey: setupStatusQueryKey })
    expect(await screen.findByText('DeepSeek', { selector: 'section b' })).toBeInTheDocument()

    expect(dialog().getByText('Step 1 of 2. OpenAI stays in use until you finish.')).toBeInTheDocument()
    expect(dialog().getByRole('radio', { name: /^OpenAI/ })).toBeChecked()
    expect(dialog().getByLabelText('OpenAI API key', KEY_FIELD)).toHaveValue(KEY)
    click('Continue')
    await modelsReady()
    expect(dialog().getByLabelText('Text model')).toHaveValue('gpt-6-luna')
    click('Use OpenAI')
    await waitFor(() => expect(saves()).toHaveLength(1))
    expect(saves()[0]!.body).toEqual({ provider: 'openai', api_key: KEY, text_model: 'gpt-6-luna', image_model: 'gpt-image-2.5-flare' })
  })
})

describe('step 2', () => {
  it('is the only place that saves', async () => {
    const success = vi.spyOn(toast, 'success')
    await openWindow(OPENAI_KEY)
    await toDeepSeekModels()
    expect(dialog().getByText('Step 2 of 2. You can change the models later.')).toBeInTheDocument()
    // Another provider starts at the recommended model.
    expect(dialog().getByLabelText('Text model')).toHaveValue('deepseek-flash')
    expect(dialog().getByText('Images need an OpenAI API key, so the Image Generator agent stays off.')).toBeInTheDocument()
    await settle()
    expect(api.writes).toEqual([])
    expect(api.status).toEqual(OPENAI_KEY)

    type('Text model', 'deepseek-pro')
    click('Use DeepSeek')
    await closed()
    expect(api.writes).toEqual([{ method: 'POST', path: 'api-key', body: { provider: 'deepseek', api_key: KEY, text_model: 'deepseek-pro', image_model: null } }])
    expect(success).toHaveBeenCalledWith('Hybro uses DeepSeek now.')
    expect(screen.getByText('DeepSeek')).toBeInTheDocument()
    await waitFor(() => expect(screen.getByRole('button', { name: 'Change provider' })).toHaveFocus())
  })

  it('keeps the models in use when provider and method stay the same', async () => {
    await openWindow({ ...OPENAI_KEY, image_model: null })
    type('OpenAI API key', KEY)
    click('Continue')
    await modelsReady()
    expect(dialog().getByLabelText('Text model')).toHaveValue('gpt-6-luna')
    expect(dialog().getByLabelText('Image model')).toHaveValue('')
  })

  it('moves the focus to its title', async () => {
    await openWindow(OPENAI_KEY)
    await toDeepSeekModels()
    expect(dialog().getByRole('heading', { name: 'Choose the models' })).toHaveFocus()
    click('Back')
    expect(dialog().getByRole('heading', { name: 'Change provider' })).toHaveFocus()
  })

  it('shows a wrong key here, and Back leads to it', async () => {
    await openWindow(OPENAI_KEY)
    await toDeepSeekModels()
    api.onSave = () => refuse(400, 'verification_failed', 'DeepSeek refused the API key.')
    click('Use DeepSeek')
    expect(await dialog().findByRole('alert')).toHaveTextContent('DeepSeek refused the API key.')
    await waitFor(() => expect(api.statusReads).toBeGreaterThan(1))
    click('Back')
    expect(dialog().getByLabelText('DeepSeek API key', KEY_FIELD)).toHaveValue(KEY)
    expect(dialog().queryByRole('alert')).not.toBeInTheDocument()
    expect(api.status).toEqual(OPENAI_KEY)
  })

  it('empties the key when another provider or method is chosen', async () => {
    await openWindow(OPENAI_KEY)
    await toDeepSeekModels()
    click('Back')
    pick(/^OpenAI/)
    pick(/^API key/)
    expect(dialog().getByLabelText('OpenAI API key', KEY_FIELD)).toHaveValue('')
    type('OpenAI API key', KEY)
    pick(/^ChatGPT account/)
    pick(/^API key/)
    expect(dialog().getByLabelText('OpenAI API key', KEY_FIELD)).toHaveValue('')
    click('Continue')
    expect(await dialog().findByText('Paste the key.')).toBeInTheDocument()
    expect(api.writes).toEqual([])
  })

  it('waits for the models before it can save', async () => {
    mockSetupApi(OPENAI_KEY)
    api.modelsFail = true
    renderProviderPage()
    fireEvent.click(await screen.findByRole('button', { name: 'Change provider' }))
    pick(/^DeepSeek/)
    type('DeepSeek API key', KEY)
    click('Continue')
    expect(await dialog().findByText("The models couldn't load.")).toBeInTheDocument()
    expect(dialog().getByRole('button', { name: 'Use DeepSeek' })).toBeDisabled()
    api.modelsFail = false
    click('Retry')
    await modelsReady()
    expect(dialog().getByRole('button', { name: 'Use DeepSeek' })).toBeEnabled()
  })

  it('cannot be closed while it saves', async () => {
    await openWindow(OPENAI_KEY)
    await toDeepSeekModels()
    let release = () => {}
    api.hold = new Promise(resolve => { release = resolve })
    click('Use DeepSeek')
    expect(await dialog().findByText('Saving…')).toHaveAttribute('role', 'status')
    for (const name of ['Close', 'Cancel', 'Back', 'Use DeepSeek']) click(name)
    fireEvent.keyDown(screen.getByRole('dialog'), { key: 'Escape' })
    expect(dialog().getByRole('heading', { name: 'Choose the models' })).toBeInTheDocument()
    release()
    await closed()
    expect(saves()).toHaveLength(1)
  })

  it('believes the status when the answer got lost', async () => {
    await openWindow(OPENAI_KEY)
    await toDeepSeekModels()
    api.onSave = () => {
      api.status = { ...DEEPSEEK, text_model: 'deepseek-flash' }
      return HttpResponse.error()
    }
    click('Use DeepSeek')
    await closed()
    expect(screen.getByText('DeepSeek')).toBeInTheDocument()
  })

  it('does not take the old state for a save that worked', async () => {
    // The same provider and models were in use before, so the status cannot tell.
    await openWindow(OPENAI_KEY)
    type('OpenAI API key', KEY)
    click('Continue')
    await modelsReady()
    api.onSave = () => refuse(400, 'verification_failed', 'OpenAI refused the API key.')
    click('Use OpenAI')
    expect(await dialog().findByRole('alert')).toHaveTextContent('OpenAI refused the API key.')
    api.onSave = () => HttpResponse.error()
    click('Use OpenAI')
    expect(await dialog().findByText(/^The request failed/)).toBeInTheDocument()
  })
})

describe('signing in with ChatGPT', () => {
  it('waits, then goes to step 2 and saves nothing by itself', async () => {
    await openWindow(UNCONFIGURED, 'Connect a provider')
    await signIn()
    expect(window.open).toHaveBeenCalledOnce()
    expect(dialog().getByText(WAITING).closest('[role=status]')).toBeInTheDocument()
    // For a tab that the browser blocked, or that was closed by accident.
    expect(dialog().getByRole('link', { name: /Open the sign-in page/ })).toHaveAttribute('href', 'https://auth.example.test/authorize?state=fixture')

    api.login = { ...api.login!, state: 'authenticated' }
    await modelsReady()
    await settle()
    expect(saves()).toEqual([])
    click('Use OpenAI')
    await closed()
    expect(saves()).toEqual([{ method: 'POST', path: 'oauth/models', body: { login_id: 'login-1', text_model: 'gpt-6.1-sol', image_model: null } }])
    expect(sessionStorage.getItem(STORED)).toBeNull()
  })

  it('sends the new tab to the sign-in page', async () => {
    const tab = { opener: window, location: { href: '' }, close: vi.fn() }
    vi.mocked(window.open).mockReturnValue(tab as unknown as Window)
    await openWindow(UNCONFIGURED, 'Connect a provider')
    await signIn()
    expect(tab.location.href).toBe('https://auth.example.test/authorize?state=fixture')
    expect(tab.opener).toBeNull()
  })

  it('goes on after it was closed, also after a reload', async () => {
    const first = await openWindow(CHATGPT, 'Sign in again')
    await signIn()
    click('Close')
    await closed()
    expect(api.writes).toEqual([{ method: 'POST', path: 'oauth/start', body: null }])
    const reads = api.loginReads
    await settle()
    expect(api.loginReads).toBe(reads)

    await reopen()
    expect(await dialog().findByText(WAITING)).toBeInTheDocument()
    expect(dialog().getByRole('link', { name: /Open the sign-in page/ })).toBeInTheDocument()

    first.unmount()
    renderProviderPage()
    fireEvent.click(await screen.findByRole('button', { name: 'Change provider' }))
    expect(await dialog().findByText(WAITING)).toBeInTheDocument()

    click('Close')
    api.login = { ...api.login!, state: 'authenticated' }
    await reopen()
    await modelsReady()
    expect(saves()).toEqual([])
  })

  it('says once that the sign-in cannot be read, not again at each try', async () => {
    sessionStorage.setItem(STORED, 'login-1')
    mockSetupApi(CHATGPT)
    let reads = 0
    server.use(http.get(getApiUrl('setup/oauth/:id'), async () => { reads += 1; await delay(100); return HttpResponse.error() }))
    renderProviderPage()
    fireEvent.click(await screen.findByRole('button', { name: 'Change provider' }))
    const alert = await dialog().findByRole('alert')
    expect(alert).toHaveTextContent('The request failed.')
    const before = reads
    const gone = vi.fn()
    const watch = new MutationObserver(() => { if (!alert.isConnected) gone() })
    watch.observe(document.body, { childList: true, subtree: true })
    await waitFor(() => expect(reads).toBeGreaterThan(before + 1), { timeout: 5000 })
    await settle()
    watch.disconnect()
    expect(gone).not.toHaveBeenCalled()
  }, 10_000)

  it('ends with Cancel', async () => {
    await openWindow(CHATGPT)
    await signIn()
    click('Cancel')
    await closed()
    await waitFor(() => expect(api.writes.at(-1)).toEqual({ method: 'DELETE', path: 'oauth/login-1', body: null }))
    expect(sessionStorage.getItem(STORED)).toBeNull()
    await reopen()
    expect(dialog().getByRole('button', { name: 'Sign in with ChatGPT' })).toBeInTheDocument()
  })

  it('does not ask to sign in twice after Back', async () => {
    await openWindow(CHATGPT)
    await signIn()
    api.login = { ...api.login!, state: 'authenticated' }
    await modelsReady()
    click('Back')
    click('Continue')
    await modelsReady()
    expect(api.writes).toHaveLength(1)
  })

  it.each([
    ['is gone', null, 'This sign-in is no longer there. Start again.'],
    ['failed', { state: 'failed' as const, error: 'OAuth authorization was denied.' }, 'OAuth authorization was denied.'],
    ['expired', { state: 'expired' as const, error: null }, 'The sign-in expired. Start again.'],
  ])('says so in step 1 when it %s, and then forgets it', async (_case, end, sentence) => {
    mockSetupApi(CHATGPT)
    api.login = end && { id: 'login-1', listener: false, ...end }
    sessionStorage.setItem(STORED, 'login-1')
    renderProviderPage()
    fireEvent.click(await screen.findByRole('button', { name: 'Change provider' }))
    expect(await dialog().findByText(sentence)).toHaveAttribute('role', 'alert')
    expect(dialog().getByRole('button', { name: 'Sign in with ChatGPT' })).toBeInTheDocument()
    expect(sessionStorage.getItem(STORED)).toBeNull()

    // The sentence belongs to the sign-in, not to a key.
    pick(/^API key/)
    expect(dialog().queryByText(sentence)).not.toBeInTheDocument()
    type('OpenAI API key', KEY)
    click('Continue')
    await modelsReady()
    click('Close')
    await reopen()
    expect(dialog().queryByRole('alert')).not.toBeInTheDocument()
  })

  it('goes back to step 1 when it runs out in step 2', async () => {
    await openWindow(CHATGPT)
    await signIn()
    api.login = { ...api.login!, state: 'authenticated' }
    await modelsReady()
    api.login = { ...api.login!, state: 'expired' }
    expect(await dialog().findByText('The sign-in expired. Start again.', undefined, LONG)).toBeInTheDocument()
    expect(dialog().getByRole('heading', { name: 'Change provider' })).toBeInTheDocument()
  }, 10_000)

  it('takes over a sign-in that another tab of the browser started', async () => {
    await openWindow(CHATGPT)
    api.login = { id: 'login-7', state: 'pending', listener: true, error: null }
    await signIn()
    expect(sessionStorage.getItem(STORED)).toBe('login-7')
  })

  it('closes the new tab again when the sign-in cannot start', async () => {
    const tab = { opener: window, location: { href: '' }, close: vi.fn() }
    vi.mocked(window.open).mockReturnValue(tab as unknown as Window)
    await openWindow(CHATGPT)
    vi.stubGlobal('fetch', () => Promise.reject(new TypeError('offline')))
    click('Sign in with ChatGPT')
    expect(await dialog().findByRole('alert')).toHaveTextContent('The request failed.')
    expect(tab.close).toHaveBeenCalled()
  })

  it('takes the address from the sign-in tab, open when Hybro could not listen for the answer', async () => {
    await openWindow(CHATGPT)
    await signIn()
    const details = () => dialog().getByText('The sign-in tab ended on an error page?').closest('details')
    expect(details()).not.toHaveAttribute('open')
    api.login = { ...api.login!, listener: false }
    await waitFor(() => expect(details()).toHaveAttribute('open'), LONG)
    type('Address from the sign-in tab', ' http://localhost:1455/auth/callback?code=fixture&state=fixture ')
    click('Finish sign-in')
    await modelsReady()
    expect(api.writes.at(-1)).toEqual({ method: 'POST', path: 'oauth/complete', body: { login_id: 'login-1', redirect_url: 'http://localhost:1455/auth/callback?code=fixture&state=fixture' } })
    expect(JSON.stringify(sessionStorage) + JSON.stringify(localStorage)).not.toContain('code=fixture')
  })

  it('is forgotten after a save of another provider too', async () => {
    await openWindow(CHATGPT)
    await signIn()
    api.login = { ...api.login!, state: 'authenticated' }
    await modelsReady()
    click('Back')
    await toDeepSeekModels()
    click('Use DeepSeek')
    await closed()
    expect(sessionStorage.getItem(STORED)).toBeNull()
  })
})

describe('Replace key', () => {
  it('is one step, and keeps the models in use', async () => {
    const success = vi.spyOn(toast, 'success')
    await openWindow(OPENAI_KEY, 'Replace key')
    expect(dialog().getByRole('heading', { name: 'Replace the OpenAI key' })).toBeInTheDocument()
    expect(dialog().queryByRole('radio')).not.toBeInTheDocument()
    expect(dialog().getByLabelText('OpenAI API key', KEY_FIELD)).toHaveFocus()
    click('Save key')
    expect(await dialog().findByText('Paste the key.')).toBeInTheDocument()
    type('OpenAI API key', ` ${KEY} `)
    click('Save key')
    await closed()
    expect(saves()).toEqual([{ method: 'POST', path: 'api-key', body: { provider: 'openai', api_key: KEY, text_model: 'gpt-6-luna', image_model: 'gpt-image-2.5-flare' } }])
    expect(success).toHaveBeenCalledWith('Key replaced.')
  })

  it('says it when the key is refused, although the status looks the same as before', async () => {
    await openWindow(OPENAI_KEY, 'Replace key')
    api.onSave = () => refuse(400, 'verification_failed', 'OpenAI refused the API key.')
    type('OpenAI API key', KEY)
    click('Save key')
    expect(await dialog().findByRole('alert')).toHaveTextContent('OpenAI refused the API key.')
    expect(dialog().getByLabelText('OpenAI API key', KEY_FIELD)).toHaveValue(KEY)
  })

  it('leaves a sign-in in progress alone when it is only closed', async () => {
    sessionStorage.setItem(STORED, 'login-1')
    await openWindow(OPENAI_KEY, 'Replace key')
    click('Cancel')
    await closed()
    await settle()
    expect(api.writes).toEqual([])
    expect(sessionStorage.getItem(STORED)).toBe('login-1')
  })
})

describe('the key', () => {
  it('is gone after closing, and never in a cache, the storage, the address or a log', async () => {
    const logs = (['log', 'info', 'warn', 'error', 'debug'] as const).map(level => vi.spyOn(console, level).mockImplementation(() => {}))
    const { queryClient } = await openWindow(OPENAI_KEY)
    await toDeepSeekModels()
    api.onSave = () => refuse(400, 'verification_failed', 'DeepSeek refused the API key.')
    click('Use DeepSeek')
    await dialog().findByRole('alert')

    const { recentLogs } = await import('@/lib/log')
    const kept = JSON.stringify([
      queryClient.getQueryCache().getAll().map(({ queryKey, state }) => [queryKey, state]),
      queryClient.getMutationCache().getAll().map(({ state }) => state),
      { ...sessionStorage }, { ...localStorage }, window.location.href, recentLogs(), logs.map(log => log.mock.calls),
    ])
    expect(kept).toContain('deepseek')
    expect(kept).not.toContain(KEY)
    expect(screen.getByRole('dialog').innerHTML).not.toContain(KEY)

    click('Close')
    await reopen()
    pick(/^DeepSeek/)
    expect(dialog().getByLabelText('DeepSeek API key', KEY_FIELD)).toHaveValue('')
  })
})

it('gives the focus back to the button that opened it', async () => {
  await openWindow(OPENAI_KEY, 'Replace key')
  click('Cancel')
  await waitFor(() => expect(screen.getByRole('button', { name: 'Replace key' })).toHaveFocus())
})
