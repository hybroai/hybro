import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { http, HttpResponse } from 'msw'
import userEvent from '@testing-library/user-event'
import { arrive, navigate } from '../../utils/navigation'
import { cleanup, fireEvent, render, screen, waitFor, within } from '../../utils/test-utils'
import { server } from '../../setup/msw-server'
import { stubFetchWithoutSignal } from '../../utils/fetch-without-signal'
import { CHAT, CI, CLAUDE, FRESH, OLD, serveClients } from '../../utils/serve-clients'
import { getApiUrl } from '@/lib/utils'
import type { ClientView } from '@/lib/api/clients'

const data = vi.hoisted(() => ({ usage: {} as Record<string, unknown>, list: {} as Record<string, unknown>, directory: {} as Record<string, unknown>, filters: [] as unknown[] }))
const nav = vi.hoisted(() => ({ query: '', replace: vi.fn() }))
vi.mock('next/navigation', () => ({ useSearchParams: () => new URLSearchParams(nav.query), usePathname: () => '/clients', useRouter: () => nav }))
vi.mock('next/link', () => ({
  default: ({ children, href, prefetch: _prefetch, ...props }: React.ComponentProps<'a'> & { prefetch?: boolean }) => <a href={String(href)} {...props}>{children}</a>,
}))
vi.mock('@/lib/auth', async original => ({ ...await original<typeof import('@/lib/auth')>(), useUser: () => ({ user: { id: 'owner' }, isLoaded: true, isSignedIn: true }) }))
vi.mock('@/hooks/useDirectory', () => ({ useDirectory: () => data.directory }))
vi.mock('@/hooks/useSessionUsage', () => ({ useSessionUsage: () => data.usage }))
vi.mock('@/hooks/useSessions', () => ({
  useSessionList: ({ filters }: { filters: unknown }) => {
    data.filters.push(filters)
    return data.list
  },
}))

import { ClientsPage } from '@/components/clients/clients-page'
import { useNotificationsStore } from '@/stores/notifications-store'

const NOW = Date.parse('2026-12-26T10:00:00Z')
const ALL = [CI, OLD, FRESH, CHAT, CLAUDE]
const session = (id: string, title: string) => ({
  session_id: id, client_label: null, client: { client_id: CI.client_id, name: CI.name, has_token: true }, title, agents: [], state: 'completed', reason: null,
  paused_agent_id: null, conversation_id: null, opened_at: '2026-12-26T09:00:00Z', last_activity_at: '2026-12-26T09:30:00Z', closed_at: null, total_steps: 1, steps: [],
})

function setUsage(more: Record<string, unknown> = {}) {
  data.usage = {
    data: {
      clients: [
        { client_id: CI.client_id, sessions: 85, finished: 80, failed: 4, agents: [
          { agent_id: 'test', sessions: 84, last_session_at: '2026-12-26T09:30:00Z' }, { agent_id: 'gone', sessions: 1, last_session_at: '2026-12-20T09:00:00Z' },
        ] },
        { client_id: CLAUDE.client_id, sessions: 30, finished: 27, failed: 0, agents: [] },
        { client_id: CHAT.client_id, sessions: 3, finished: 0, failed: 0, agents: [] },
      ],
    },
    isError: false, isPending: false, refetch: vi.fn(), ...more,
  }
}
const setList = (more: Record<string, unknown> = {}) => {
  data.list = { sessions: [session('s1', 'Release checkout')], data: {}, isPending: false, isError: false, refetch: vi.fn(), ...more }
}

