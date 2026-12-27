import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { http, HttpResponse } from 'msw'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render as renderPlain } from '@testing-library/react'
import { iconBeside } from '../../utils/own-icon'
import userEvent from '@testing-library/user-event'
import { cleanup, fireEvent, render, screen, waitFor, within } from '../../utils/test-utils'
import { server } from '../../setup/msw-server'
import { stubFetchWithoutSignal } from '../../utils/fetch-without-signal'
import { CHAT, CI, CLAUDE, FRESH, OLD, serveClients } from '../../utils/serve-clients'
import { getApiUrl } from '@/lib/utils'
import type { ClientView } from '@/lib/api/clients'

const nav = vi.hoisted(() => ({ query: '', replace: vi.fn() }))
const data = vi.hoisted(() => ({ usage: {} as Record<string, unknown>, list: {} as Record<string, unknown>, directory: {} as Record<string, unknown>, filters: [] as unknown[] }))
vi.mock('next/navigation', () => ({
  useSearchParams: () => new URLSearchParams(nav.query),
  usePathname: () => '/clients/client_ci',
  useRouter: () => nav,
}))
vi.mock('next/link', () => ({
  default: ({ children, href, prefetch: _prefetch, ...props }: React.ComponentProps<'a'> & { prefetch?: boolean }) => <a href={String(href)} {...props}>{children}</a>,
}))
vi.mock('@/lib/config', () => ({ publicConfig: () => ({ api_base_url: 'https://hybro.example', api_prefix: '/api/v1' }) }))
vi.mock('@/lib/auth', async original => ({ ...await original<typeof import('@/lib/auth')>(), useUser: () => ({ user: { id: 'owner' }, isLoaded: true, isSignedIn: true }) }))
vi.mock('@/hooks/useDirectory', () => ({ useDirectory: () => data.directory }))
vi.mock('@/hooks/useSessionUsage', () => ({ useSessionUsage: () => data.usage }))
vi.mock('@/hooks/useSessions', () => ({
  useSessionList: ({ filters }: { filters: unknown }) => {
    data.filters.push(filters)
    return data.list
  },
}))

import { ClientPage } from '@/components/clients/client-page'

const NOW = Date.parse('2026-12-26T10:00:00Z')
const session = (id: string, title: string) => ({
  session_id: id, client_label: null, client: { client_id: CI.client_id, name: CI.name, has_token: true }, title, agents: [], state: 'completed', reason: null,
  paused_agent_id: null, conversation_id: null, opened_at: '2026-12-26T09:00:00Z', last_activity_at: '2026-12-26T09:30:00Z', closed_at: null, total_steps: 1, steps: [],
})
const AGENTS = [
  { agent_id: 'test/1', sessions: 30, last_session_at: '2026-12-26T09:58:00Z' },
  { agent_id: 'gone', sessions: 1, last_session_at: '2026-12-20T09:00:00Z' },
]

function setUsage(figures: Record<string, unknown> | null, more: Record<string, unknown> = {}) {
  data.usage = {
    data: { clients: figures ? [{ client_id: CI.client_id, sessions: 31, finished: 27, failed: 1, agents: AGENTS, ...figures }] : [] },
    dataUpdatedAt: NOW, isError: false, isPending: false, refetch: vi.fn(), ...more,
  }
}
const setList = (more: Record<string, unknown> = {}) => {
  data.list = {
    sessions: [session('s1', 'Release checkout')], total: 1, data: {}, dataUpdatedAt: NOW, isPending: false, isError: false, hasNextPage: false, refetch: vi.fn(), showMore: vi.fn(), ...more,
  }
}

