import { afterEach, describe, expect, it, vi } from 'vitest'
import { http, HttpResponse } from 'msw'
import { cleanup, fireEvent, screen, waitFor } from '@testing-library/react'
import { toast } from 'sonner'
import { server } from '../../../setup/msw-server'
import { CHATGPT, OPENAI_KEY, UNCONFIGURED, api, mockSetupApi, refuse, renderProviderPage, saves } from './setup-api-mock'
import { AGENT_CATALOG_KEY } from '@/hooks/room/useAgentCatalog'
import { instanceSettingsQueryKey } from '@/hooks/useInstanceSettings'
import type { SetupStatus } from '@/lib/api/setup'
import { getApiUrl } from '@/lib/utils'

const NO_IMAGES = 'Images need an OpenAI API key, so the Image Generator agent is off.'
const names = () => screen.getAllByRole('button').map(button => button.textContent)

function open(status: SetupStatus) {
  mockSetupApi(status)
  return renderProviderPage()
}

function choose(label: string, value: string) {
  fireEvent.change(screen.getByLabelText(label), { target: { value } })
}

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  sessionStorage.clear()
})

describe('what is in use', () => {
  it('says that there is no provider yet, without a second notice', async () => {
    open(UNCONFIGURED)
    expect(screen.getByText('Loading…')).toBeInTheDocument()
    expect(await screen.findByRole('heading', { name: 'No provider yet' })).toBeInTheDocument()
    expect(screen.getByText('Chat and most agents that come with Hybro wait for one. Your own agents work without one.')).toBeInTheDocument()
    expect(names()).toEqual(['Connect a provider'])
    expect(screen.queryByTestId('setup-banner')).not.toBeInTheDocument()
  })

  it('shows a ChatGPT account, and why there are no images', async () => {
    open(CHATGPT)
    expect(await screen.findByText('Connected with a ChatGPT account')).toBeInTheDocument()
    expect(screen.getByText('OpenAI')).toBeInTheDocument()
    expect(names()).toEqual(['Sign in again', 'Change provider'])
    await waitFor(() => expect(screen.getAllByRole('option').map(option => option.textContent)).toEqual(['gpt-6.1-sol', 'gpt-6-astra']))
    expect(screen.getByLabelText('Text model')).toHaveValue('gpt-6-astra')
    expect(screen.getByText(NO_IMAGES)).toBeInTheDocument()
    expect(screen.queryByLabelText('Image size')).not.toBeInTheDocument()
  })

  it('shows an API key, with the image model and size', async () => {
    open(OPENAI_KEY)
    expect(await screen.findByText('Connected with an API key')).toBeInTheDocument()
    expect(names()).toEqual(['Replace key', 'Change provider'])
    expect(screen.getByLabelText('Image model')).toHaveValue('gpt-image-2.5-flare')
    expect(screen.getByLabelText('Image size')).toHaveValue('1024x1024')
    expect(screen.queryByText(NO_IMAGES)).not.toBeInTheDocument()
  })

  it.each([
    ['an expired sign-in', { ...CHATGPT, last_error: 'oauth_refresh_failed' }, 'Sign-in expired', 'ChatGPT sign-in expired', 'Sign in again'],
    ['a key that does not fit', { ...OPENAI_KEY, state: 'credential_invalid' as const }, 'Key needed', 'Model provider needs attention', 'Replace key'],
  ])('says what is wrong with %s', async (_case, status, word, title, button) => {
    open(status)
    expect(await screen.findByText(word)).toBeInTheDocument()
    expect(screen.queryByText(/^Connected/)).not.toBeInTheDocument()
    expect(screen.getByTestId('setup-banner')).toHaveTextContent(title)
    // The notice stands on the page that its link would open.
    expect(screen.queryByRole('link')).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: button })).toHaveClass('bg-brand-soft')
  })

  it('says why it could not load, and tries again', async () => {
    mockSetupApi(CHATGPT)
    server.use(http.get(getApiUrl('setup/status'), () => refuse(503, 'setup_unavailable', 'Setup is unavailable.'), { once: true }))
    renderProviderPage()
    expect(await screen.findByRole('alert')).toHaveTextContent('Setup is unavailable.')
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }))
    expect(await screen.findByText('OpenAI')).toBeInTheDocument()
  })

  it('keeps the model in use when the list of models does not load, and offers to load it again', async () => {
    mockSetupApi(CHATGPT)
    api.modelsFail = true
    renderProviderPage()
    expect(await screen.findByText("The models couldn't load.")).toBeInTheDocument()
    expect(screen.getByLabelText('Text model')).toHaveValue('gpt-6-astra')
    api.modelsFail = false
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }))
    expect(await screen.findByRole('option', { name: 'gpt-6.1-sol' })).toBeInTheDocument()
  })
})