beforeEach(() => {
  vi.useFakeTimers({ toFake: ['Date'], now: NOW })
  nav.query = ''
  nav.replace.mockReset().mockImplementation(navigate)
  data.filters = []
  data.directory = { directory: [{ id: 'test', name: 'Test Agent' }], agentsLoading: false, agentsError: null }
  setUsage()
  setList()
  stubFetchWithoutSignal()
})
afterEach(() => {
  cleanup()
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

async function open(clients: ClientView[] = ALL) {
  const state = serveClients(clients)
  render(<ClientsPage />)
  if (clients.length) await within(screen.getByRole('table', { name: 'Clients' })).findAllByRole('link')
  return state
}
const table = () => screen.getByRole('table', { name: 'Clients' })
const names = () => within(table()).queryAllByRole('link').map(link => link.textContent)
const row = (name: string) => within(table()).getByRole('link', { name }).closest('tr')!
/** The texts of a row's cells, without what stands below the name. */
const cells = (name: string) => [...row(name).querySelectorAll('td')].slice(1).map(cell => cell.textContent)
const box = (name: string) => screen.getByRole<HTMLSelectElement>('combobox', { name })

describe('"Create client" from the search', () => {
  const panel = () => screen.queryByRole('dialog', { name: 'Create client' })
  /** Next, once it has gone to this address. */
  const goTo = async (query: string, rerender: (ui: React.ReactElement) => void) => {
    nav.query = query
    rerender(<ClientsPage />)
    if (!query) await arrive()
  }

  it('opens the window each time, and takes that out of the address', async () => {
    const user = userEvent.setup()
    serveClients(ALL)
    const { rerender } = render(<ClientsPage />)
    expect(panel()).toBeNull()
    for (let time = 1; time <= 2; time += 1) {
      await goTo('add=1', rerender)
      expect(panel()).toBeInTheDocument()
      await waitFor(() => expect(nav.replace).toHaveBeenCalledTimes(time))
      expect(nav.replace).toHaveBeenLastCalledWith('/clients', { scroll: false })
      await goTo('', rerender)
      expect(panel()).toBeInTheDocument()
      await user.keyboard('{Escape}')
      expect(panel()).toBeNull()
      await goTo('', rerender)
      expect(panel()).toBeNull()
    }
  })

  it('opens it on a page that starts there, and keeps the token when the address or the list changes', async () => {
    const user = userEvent.setup()
    serveClients(ALL)
    nav.query = 'add=1'
    const { rerender } = render(<ClientsPage />)
    await user.type(within(panel()!).getByLabelText('Name'), 'Nightly{Enter}')
    const token = await screen.findByRole('dialog', { name: 'Connect Nightly' })
    server.use(http.get(getApiUrl('clients'), () => HttpResponse.json({}, { status: 500 })))
    await goTo('', rerender)
    await goTo('add=1', rerender)
    await goTo('', rerender)
    expect(token).toBeInTheDocument()
  })
})

describe('the clients list', () => {
  it('reads the clients every 15 seconds, so that a first use shows', async () => {
    const timer = vi.spyOn(globalThis, 'setInterval')
    await open()
    expect(timer).toHaveBeenCalledWith(expect.any(Function), 15_000)
  })

  it('shows each client with its state, way, sessions and times, the last used first', async () => {
    await open()
    expect(screen.getByRole('heading', { level: 1, name: 'Clients' })).toBeInTheDocument()
    expect(screen.getByText('Each client has its own token to send work to your agents.')).toBeInTheDocument()
    expect(within(table()).getAllByRole('columnheader').map(cell => cell.textContent)).toEqual(['Client', 'Status', 'Last used through', 'Sessions', 'Last used', 'Created'])
    expect(names()).toEqual(['Claude Code', 'Hybro Chat', 'CI bot', 'Old laptop', 'Support desk'])
    expect(cells('CI bot')).toEqual(['Active', 'HTTP API', '85', '30 min ago', 'Nov 18'])
    expect(cells('Claude Code')).toEqual(['Active', 'MCP', '30', '2 min ago', 'Dec 2'])
    expect(cells('Hybro Chat')).toEqual(['Active', 'Built in', '3', '9 min ago', 'With Hybro'])
    expect(cells('Old laptop')).toEqual(['Revoked', 'MCP', '0', '23 days ago', 'Nov 18'])
    expect(cells('Support desk')).toEqual(['Not connected yet', '—Not known', '0', 'Never', 'Dec 24'])
    expect(within(table()).getByRole('link', { name: 'CI bot' })).toHaveAttribute('href', '/clients/client_ci')
    expect(screen.getByText('5 clients')).toHaveRole('status')
  })

  it('finds by name and by the way a client connects', async () => {
    const user = userEvent.setup()
    await open()
    const search = screen.getByRole('searchbox', { name: 'Search clients' })
    await user.type(search, 'claude')
    expect(names()).toEqual(['Claude Code'])
    await user.clear(search)
    await user.type(search, 'http')
    expect(names()).toEqual(['CI bot'])
    await user.clear(search)
    await user.type(search, 'nothing like it')
    expect(names()).toEqual([])
    expect(screen.getByText('No clients match.')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Clear search and filters' }))
    expect(names()).toHaveLength(5)
  })

  it('filters by state, and Clear by keyboard goes on from the search box', async () => {
    const user = userEvent.setup()
    await open()
    expect(within(box('Status')).getAllByRole('option').map(option => option.textContent)).toEqual(['All', 'Active', 'Not connected yet', 'Revoked'])
    for (const [status, found] of [['Active', ['Claude Code', 'Hybro Chat', 'CI bot']], ['Not connected yet', ['Support desk']], ['Revoked', ['Old laptop']]] as const) {
      await user.selectOptions(box('Status'), status)
      expect(names()).toEqual(found)
    }
    screen.getByRole('button', { name: 'Clear' }).focus()
    await user.keyboard('{Enter}')
    expect(names()).toHaveLength(5)
    expect(screen.getByRole('searchbox', { name: 'Search clients' })).toHaveFocus()
  })

  it('sorts by each column, and by last used puts the never used ones last both ways', async () => {
    const user = userEvent.setup()
    await open()
    const title = (name: string) => within(table()).getByRole('button', { name })
    expect(within(table()).getByRole('columnheader', { name: 'Last used' })).toHaveAttribute('aria-sort', 'descending')
    await user.click(title('Last used'))
    expect(names()).toEqual(['Old laptop', 'CI bot', 'Hybro Chat', 'Claude Code', 'Support desk'])
    await user.click(title('Client'))
    expect(names()).toEqual(['CI bot', 'Claude Code', 'Hybro Chat', 'Old laptop', 'Support desk'])
    await user.click(title('Status'))
    expect(names()).toEqual(['CI bot', 'Claude Code', 'Hybro Chat', 'Support desk', 'Old laptop'])
    await user.click(title('Sessions'))
    expect(names()).toEqual(['CI bot', 'Claude Code', 'Hybro Chat', 'Old laptop', 'Support desk'])
    await user.selectOptions(box('Sort'), 'Created')
    expect(names()).toEqual(['Support desk', 'Claude Code', 'CI bot', 'Old laptop', 'Hybro Chat'])
  })

  it('shows no count, and never 0, when the counts could not load', async () => {
    setUsage({ data: undefined, isError: true })
    await open()
    expect(cells('CI bot')[2]).toBe('')
    expect(cells('Support desk')[2]).toBe('')
    expect(screen.getByText("The session counts couldn't load.")).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }))
    expect(data.usage.refetch).toHaveBeenCalled()
  })

  it('says what to do while there is only Hybro Chat', async () => {
    await open([CHAT])
    expect(names()).toEqual(['Hybro Chat'])
    expect(screen.getByText('Create a client for each app, assistant, or script that sends work to your agents.')).toBeInTheDocument()
    cleanup()
    await open()
    expect(screen.queryByText(/Create a client for each app/)).toBeNull()
  })

  it('says so when the clients could not load, and keeps what it has when a later read fails', async () => {
    const user = userEvent.setup()
    let refused = 0
    const refuse = () => server.use(http.get(getApiUrl('clients'), () => { refused += 1; return HttpResponse.json({ detail: 'x' }, { status: 500 }) }))
    serveClients(ALL)
    refuse()
    render(<ClientsPage />)
    expect(await screen.findByText("Clients couldn't load.")).toBeInTheDocument()
    expect(screen.queryByText('No clients match.')).toBeNull()
    serveClients(ALL)
    await user.click(screen.getByRole('button', { name: 'Retry' }))
    await waitFor(() => expect(names()).toHaveLength(5))
    // A new client makes it read the list again.
    refuse()
    refused = 0
    await user.click(screen.getByRole('button', { name: 'Create client' }))
    await user.keyboard('New{Enter}')
    await user.click(await screen.findByRole('button', { name: 'Done' }))
    await waitFor(() => expect(refused).toBe(1))
    await new Promise(done => setTimeout(done, 50))
    expect(names()).toHaveLength(5)
    expect(screen.queryByText("Clients couldn't load.")).toBeNull()
  })
})

