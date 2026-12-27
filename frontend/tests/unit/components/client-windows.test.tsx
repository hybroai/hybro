import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { http, HttpResponse } from 'msw'
import { onlineManager, QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { server } from '../../setup/msw-server'
import { stubFetchWithoutSignal } from '../../utils/fetch-without-signal'
import { CI, OLD, ROTATED, serveClients, TOKEN } from '../../utils/serve-clients'
import { getApiUrl } from '@/lib/utils'

vi.mock('next/navigation', () => ({
  useSearchParams: () => new URLSearchParams(),
  usePathname: () => '/clients/client_ci',
  useRouter: () => ({ replace: vi.fn() }),
}))
vi.mock('next/link', () => ({
  default: ({ children, href, prefetch: _prefetch, ...props }: React.ComponentProps<'a'> & { prefetch?: boolean }) => <a href={String(href)} {...props}>{children}</a>,
}))
vi.mock('@/lib/config', () => ({ publicConfig: () => ({ api_base_url: 'https://hybro.example', api_prefix: '/api/v1' }) }))
vi.mock('@/lib/auth', async original => ({ ...await original<typeof import('@/lib/auth')>(), useUser: () => ({ user: { id: 'owner' }, isLoaded: true, isSignedIn: true }) }))
vi.mock('@/hooks/useDirectory', () => ({ useDirectory: () => ({ directory: [], agentsLoading: false, agentsError: null }) }))
vi.mock('@/hooks/useSessionUsage', () => ({ useSessionUsage: () => ({ data: { clients: [] }, isError: false }) }))
vi.mock('@/hooks/useSessions', () => ({ useSessionList: () => ({ sessions: [], total: 0, data: {}, isPending: false, isError: false }) }))
const plainHttp = vi.hoisted(() => ({ on: false }))
vi.mock('@/lib/plain-http', () => ({ isPlainHttpFromAnotherMachine: () => plainHttp.on }))
vi.mock('sonner', () => ({ toast: { success: vi.fn(), error: vi.fn() } }))

import { toast } from 'sonner'
import { ClientPage } from '@/components/clients/client-page'
import { ClientsPage } from '@/components/clients/clients-page'

let client: QueryClient
let state: ReturnType<typeof serveClients>
let user: ReturnType<typeof userEvent.setup>
let logged: ReturnType<typeof vi.spyOn>[]

const show = (page: React.ReactElement) => render(<QueryClientProvider client={client}>{page}</QueryClientProvider>)
const hidden = (token: string) => `hybro_client_${'•'.repeat(18)}${token.slice(-4)}`
const button = (name: string) => within(shown()).getByRole('button', { name })
/** The one open window, a question or not. */
function shown(): HTMLElement {
  const windows = document.querySelectorAll<HTMLElement>('[role=dialog], [role=alertdialog]')
  expect(windows).toHaveLength(1)
  return windows[0]
}
const gone = () => waitFor(() => expect(document.querySelector('[role=dialog], [role=alertdialog]')).toBeNull())

/** An answer that comes when the test says so. */
function later() {
  let answer = () => {}
  const wait = new Promise<void>(resolve => { answer = () => resolve() })
  return { wait, answer }
}

beforeEach(() => {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  user = userEvent.setup()
  state = serveClients([CI, OLD])
  plainHttp.on = false
  window.localStorage.clear()
  window.sessionStorage.clear()
  logged = (['log', 'info', 'warn', 'error', 'debug'] as const).map(name => vi.spyOn(console, name).mockImplementation(() => {}) as never)
  stubFetchWithoutSignal()
})
afterEach(() => {
  cleanup()
  onlineManager.setOnline(true)
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

async function openCreate(name = 'Nightly tests') {
  show(<ClientsPage />)
  await user.click(screen.getByRole('button', { name: 'Create client' }))
  await user.type(within(shown()).getByLabelText('Name'), name)
}
async function create() {
  await openCreate()
  await user.click(button('Create client'))
  await within(shown()).findByRole('button', { name: 'Copy token' })
}
async function choose(action: string) {
  show(<ClientPage clientId="client_ci" />)
  await user.click(await screen.findByRole('button', { name: 'Actions for CI bot' }))
  expect(screen.getByRole('menu', { name: 'Actions for CI bot' })).toBeInTheDocument()
  await user.click(await screen.findByRole('menuitem', { name: action }))
  return waitFor(shown)
}

/** Every place a token could stay in. */
const traces = () => JSON.stringify([
  document.documentElement.outerHTML,
  window.location.href,
  { ...window.localStorage },
  { ...window.sessionStorage },
  logged.map(spy => spy.mock.calls),
  client.getMutationCache().getAll().map(mutation => mutation.state),
  client.getQueryCache().getAll().map(query => query.state),
])

describe('creating a client', () => {
  it('goes from the name to the token in two steps', async () => {
    await openCreate()
    expect(shown()).toHaveAccessibleName('Create client')
    expect(shown()).toHaveTextContent('You will see this name on its sessions.')
    expect(shown()).toHaveTextContent('Step 1 of 2. Next, you get its token and the setup for your program.')
    await user.keyboard('{Enter}')
    await waitFor(() => expect(shown()).toHaveAccessibleName('Connect Nightly tests'))
    expect(shown()).toHaveTextContent('Step 2 of 2. This is the only time you see the token of Nightly tests.')
    expect(button('Copy token')).toHaveFocus()
    expect(within(shown()).getByRole('tab', { selected: true })).toHaveTextContent('Claude Code')
    expect(shown()).not.toHaveTextContent('Replace <client token>')
    expect(state.seen).toContain('POST clients Nightly tests')
    // The list has it while the window is open.
    await waitFor(() => expect(document.querySelector('table')).toHaveTextContent('Nightly tests'))
  })

  it('keeps the real token out of the page until it is shown, in the row and in every setup', async () => {
    await create()
    expect(shown()).toHaveTextContent(hidden(TOKEN))
    expect(shown()).toHaveTextContent(`Token, hidden, ends in ${TOKEN.slice(-4)}`)
    for (const tab of within(shown()).getAllByRole('tab')) {
      await user.click(tab)
      expect(shown().querySelector('pre')).toHaveTextContent(`Bearer ${hidden(TOKEN)}`)
      expect(document.documentElement.outerHTML).not.toContain(TOKEN)
    }
    await user.click(button('Show token'))
    expect(within(shown()).getByText(TOKEN)).toBeInTheDocument()
    expect(shown().querySelector('pre')).toHaveTextContent(TOKEN)
    await user.click(button('Hide token'))
    expect(document.documentElement.outerHTML).not.toContain(TOKEN)
  })

  it('copies the real token and the real setup while they are hidden', async () => {
    await create()
    const writeText = vi.spyOn(navigator.clipboard, 'writeText')
    await user.click(button('Copy token'))
    expect(writeText).toHaveBeenLastCalledWith(TOKEN)
    expect(await within(shown()).findByText('Token copied')).toHaveAttribute('role', 'status')
    await user.click(button('Copy Claude Code setup'))
    expect(writeText).toHaveBeenLastCalledWith(expect.stringContaining(`--header 'Authorization: Bearer ${TOKEN}'`))
    await user.click(within(shown()).getByRole('tab', { name: 'HTTP API' }))
    await user.click(button('Copy Send a message'))
    expect(writeText).toHaveBeenLastCalledWith(expect.stringContaining(`Authorization: Bearer ${TOKEN}`))
    expect(document.documentElement.outerHTML).not.toContain(TOKEN)
  })

  it.each([['Copy token', () => TOKEN], ['Copy Claude Code setup', () => shown().querySelector('pre')!.textContent!]])(
    'shows and selects the real text when "%s" cannot copy', async (name, expected) => {
      await create()
      vi.spyOn(navigator.clipboard, 'writeText').mockRejectedValue(new Error('Denied'))
      await user.click(button(name))
      expect(await within(shown()).findByRole('alert')).toHaveTextContent("Couldn't copy. The text is selected, so you can copy it yourself.")
      expect(window.getSelection()!.toString()).toBe(expected())
      expect(window.getSelection()!.toString()).toContain(TOKEN)
      // Hidden again, there is nothing to copy by hand.
      await user.click(button('Hide token'))
      expect(within(shown()).queryByRole('alert')).toBeNull()
    },
  )

  it('shows nothing when the text is gone before the copy fails', async () => {
    await create()
    let fail = () => {}
    vi.spyOn(navigator.clipboard, 'writeText').mockImplementation(() => new Promise((_, reject) => { fail = () => reject(new Error('Denied')) }))
    await user.click(button('Copy Claude Code setup'))
    await user.click(within(shown()).getByRole('tab', { name: 'Cursor' }))
    await act(async () => fail())
    expect(document.documentElement.outerHTML).not.toContain(TOKEN)
  })

  it('leaves no trace of the token after it closes', async () => {
    await create()
    await user.click(button('Show token'))
    expect(traces()).toContain(TOKEN)
    await user.click(button('Done'))
    await gone()
    await waitFor(() => expect(traces()).not.toContain(TOKEN))
    // The next one starts empty.
    await user.click(screen.getByRole('button', { name: 'Create client' }))
    expect(within(shown()).getByLabelText('Name')).toHaveValue('')
  })

  it.each(['Done', 'Close', 'Escape'])('closes with %s, and not with a click beside it', async way => {
    await create()
    await user.click(document.querySelector('[data-slot=dialog-overlay]')!)
    expect(shown()).toHaveAccessibleName('Connect Nightly tests')
    if (way === 'Escape') await user.keyboard('{Escape}')
    else await user.click(button(way))
    await gone()
    await waitFor(() => expect(screen.getByRole('button', { name: 'Create client' })).toHaveFocus())
  })

  it('cannot be closed while the request runs, so its token is never lost', async () => {
    const { wait, answer } = later()
    server.use(http.post(getApiUrl('clients'), async () => {
      await wait
      return HttpResponse.json({ ...CI, client_id: 'client_new', name: 'Nightly tests', token: TOKEN }, { status: 201 })
    }))
    await openCreate()
    await user.click(button('Create client'))
    await user.keyboard('{Escape}')
    await user.click(button('Cancel'))
    await user.click(button('Close'))
    await user.click(document.querySelector('[data-slot=dialog-overlay]')!)
    expect(shown()).toHaveAccessibleName('Create client')
    answer()
    expect(await within(shown()).findByRole('button', { name: 'Copy token' })).toBeInTheDocument()
  })

  it('keeps the token when the list fails to load after it', async () => {
    await openCreate()
    server.use(http.get(getApiUrl('clients'), () => HttpResponse.json({ detail: 'x' }, { status: 500 })))
    await user.click(button('Create client'))
    await within(shown()).findByRole('button', { name: 'Copy token' })
    await waitFor(() => expect(client.getQueryState(['clients'])?.status).toBe('error'))
    expect(button('Copy token')).toBeInTheDocument()
  })

  it('warns before a token exists when the page came over plain HTTP from another machine', async () => {
    plainHttp.on = true
    await openCreate()
    expect(shown()).toHaveTextContent('This page is not encrypted')
    await user.keyboard('{Escape}')
    await gone()
    cleanup()
    expect(await choose('Rotate token')).toHaveTextContent('This page is not encrypted')
  })
})

describe('rotating a token', () => {
  it('asks first, then shows the new token on the tab of the client', async () => {
    await choose('Rotate token')
    expect(shown()).toHaveAttribute('role', 'alertdialog')
    // Enter by mistake does nothing.
    expect(button('Cancel')).toHaveFocus()
    expect(shown()).toHaveAccessibleName('Rotate the token of CI bot?')
    expect(shown()).toHaveAccessibleDescription('The current token stops working at once, and you see a new one once. The client keeps its sessions.')
    // A stray click does not count as an answer.
    await user.click(document.querySelector('[data-slot=dialog-overlay]')!)
    await user.click(button('Rotate token'))
    await waitFor(() => expect(shown()).toHaveAccessibleName('Copy the new token'))
    expect(shown()).toHaveTextContent('The old token stopped working. This is the only time you see the new token of CI bot.')
    expect(shown()).toHaveTextContent(hidden(ROTATED))
    await waitFor(() => expect(button('Copy token')).toHaveFocus())
    // It last used the HTTP API.
    expect(within(shown()).getByRole('tab', { selected: true })).toHaveTextContent('HTTP API')
    await user.click(button('Done'))
    await gone()
    await waitFor(() => expect(traces()).not.toContain(ROTATED))
    await waitFor(() => expect(screen.getByRole('button', { name: 'Actions for CI bot' })).toHaveFocus())
  })

  it('keeps the new token when the list answers 500 after it, and when the client is gone from it', async () => {
    await choose('Rotate token')
    server.use(http.get(getApiUrl('clients'), () => HttpResponse.json({ detail: 'x' }, { status: 500 })))
    await user.click(button('Rotate token'))
    await waitFor(() => expect(client.getQueryState(['clients'])?.status).toBe('error'))
    expect(shown()).toHaveTextContent(hidden(ROTATED))
    server.use(http.get(getApiUrl('clients'), () => HttpResponse.json({ clients: [] })))
    await client.refetchQueries({ queryKey: ['clients'], exact: true })
    await waitFor(() => expect(document.body).toHaveTextContent('This client was not found.'))
    expect(shown()).toHaveTextContent(hidden(ROTATED))
  })
})

describe('renaming and revoking', () => {
  it('renames the client, and its sessions are read again', async () => {
    const refresh = vi.spyOn(client, 'invalidateQueries')
    await choose('Rename')
    const field = within(shown()).getByLabelText('Name')
    expect(field).toHaveFocus()
    expect(field).toHaveValue('CI bot')
    await user.clear(field)
    await user.type(field, 'Release bot{Enter}')
    await gone()
    expect(state.seen).toContain('PATCH client_ci Release bot')
    expect(await screen.findByRole('heading', { level: 1, name: 'Release bot' })).toBeInTheDocument()
    expect(toast.success).toHaveBeenCalledWith('Client renamed.')
    expect(refresh).toHaveBeenCalledWith({ queryKey: ['sessions'] })
    await waitFor(() => expect(screen.getByRole('button', { name: 'Actions for Release bot' })).toHaveFocus())
  })

  it('says what a revoke does before it does it', async () => {
    await choose('Revoke')
    expect(shown()).toHaveAccessibleName('Revoke CI bot?')
    expect(shown()).toHaveAccessibleDescription('Its token stops working at once. Its sessions stay, and agents finish the messages they have. Nobody can answer a question an agent asked this client. This cannot be undone.')
    await user.click(button('Cancel'))
    await gone()
    expect(state.seen.filter(request => request.includes('revoke'))).toEqual([])
    await user.click(screen.getByRole('button', { name: 'Actions for CI bot' }))
    await user.click(await screen.findByRole('menuitem', { name: 'Revoke' }))
    await user.click(within(await waitFor(shown)).getByRole('button', { name: 'Revoke' }))
    await gone()
    expect(toast.success).toHaveBeenCalledWith('CI bot revoked.')
    expect(await screen.findByText('Revoked', { selector: 'header *' })).toBeInTheDocument()
    await waitFor(() => expect(screen.getByRole('button', { name: 'Actions for CI bot' })).toHaveFocus())
  })
})

describe('whether a token is required', () => {
  const toggle = () => screen.findByRole('switch', { name: 'Require a client token' })

  it('asks before it stops requiring one', async () => {
    show(<ClientsPage />)
    expect(await toggle()).toBeChecked()
    expect(await toggle()).toHaveAccessibleDescription('When this is on, Hybro rejects every program that does not send a valid token.')
    expect(screen.queryByRole('button', { name: 'Require tokens' })).toBeNull()
    await user.click(await toggle())
    expect(shown()).toHaveAccessibleName('Stop requiring a client token?')
    expect(shown()).toHaveAccessibleDescription('Any program that can reach this Hybro could then send work to your agents without a token. You could not tell these programs apart.')
    await user.click(button('Cancel'))
    await gone()
    expect(await toggle()).toBeChecked()
    await waitFor(async () => expect(await toggle()).toHaveFocus())
    await user.click(await toggle())
    await user.click(button('Stop requiring tokens'))
    await gone()
    expect(state.seen).toContain('PUT requirement false')
    expect(await toggle()).not.toBeChecked()
    expect(toast.success).toHaveBeenCalledWith('Client tokens are not required anymore.')
    expect(screen.getByText('Any program that can reach this Hybro can use your agents without a token.')).toBeInTheDocument()
  })

  it('asks before it requires one, from the note, and then the switch has the focus', async () => {
    state.requirement.required = false
    show(<ClientsPage />)
    await user.click(await screen.findByRole('button', { name: 'Require tokens' }))
    expect(shown()).toHaveAccessibleName('Require a client token?')
    expect(shown()).toHaveAccessibleDescription('Programs without a token are rejected from their next request on. Their sessions stay under "No token".')
    await user.click(button('Cancel'))
    await gone()
    await waitFor(() => expect(screen.getByRole('button', { name: 'Require tokens' })).toHaveFocus())
    await user.click(screen.getByRole('button', { name: 'Require tokens' }))
    await user.click(button('Require tokens'))
    await gone()
    expect(toast.success).toHaveBeenCalledWith('Every request needs a client token now.')
    expect(screen.queryByText(/can use your agents without a token/)).toBeNull()
    await waitFor(async () => expect(await toggle()).toHaveFocus())
  })

  it('stays open until the answer, and keeps a failure where it was asked', async () => {
    const { wait, answer } = later()
    server.use(http.put(getApiUrl('clients/token-requirement'), async () => {
      await wait
      return HttpResponse.error()
    }))
    show(<ClientsPage />)
    await user.click(await toggle())
    await user.click(button('Stop requiring tokens'))
    await user.keyboard('{Escape}')
    expect(shown()).toHaveAccessibleName('Stop requiring a client token?')
    answer()
    expect(await within(shown()).findByRole('alert')).toHaveTextContent('Hybro did not answer. Try again.')
  })

  it('says so when it could not load', async () => {
    server.use(http.get(getApiUrl('clients/token-requirement'), () => HttpResponse.json({ detail: 'x' }, { status: 500 })))
    show(<ClientsPage />)
    expect(await screen.findByText("The token requirement couldn't load.")).toBeInTheDocument()
  })
})

const CREATE_UNKNOWN = 'Hybro did not answer. The client may exist without you having its token. Look for it in Clients: if it is there, open it and rotate its token.'
const REQUESTS = [
  ['a create', CREATE_UNKNOWN, 'post', 'clients', async () => { await openCreate(); await user.click(button('Create client')) }],
  ['a rotation', 'Hybro did not answer. The old token may have stopped working. Rotate again to get a new one.', 'post', 'clients/client_ci/rotate', async () => { await choose('Rotate token'); await user.click(button('Rotate token')) }],
  ['a rename', 'Hybro did not answer. Try again.', 'patch', 'clients/client_ci', async () => { await choose('Rename'); await user.click(button('Save')) }],
  ['a revoke', 'Hybro did not answer. Try again.', 'post', 'clients/client_ci/revoke', async () => { await choose('Revoke'); await user.click(button('Revoke')) }],
  ['a new requirement', 'Hybro did not answer. Try again.', 'put', 'clients/token-requirement', async () => { show(<ClientsPage />); await user.click(await screen.findByRole('switch')); await user.click(button('Stop requiring tokens')) }],
] as const

describe.each(REQUESTS)('when the answer to %s is lost', (_name, text, method, path, send) => {
  it('says what may have happened, and reads again what is true', async () => {
    server.use(http[method](getApiUrl(path), () => HttpResponse.error()))
    await send()
    expect(await within(shown()).findByRole('alert')).toHaveTextContent(text)
    const read = path.endsWith('requirement') ? 'GET requirement' : 'GET clients'
    await waitFor(() => expect(state.seen.filter(request => request === read).length).toBeGreaterThan(1))
  })

  it('shows the words of Hybro when it did answer', async () => {
    server.use(http[method](getApiUrl(path), () => HttpResponse.json({ detail: { code: 'x', message: 'This client is revoked.' } }, { status: 409 })))
    await send()
    expect(await within(shown()).findByRole('alert')).toHaveTextContent('This client is revoked.')
  })

  it('does not hold the request back when the browser reports no network', async () => {
    let sent = 0
    server.use(http[method](getApiUrl(path), () => { sent += 1; return HttpResponse.error() }))
    const real = onlineManager.isOnline
    // Before the click that sends it, after the page has loaded.
    vi.spyOn(onlineManager, 'isOnline').mockImplementation(() => document.querySelector('[role=dialog], [role=alertdialog]') ? false : real.call(onlineManager))
    await send()
    await waitFor(() => expect(sent).toBe(1))
    expect(await within(shown()).findByRole('alert')).toHaveTextContent(text)
    // Nor what it reads afterwards.
    const read = path.endsWith('requirement') ? 'GET requirement' : 'GET clients'
    await waitFor(() => expect(state.seen.filter(request => request === read).length).toBeGreaterThan(1))
  })
})