beforeEach(() => {
  vi.useFakeTimers({ toFake: ['Date'], now: NOW })
  nav.query = ''
  data.filters = []
  data.directory = { directory: [{ id: 'test/1', name: 'Test Agent', icon: 'https://icons.example/own.png' }], agentsLoading: false, agentsError: null }
  setUsage({})
  setList()
  stubFetchWithoutSignal()
})
afterEach(() => {
  cleanup()
  vi.clearAllMocks()
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

async function open(client: ClientView, more: ClientView[] = []) {
  serveClients([...more, client])
  render(<ClientPage clientId={client.client_id} />)
  return screen.findByRole('heading', { level: 1 })
}
const card = (name: string) => screen.getByRole('region', { name })

describe('the page of a client', () => {
  it('shows the icons of its agents', async () => {
    await open(CI)
    expect(iconBeside('Test Agent')).toBe('https://icons.example/own.png')
    expect(iconBeside('Removed agent')).toBeUndefined()
  })

  it('shows the client, its figures, its agents and its details', async () => {
    expect(await open(CI)).toHaveTextContent('CI bot')
    expect(within(screen.getByRole('navigation', { name: 'breadcrumb' })).getByRole('link', { name: 'Clients' })).toHaveAttribute('href', '/clients')
    expect(screen.getByText('Active')).toBeInTheDocument()
    expect(screen.getByText('Created Nov 18')).toBeInTheDocument()
    expect(card('Sessions')).toHaveTextContent('31Last 30 days')
    // The same number as the card, from the same answer.
    expect(screen.getByRole('tab', { name: 'Sessions (31)' })).toBeInTheDocument()
    expect(card('Error rate')).toHaveTextContent('3.7%1 of 27 finished sessions')
    expect(card('Last used')).toHaveTextContent('30 min agoThrough HTTP API')

    const agents = within(card('Agents it uses')).getAllByRole('listitem')
    expect(agents.map(item => item.textContent)).toEqual(['Test Agent30 sessions2 min ago', 'Removed agent1 session6 days ago'])
    expect(within(agents[0]).getByRole('link')).toHaveAttribute('href', '/agents/test%2F1')
    expect(within(agents[1]).queryByRole('link')).toBeNull()

    const facts = Object.fromEntries([...card('Technical details').querySelectorAll('dt')].map(term => [term.textContent, term.nextElementSibling!.textContent]))
    expect(facts).toEqual({ 'Last used through': 'HTTP API', Token: 'Ends in c1c1', Created: 'Nov 18', 'Client ID': 'client_ci' })
    expect(within(card('Technical details')).getByRole('button', { name: 'Copy client ID' })).toBeInTheDocument()
  })

  it.each([
    [{ ...CLAUDE }, 'Active', 'Created Dec 2', '2 min agoThrough MCP'],
    [{ ...CI, last_used_via: null }, 'Active', 'Created Nov 18', '30 min ago'],
    [{ ...FRESH, created_at: '2026-12-26T09:00:00Z' }, 'Not connected yet', 'Created today', 'NeverIt has not sent anything yet'],
    [OLD, 'Revoked', 'Its token no longer works.', '23 days agoThrough MCP'],
    [CHAT, 'Active', 'The chat in this console', '9 min agoBuilt in'],
  ])('says what is true of %o', async (client, status, about, used) => {
    await open(client)
    expect(screen.getByText(status, { selector: 'header *' })).toBeInTheDocument()
    expect(screen.getByText(about)).toBeInTheDocument()
    expect(card('Last used')).toHaveTextContent(new RegExp(`^Last used${used}$`))
  })

  it('says when no session finished, and which way there are no agents', async () => {
    setUsage(null)
    await open(CI)
    expect(card('Sessions')).toHaveTextContent('0Last 30 days')
    expect(card('Error rate')).toHaveTextContent('—No finished sessions in the last 30 days')
    expect(card('Agents it uses')).toHaveTextContent('No agents in the last 30 days.')
    cleanup()
    await open(FRESH)
    expect(card('Agents it uses')).toHaveTextContent('No agents yet. They show up here when this client sends its first message.')
  })

  it('shows an agent by its id when the names could not load, and nothing false while they load', async () => {
    data.directory = { directory: [], agentsLoading: false, agentsError: 'x' }
    await open(CI)
    expect(within(card('Agents it uses')).getAllByRole('listitem').map(item => item.textContent)).toEqual(['test/130 sessions2 min ago', 'gone1 session6 days ago'])
    expect(within(card('Agents it uses')).getAllByRole('link')).toHaveLength(2)
    cleanup()
    data.directory = { directory: [], agentsLoading: true, agentsError: null }
    await open(CI)
    expect(card('Agents it uses')).not.toHaveTextContent(/Removed agent|gone/)
    expect(within(card('Agents it uses')).getAllByRole('listitem')).toHaveLength(2)
  })

  it('shows one line for all the figures that could not load, and keeps the rest', async () => {
    setUsage(null, { data: undefined, isError: true })
    await open(CI)
    expect(screen.getAllByText("The figures couldn't load.")).toHaveLength(1)
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }))
    expect(data.usage.refetch).toHaveBeenCalled()
    for (const name of ['Sessions', 'Error rate', 'Agents it uses']) expect(screen.queryByRole('region', { name })).toBeNull()
    expect(screen.getByRole('tab', { name: 'Sessions' })).toBeInTheDocument()
    expect(card('Last used')).toHaveTextContent('30 min ago')
    expect(card('Technical details')).toBeInTheDocument()
  })
})

describe('Connect this client', () => {
  const section = () => screen.getByRole('region', { name: 'Connect this client' })

  it.each([
    [CLAUDE, 'Claude Code'],
    [{ ...CLAUDE, name: 'codex' }, 'Codex'],
    // The name says it, whatever was used last.
    [{ ...CI, name: 'Cursor' }, 'Cursor'],
    [CI, 'HTTP API'],
    [FRESH, 'Claude Code'],
  ])('starts on the program of %o', async (client, program) => {
    await open(client)
    expect(within(section()).getByRole('tab', { selected: true })).toHaveTextContent(program)
    expect(within(section()).getAllByRole('tab').map(tab => tab.textContent)).toEqual(['Claude Code', 'Cursor', 'Codex', 'VS Code', 'Other', 'HTTP API'])
  })

  it('shows one text for each program and links to the same tab of Connect', async () => {
    const user = userEvent.setup()
    await open(CI)
    const text = () => section().querySelectorAll('pre')
    expect(text()).toHaveLength(1)
    expect(text()[0]).toHaveTextContent('https://hybro.example/api/v1/sessions/messages')
    expect(section()).toHaveTextContent('Replace <client token> with its token. A token is shown only once. If you lost it, rotate it.')
    expect(within(section()).getByRole('link', { name: 'More on Connect' })).toHaveAttribute('href', '/connect?with=http')
    await user.click(within(section()).getByRole('tab', { name: 'Codex' }))
    expect(text()[0]).toHaveTextContent('[mcp_servers.hybro]')
    expect(within(section()).getByRole('link', { name: 'More on Connect' })).toHaveAttribute('href', '/connect?with=codex')
  })

  it.each([OLD, CHAT])('is not there without a token to connect with: %o', async client => {
    await open(client)
    expect(screen.queryByRole('region', { name: 'Connect this client' })).toBeNull()
  })
})