describe('the side pane of a client', () => {
  it('opens by Quickview with the facts and the last sessions of the client', async () => {
    const user = userEvent.setup()
    useNotificationsStore.setState({ open: true })
    await open()
    await user.click(screen.getByRole('button', { name: 'Quickview of CI bot' }))
    const pane = screen.getByRole('dialog', { name: 'Client CI bot' })
    // Both would stand in the same place.
    expect(useNotificationsStore.getState().open).toBe(false)
    expect(pane).toHaveTextContent('Created Nov 18')
    expect(pane).toHaveTextContent('Active')
    const facts = [...pane.querySelectorAll('dt')].map(term => [term.textContent, term.nextElementSibling!.textContent])
    expect(facts.slice(0, 5)).toEqual([
      ['Agents', 'Test Agent, Deleted agent'], ['Sessions', '85 in the last 30 days'], ['Error rate', '5%'], ['Last used', '30 min ago'], ['Last used through', 'HTTP API'],
    ])
    expect(within(pane).getByRole('link', { name: /Release checkout/ })).toHaveAttribute('href', '/sessions/s1')
    expect(data.filters.at(-1)).toMatchObject({ clientIds: ['client_ci'] })
    expect(within(pane).getByRole('link', { name: 'Open' })).toHaveAttribute('href', '/clients/client_ci')
    // As the owner decided, a pane has no actions.
    expect(within(pane).queryByRole('button', { name: /Rename|Rotate|Revoke|Actions/ })).toBeNull()
    await user.click(within(pane).getByRole('button', { name: 'Technical details' }))
    expect(pane).toHaveTextContent('Ends in c1c1')
    await user.click(within(pane).getByRole('button', { name: 'Next' }))
    expect(screen.getByRole('dialog', { name: 'Client Old laptop' })).toHaveTextContent('Its token no longer works.')
    await user.keyboard('{Escape}')
    await waitFor(() => expect(screen.getByRole('link', { name: 'Old laptop' })).toHaveFocus())
  })

  it('opens by Space, and shows no figures it does not have', async () => {
    const user = userEvent.setup()
    setUsage({ data: undefined, isError: true })
    setList({ sessions: [] })
    await open()
    screen.getByRole('link', { name: 'Hybro Chat' }).focus()
    await user.keyboard(' ')
    const pane = screen.getByRole('dialog', { name: 'Client Hybro Chat' })
    expect(pane).toHaveTextContent('The chat in this console')
    expect([...pane.querySelectorAll('dt')].map(term => term.textContent).slice(0, 2)).toEqual(['Last used', 'Last used through'])
    expect(pane).toHaveTextContent("The figures couldn't load.")
    expect(within(pane).queryByText('Recent sessions')).toBeNull()
  })

  it('tells a failed read of the sessions from none', async () => {
    const user = userEvent.setup()
    setList({ sessions: [], data: undefined, isError: true })
    await open()
    await user.click(screen.getByRole('button', { name: 'Quickview of Support desk' }))
    const pane = screen.getByRole('dialog', { name: 'Client Support desk' })
    expect(pane).toHaveTextContent("Sessions couldn't load.")
    expect(pane).toHaveTextContent('AgentsNone yet')
    expect(pane).toHaveTextContent('Error rate—')
  })
})
