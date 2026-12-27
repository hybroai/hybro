import { vi } from 'vitest'
import { delay, http, HttpResponse } from 'msw'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render } from '@testing-library/react'
import { server } from '../../../setup/msw-server'
import { stubFetchWithoutSignal } from '../../../utils/fetch-without-signal'
import { ProviderPage } from '@/components/settings/provider-page'
import type { LoginState, SetupStatus } from '@/lib/api/setup'
import { getApiUrl } from '@/lib/utils'

// A stand-in for the setup API. Nothing reaches a backend or a model provider,
// and the only keys are texts such as `sk-e2e-fixture`.
export const UNCONFIGURED: SetupStatus = { state: 'unconfigured', image_size: '1024x1024', last_error: null }
export const OPENAI_KEY: SetupStatus = { state: 'configured', provider: 'openai', auth: 'api_key', text_model: 'gpt-6-luna', image_model: 'gpt-image-2.5-flare', image_size: '1024x1024', last_error: null }
export const CHATGPT: SetupStatus = { ...OPENAI_KEY, auth: 'oauth', text_model: 'gpt-6-astra', image_model: null }

const MODELS: Record<string, { text: string[]; image: string[] }> = {
  'openai/api_key': { text: ['gpt-6.1-terra', 'gpt-6-luna'], image: ['gpt-image-2.5-flare', 'gpt-image-2.5-sunburst'] },
  'openai/oauth': { text: ['gpt-6.1-sol', 'gpt-6-astra'], image: [] },
  'anthropic/api_key': { text: ['claude-haiku-4-5-20251001'], image: [] },
  'deepseek/api_key': { text: ['deepseek-flash', 'deepseek-pro'], image: [] },
}

export const refuse = (status: number, code: string, detail: string, extra = {}) => HttpResponse.json({ detail, code, ...extra }, { status })

interface Login { id: string; state: LoginState; listener: boolean; error: string | null }
type Refusal = () => Response | Promise<Response>

export const api = {
  status: UNCONFIGURED as SetupStatus,
  login: null as Login | null,
  /** Each request that can change something, in order. */
  writes: [] as { method: string; path: string; body: unknown }[],
  statusReads: 0,
  loginReads: 0,
  /** Answers the next saves in place of saving. */
  onSave: null as Refusal | null,
  /** Holds a save until it is resolved. */
  hold: null as Promise<void> | null,
  modelsFail: false,
}

const loginView = (login: Login) => ({
  login_id: login.id, state: login.state, listener: login.listener, expires_at: 0, error: login.error,
  authorization_url: login.state === 'pending' ? 'https://auth.example.test/authorize?state=fixture' : null,
})

export function mockSetupApi(status: SetupStatus) {
  Object.assign(api, { status, login: null, writes: [], statusReads: 0, loginReads: 0, onSave: null, hold: null, modelsFail: false })
  stubFetchWithoutSignal()
  const write = (path: string, answer: (body: Record<string, never>) => Response | Promise<Response>) => (
    async ({ request }: { request: Request }) => {
      const body = await request.json().catch(() => null)
      api.writes.push({ method: request.method, path, body })
      return answer(body)
    }
  )
  const save = (path: string, next: (body: Record<string, never>) => Partial<SetupStatus>, reply = (saved: SetupStatus): object => ({ changed: true, status: saved })) => (
    write(path, async body => {
      await api.hold
      if (api.onSave) return api.onSave()
      api.status = { ...api.status, last_error: null, ...next(body) }
      return HttpResponse.json(reply(api.status))
    })
  )
  const gone = () => refuse(404, 'login_not_found', 'Unknown sign-in.')
  server.use(
    http.get(getApiUrl('setup/status'), () => { api.statusReads += 1; return HttpResponse.json(api.status) }),
    http.get(getApiUrl('setup/models'), ({ request }) => {
      const query = new URL(request.url).searchParams
      return api.modelsFail ? refuse(503, 'setup_unavailable', 'Setup is unavailable.') : HttpResponse.json(MODELS[`${query.get('provider')}/${query.get('auth')}`])
    }),
    http.post(getApiUrl('setup/api-key'), save('api-key', ({ provider, text_model, image_model }) => ({ state: 'configured', provider, auth: 'api_key', text_model, image_model }))),
    http.post(getApiUrl('setup/oauth/start'), write('oauth/start', () => {
      if (api.login?.state === 'pending') return refuse(409, 'login_pending', 'A sign-in is already in progress; resume or cancel it.', { login_id: api.login.id })
      const login: Login = { id: 'login-1', state: 'pending', listener: true, error: null }
      api.login = login
      return HttpResponse.json(loginView(login))
    })),
    http.post(getApiUrl('setup/oauth/complete'), write('oauth/complete', () => {
      if (!api.login) return gone()
      const login: Login = { ...api.login, state: 'authenticated' }
      api.login = login
      return HttpResponse.json(loginView(login))
    })),
    http.post(getApiUrl('setup/oauth/models'), save('oauth/models', ({ login_id, text_model, image_model }) => {
      if (login_id) api.login = null
      return { state: 'configured', provider: 'openai', auth: 'oauth', text_model, image_model }
    })),
    http.get(getApiUrl('setup/oauth/:id'), ({ params }) => {
      api.loginReads += 1
      return api.login && api.login.id === params.id ? HttpResponse.json(loginView(api.login)) : gone()
    }),
    http.delete(getApiUrl('setup/oauth/:id'), ({ params }) => {
      api.writes.push({ method: 'DELETE', path: `oauth/${params.id}`, body: null })
      api.login = null
      return new HttpResponse(null, { status: 204 })
    }),
    http.put(getApiUrl('setup/image-size'), save('image-size', ({ image_size }) => ({ image_size }), saved => ({ image_size: saved.image_size, restart_required: true }))),
  )
}

/** The requests that put something into use. */
export const saves = () => api.writes.filter(({ path }) => ['api-key', 'oauth/models', 'image-size'].includes(path))

/** Lets answers that are on their way arrive. */
export const settle = () => delay(60)

export function renderProviderPage() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const invalidate = vi.spyOn(queryClient, 'invalidateQueries')
  return { ...render(<QueryClientProvider client={queryClient}><ProviderPage /></QueryClientProvider>), queryClient, invalidate }
}