describe('what can be done with a client', () => {
  const actions = async (client: ClientView) => {
    const user = userEvent.setup()
    await open(client)
    await user.click(screen.getByRole('button', { name: `Actions for ${client.name}` }))
    return (await screen.findAllByRole('menuitem')).map(item => item.textContent)
  }

  it('is Rename, Rotate token and Revoke, and only Rename once revoked', async () => {
    expect(await actions(CI)).toEqual(['Rename', 'Rotate token', 'Revoke'])
    cleanup()
    expect(await actions(OLD)).toEqual(['Rename'])
  })

  it('is nothing for Hybro Chat', async () => {
    expect(await open(CHAT)).toHaveTextContent('Hybro Chat')
    expect(screen.queryByRole('button', { name: /Actions/ })).toBeNull()
    expect(card('Technical details')).toHaveTextContent('TokenManaged by HybroCreatedWith Hybro')
  })
})

describe('the Sessions tab', () => {
  it('is in the address', async () => {
    const user = userEvent.setup()
    await open(CI)
    // Overview does not read the list.
    expect(data.filters).toEqual([])
    await user.click(screen.getByRole('tab', { name: 'Sessions (31)' }))
    expect(nav.replace).toHaveBeenCalledWith('/clients/client_ci?tab=sessions', { scroll: false })
  })

  it('lists the sessions that the figure counts, also when the figures fail', async () => {
    nav.query = 'tab=sessions'
    setUsage(null, { data: undefined, isError: true })
    await open(CI)
    expect(within(screen.getByRole('table', { name: 'Sessions' })).getByRole('link', { name: 'Release checkout' })).toBeInTheDocument()
    const start = new Date(NOW)
    start.setHours(0, 0, 0, 0)
    start.setDate(start.getDate() - 29)
    expect(data.filters.at(-1)).toEqual({ clientIds: ['client_ci'], activeSince: start.toISOString() })
    expect(screen.getByRole('link', { name: 'Open in Sessions' })).toHaveAttribute('href', '/sessions?client=client_ci&updated=30d')
  })

  it('tells none from a failed read', async () => {
    nav.query = 'tab=sessions'
    setList({ sessions: [], total: 0 })
    await open(CI)
    expect(screen.getByText('No sessions in the last 30 days.')).toBeInTheDocument()
    cleanup()
    setList({ sessions: [], total: 0, data: undefined, isError: true })
    await open(CI)
    expect(screen.getByText("Sessions couldn't load.")).toBeInTheDocument()
    expect(screen.queryByText('No sessions in the last 30 days.')).toBeNull()
  })
})

describe('a client that is not there', () => {
  it('says so, and that a failed read is something else', async () => {
    serveClients([CLAUDE])
    render(<ClientPage clientId="client_ci" />)
    expect(await screen.findByText('This client was not found.')).toBeInTheDocument()
    cleanup()
    server.use(http.get(getApiUrl('clients'), () => HttpResponse.json({ detail: 'x' }, { status: 500 })))
    render(<ClientPage clientId="client_ci" />)
    expect(await screen.findByText("This client couldn't load.")).toBeInTheDocument()
  })

  // A session of a new client can link here before the list knows that client.
  it('does not say so from a list that was read before', async () => {
    const openAfter = () => {
      const queries = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } })
      queries.setQueryData(['clients'], { clients: [CLAUDE] })
      renderPlain(<QueryClientProvider client={queries}><ClientPage clientId="client_ci" /></QueryClientProvider>)
      expect(screen.queryByText('This client was not found.')).toBeNull()
    }
    serveClients([CLAUDE, CI])
    openAfter()
    expect(await screen.findByRole('heading', { level: 1, name: 'CI bot' })).toBeInTheDocument()
    cleanup()
    server.use(http.get(getApiUrl('clients'), () => HttpResponse.json({ detail: 'x' }, { status: 500 })))
    openAfter()
    expect(await screen.findByText("This client couldn't load.")).toBeInTheDocument()
    serveClients([CI])
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }))
    await waitFor(() => expect(screen.getByRole('heading', { level: 1 })).toHaveTextContent('CI bot'))
  })
})
