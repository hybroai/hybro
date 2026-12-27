import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { http, HttpResponse } from 'msw'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { SystemPage } from '@/components/settings/system-page'
import { RESTART_POLL_MS } from '@/hooks/useInstanceSettings'
import type { SettingsView } from '@/lib/api/settings'
import { publicConfig } from '@/lib/config'
import { getApiUrl } from '@/lib/utils'
import { settingsView } from '../../../fixtures/instance-settings'
import { server } from '../../../setup/msw-server'
import { stubFetchWithoutSignal } from '../../../utils/fetch-without-signal'

vi.mock('next/navigation', () => ({ useSearchParams: () => new URLSearchParams(window.location.search) }))
vi.mock('@/components/settings/logs-tab', () => ({ LogsTab: () => <p>The log</p> }))

const HEALTH = `${publicConfig().api_base_url}/health`
const MCP = '/hybro-mcp'
const CHECKOUT = {
  restart: { available: false, state: 'idle' as const, error: null, updated_at: null },
  system: { ...settingsView().system, deployment: 'checkout' as const, port: null, listen: null, mcp_available: null },
}
let view: SettingsView
let restarts: number

// As the app sets it: no read on focus unless asked for.
const client = () => new QueryClient({ defaultOptions: { queries: { retry: false, refetchOnWindowFocus: false } } })

function open(queryClient = client()) {
  render(<QueryClientProvider client={queryClient}><SystemPage /></QueryClientProvider>)
}
const service = async (name: string) => (await screen.findByText(name)).parentElement
const states = async () => Promise.all(['Backend', 'MCP server', 'Database'].map(async name => (await service(name))?.lastElementChild?.textContent))