describe('the models', () => {
  it('saves a text model at once with the saved key, and reads what depends on it again', async () => {
    const success = vi.spyOn(toast, 'success')
    const { invalidate } = open(OPENAI_KEY)
    await screen.findByRole('option', { name: 'gpt-6.1-terra' })
    let release = () => {}
    api.hold = new Promise(resolve => { release = resolve })
    choose('Text model', 'gpt-6.1-terra')

    expect(await screen.findByText('Saving…')).toHaveAttribute('role', 'status')
    expect(screen.getByLabelText('Text model')).toHaveValue('gpt-6.1-terra')
    for (const label of ['Text model', 'Image model', 'Image size']) expect(screen.getByLabelText(label)).toHaveAttribute('aria-disabled', 'true')
    // Nothing else is saved meanwhile, and the selects keep the focus because they are not disabled.
    choose('Image model', '')
    expect(screen.getByLabelText('Image model')).toBeEnabled()
    expect(screen.getByLabelText('Image model')).toHaveValue('gpt-image-2.5-flare')

    release()
    await waitFor(() => expect(success).toHaveBeenCalledWith('Saved. It applies right away.'))
    expect(saves()).toEqual([{ method: 'POST', path: 'api-key', body: { provider: 'openai', api_key: null, text_model: 'gpt-6.1-terra', image_model: 'gpt-image-2.5-flare' } }])
    expect(screen.getByLabelText('Text model')).toHaveValue('gpt-6.1-terra')
    expect(screen.getByLabelText('Text model')).not.toHaveAttribute('aria-disabled')
    expect(invalidate).toHaveBeenCalledWith({ queryKey: AGENT_CATALOG_KEY })
    expect(invalidate).toHaveBeenCalledWith({ queryKey: instanceSettingsQueryKey })
  })

  it('switches the image model off', async () => {
    open(OPENAI_KEY)
    await screen.findByRole('option', { name: 'None' })
    choose('Image model', '')
    await waitFor(() => expect(saves()).toHaveLength(1))
    expect(saves()[0]!.body).toMatchObject({ api_key: null, image_model: null })
  })

  it('saves a model of a ChatGPT account with the saved sign-in, and leaves a sign-in in progress alone', async () => {
    sessionStorage.setItem('hybro.chatgpt-login', 'login-9')
    open(CHATGPT)
    await screen.findByRole('option', { name: 'gpt-6.1-sol' })
    choose('Text model', 'gpt-6.1-sol')
    await waitFor(() => expect(saves()).toEqual([{ method: 'POST', path: 'oauth/models', body: { login_id: null, text_model: 'gpt-6.1-sol', image_model: null } }]))
    expect(sessionStorage.getItem('hybro.chatgpt-login')).toBe('login-9')
  })

  it('puts the old value back when the save is refused, and says why below it', async () => {
    open(CHATGPT)
    await screen.findByRole('option', { name: 'gpt-6.1-sol' })
    api.onSave = () => refuse(409, 'login_required', 'Sign in with ChatGPT to save these models.')
    choose('Text model', 'gpt-6.1-sol')
    expect(await screen.findByRole('alert')).toHaveTextContent('Sign in with ChatGPT to save these models.')
    expect(screen.getByLabelText('Text model')).toHaveValue('gpt-6-astra')
    expect(screen.getByLabelText('Text model')).toHaveAccessibleDescription('Sign in with ChatGPT to save these models.')
    expect(screen.getByRole('button', { name: 'Sign in again' })).toBeInTheDocument()
  })

  it('forgets a refusal once the window solved it', async () => {
    open(OPENAI_KEY)
    await screen.findByRole('option', { name: 'gpt-6.1-terra' })
    api.onSave = () => refuse(409, 'key_required', 'Enter an API key to save these models.')
    choose('Text model', 'gpt-6.1-terra')
    await screen.findByText('Enter an API key to save these models.')
    api.onSave = null
    fireEvent.click(screen.getByRole('button', { name: 'Replace key' }))
    fireEvent.change(await screen.findByLabelText('OpenAI API key'), { target: { value: 'sk-e2e-fixture' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save key' }))
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    expect(screen.queryByText('Enter an API key to save these models.')).not.toBeInTheDocument()
  })

  it('believes the status when the answer to a save got lost', async () => {
    const success = vi.spyOn(toast, 'success')
    open(CHATGPT)
    await screen.findByRole('option', { name: 'gpt-6.1-sol' })
    api.onSave = () => {
      api.status = { ...CHATGPT, text_model: 'gpt-6.1-sol' }
      return HttpResponse.error()
    }
    choose('Text model', 'gpt-6.1-sol')
    await waitFor(() => expect(success).toHaveBeenCalledWith('Saved. It applies right away.'))
    expect(screen.getByLabelText('Text model')).toHaveValue('gpt-6.1-sol')
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  })

  it('saves the image size, which waits for a restart', async () => {
    const success = vi.spyOn(toast, 'success')
    open(OPENAI_KEY)
    await screen.findByLabelText('Image size')
    choose('Image size', 'auto')
    await waitFor(() => expect(success).toHaveBeenCalledWith('Saved. Restart Hybro to use it.'))
    expect(saves()).toEqual([{ method: 'PUT', path: 'image-size', body: { image_size: 'auto' } }])
    expect(screen.getByLabelText('Image size')).toHaveValue('auto')
  })
})