beforeEach(() => {
  view = settingsView()
  restarts = 0
  window.history.replaceState(null, '', '/settings/system')
  stubFetchWithoutSignal()
  server.use(
    http.get(getApiUrl('settings'), () => HttpResponse.json(view)),
    http.get(HEALTH, () => HttpResponse.json({ status: 'healthy' })),
    http.get(getApiUrl('auth/status'), () => HttpResponse.json({ account_exists: true, owner: null })),
    http.get(`*${MCP}`, () => HttpResponse.json({ service: 'hybro-mcp', status: 'ready' })),
    http.post(getApiUrl('settings/restart'), () => {
      restarts += 1
      view = { ...view, restart: { available: true, state: 'requested', error: null, updated_at: 1 } }
      return HttpResponse.json({ restart: view.restart }, { status: 202 })
    }),
  )
  // jsdom has a page address, but the stubbed fetch is Node's and needs a whole one.
  const withoutSignal = globalThis.fetch
  vi.stubGlobal('fetch', (input: string, init?: RequestInit) => withoutSignal(input.startsWith('/') ? `http://localhost${input}` : input, init))
})
afterEach(() => {
  cleanup()
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

describe('the services', () => {
  it('says that everything works when all three answer', async () => {
    open()
    expect(await screen.findByText('Everything is working')).toBeInTheDocument()
    expect(await states()).toEqual(['Ready', 'Ready', 'Ready'])
  })

  it('says that the backend works when it reports a problem of its own', async () => {
    server.use(http.get(HEALTH, () => HttpResponse.json({ status: 'unhealthy' }, { status: 503 })))
    open()
    expect(await screen.findByText('Everything is working')).toBeInTheDocument()
  })

  it.each([
    ['the backend is gone', () => http.get(HEALTH, () => HttpResponse.error()), 0],
    ['the proxy answers in its place', () => http.get(HEALTH, () => new HttpResponse('<h1>Bad gateway</h1>', { status: 502 })), 0],
    ['MCP does not run', () => http.get(`*${MCP}`, () => HttpResponse.json({ service: 'hybro-mcp', status: 'unavailable' })), 1],
    ['MCP does not take the sign-in', () => http.get(`*${MCP}`, () => HttpResponse.json({ service: 'hybro-mcp', status: 'unsupported_auth' })), 1],
    ['another program answers for MCP', () => http.get(`*${MCP}`, () => HttpResponse.json({ service: 'other', status: 'ready' })), 1],
    ['the web app cannot ask MCP', () => http.get(`*${MCP}`, () => new HttpResponse(null, { status: 500 })), 1],
    ['the database is gone', () => http.get(getApiUrl('auth/status'), () => HttpResponse.json({ detail: 'Down' }, { status: 503 })), 2],
  ])('says so when %s', async (_what, handler, at) => {
    server.use(handler())
    open()
    expect(await screen.findByText('Something is not working')).toBeInTheDocument()
    const expected = ['Ready', 'Ready', 'Ready']
    expected[at] = 'Not ready'
    await waitFor(async () => expect(await states()).toEqual(expected))
  })

  it('does not show an answer from an earlier visit', async () => {
    const queryClient = client()
    open(queryClient)
    expect(await screen.findByText('Everything is working')).toBeInTheDocument()
    cleanup()
    await new Promise(resolve => setTimeout(resolve, 5))
    server.use(http.get(`*${MCP}`, () => new Promise<never>(() => {})))
    open(queryClient)
    await waitFor(async () => expect(await states()).toEqual(['Ready', 'Checking', 'Ready']))
  })

  it('says so also when the settings cannot load, because the database is gone', async () => {
    const down = () => HttpResponse.json({ detail: 'Down' }, { status: 503 })
    server.use(http.get(getApiUrl('settings'), down), http.get(getApiUrl('auth/status'), down))
    open()
    expect(await screen.findByText('Settings could not be loaded')).toBeInTheDocument()
    expect(screen.getByText('Something is not working')).toBeInTheDocument()
    expect(await states()).toEqual(['Ready', 'Ready', 'Not ready'])
    expect(screen.queryByText('This Hybro')).not.toBeInTheDocument()
  })

  it('is not sure while a service has not answered', async () => {
    let release = () => {}
    server.use(http.get(getApiUrl('auth/status'), async () => {
      await new Promise<void>(resolve => { release = resolve })
      return HttpResponse.json({ account_exists: true, owner: null })
    }))
    open()
    await waitFor(async () => expect(await states()).toEqual(['Ready', 'Ready', 'Checking']))
    expect(screen.getByText('Checking…')).toBeInTheDocument()
    release()
    expect(await screen.findByText('Everything is working')).toBeInTheDocument()
  })

  it('asks again when the window gets the focus', async () => {
    open()
    expect(await screen.findByText('Everything is working')).toBeInTheDocument()
    server.use(
      http.get(HEALTH, () => HttpResponse.error()),
      http.get(`*${MCP}`, () => HttpResponse.json({ service: 'hybro-mcp', status: 'unavailable' })),
      http.get(getApiUrl('auth/status'), () => HttpResponse.json({ detail: 'Down' }, { status: 503 })),
    )
    window.dispatchEvent(new Event('visibilitychange'))
    expect(await screen.findByText('Something is not working')).toBeInTheDocument()
    await waitFor(async () => expect(await states()).toEqual(['Not ready', 'Not ready', 'Not ready']))
  })

  it('gives up on services that take longer than the limit', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    const answers = globalThis.fetch
    vi.stubGlobal('fetch', (input: string, init: RequestInit) => input === getApiUrl('settings') ? answers(input, init)
      : new Promise((_, reject) => { init.signal?.addEventListener('abort', () => reject(new DOMException('Stopped', 'AbortError'))) }))
    open()
    await waitFor(async () => expect(await states()).toEqual(['Checking', 'Checking', 'Checking']))
    await vi.advanceTimersByTimeAsync(6000)
    await waitFor(async () => expect(await states()).toEqual(['Not ready', 'Not ready', 'Not ready']))
  })

  it('stops the checks that still run when the page closes', async () => {
    const signals = new Map<string, AbortSignal>()
    const answers = globalThis.fetch
    vi.stubGlobal('fetch', (input: string, init: RequestInit) => {
      if (input === getApiUrl('settings')) return answers(input, init)
      signals.set(input, init.signal as AbortSignal)
      return new Promise(() => {})
    })
    open()
    await waitFor(() => expect([...signals.keys()].sort()).toEqual([MCP, HEALTH, getApiUrl('auth/status')].sort()))
    const stopped = () => [...signals.values()].map(signal => signal.aborted)
    expect(stopped()).toEqual([false, false, false])
    cleanup()
    expect(stopped()).toEqual([true, true, true])
  })

  it('does not count MCP in a checkout, where it is started apart', async () => {
    view = settingsView(CHECKOUT)
    server.use(http.get(`*${MCP}`, () => HttpResponse.json({ service: 'hybro-mcp', status: 'unavailable' })))
    open()
    expect(await screen.findByText('Everything is working')).toBeInTheDocument()
    await waitFor(async () => expect(await states()).toEqual(['Ready', 'Not ready', 'Ready']))
  })

  it('leaves the word to the restart note during a restart, and asks again after it', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    open()
    expect(await screen.findByText('Everything is working')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Restart' }))
    fireEvent.click(within(await screen.findByRole('alertdialog', { name: 'Restart Hybro?' })).getByRole('button', { name: 'Restart' }))
    await waitFor(async () => expect(await states()).toEqual(['Restarting', 'Restarting', 'Ready']))
    expect(screen.queryByText('Everything is working')).not.toBeInTheDocument()
    expect(screen.queryByText('Checking…')).not.toBeInTheDocument()
    expect(restarts).toBe(1)

    // The backend and MCP take their time, and MCP does not come back.
    let answer = () => {}
    const answered = new Promise<void>(resolve => { answer = resolve })
    server.use(
      http.get(HEALTH, async () => {
        await answered
        return HttpResponse.json({ status: 'healthy' })
      }),
      http.get(`*${MCP}`, async () => {
        await answered
        return HttpResponse.json({ service: 'hybro-mcp', status: 'unavailable' })
      }),
    )
    view = settingsView({ restart: { available: true, state: 'completed', error: null, updated_at: 2 } })
    await vi.advanceTimersByTimeAsync(RESTART_POLL_MS)
    await waitFor(async () => expect(await states()).toEqual(['Checking', 'Checking', 'Ready']))
    answer()
    expect(await screen.findByText('Something is not working')).toBeInTheDocument()
    await waitFor(async () => expect(await states()).toEqual(['Ready', 'Not ready', 'Ready']))
  })
})

describe('the rest of the page', () => {
  it('shows how this Hybro runs, without notices from the file', async () => {
    view = settingsView({ notices: [{ code: 'unlisted_fields', fields: ['backend.local_agent_discovery_excluded_ports'], message: 'These keys are set in config.json but cannot be edited on this page.' }] })
    open()
    expect(await screen.findByText('Version')).toBeInTheDocument()
    expect([...document.querySelectorAll('dt')].map(term => [term.textContent, term.nextSibling?.textContent])).toEqual([
      ['Version', 'Hybro 0.4.7'], ['Runs as', 'Docker image'], ['Port', '3100'], ['Reachable from', 'This computer only'],
      ['Sign-in', 'Owner account'], ['Configuration file', '~/.hybro/config.json'],
    ])
    expect(screen.queryByText(/excluded_ports/)).not.toBeInTheDocument()
  })

  it('asks before a restart, and Cancel does nothing', async () => {
    open()
    fireEvent.click(await screen.findByRole('button', { name: 'Restart' }))
    const question = await screen.findByRole('alertdialog', { name: 'Restart Hybro?' })
    expect(question).toHaveTextContent('Most agents keep working, but a message that an agent has only just received can fail.')
    fireEvent.click(within(question).getByRole('button', { name: 'Cancel' }))
    await waitFor(() => expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument())
    expect(restarts).toBe(0)
  })

  it('has no restart button in a source checkout', async () => {
    view = settingsView(CHECKOUT)
    open()
    expect(await screen.findByText('Source checkout')).toBeInTheDocument()
    expect(screen.queryByText('Port')).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Restart' })).not.toBeInTheDocument()
    expect(screen.getByText(/Restart it from the terminal you started it in/)).toBeInTheDocument()
  })

  it('opens the log from the address, and puts the tab there', async () => {
    window.history.replaceState(null, '', '/settings/system?tab=logs')
    open()
    expect(await screen.findByText('The log')).toBeInTheDocument()
    cleanup()
    window.history.replaceState(null, '', '/settings/system')
    open()
    fireEvent.mouseDown(await screen.findByRole('tab', { name: 'Logs' }), { button: 0 })
    expect(window.location.search).toBe('?tab=logs')
  })
})
