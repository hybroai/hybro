import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { arrive, navigate } from '../../utils/navigation'
import type { SessionListFilters, SessionSummary } from '@/lib/api/session'

const NOW = Date.parse('2026-10-15T10:00:00Z')
const nav = vi.hoisted(() => ({ query: '', replace: vi.fn(), push: vi.fn() }))
const data = vi.hoisted(() => ({
  list: {} as Record<string, unknown>,
  clients: [] as Record<string, unknown>[],
  agents: [] as { id: string; name: string }[],
  rules: undefined as undefined | { rule_id: string; agent_id: string | null }[],
  filters: [] as unknown[],
}))

vi.mock('next/navigation', () => ({
  useSearchParams: () => new URLSearchParams(nav.query),
  usePathname: () => '/sessions',
  useRouter: () => ({ replace: nav.replace, push: nav.push }),
}))
vi.mock('next/link', () => ({
  default: ({ children, href, prefetch: _prefetch, ...props }: React.ComponentProps<'a'> & { prefetch?: boolean }) => <a href={String(href)} {...props}>{children}</a>,
}))
vi.mock('@/lib/auth', () => ({ useUser: () => ({ user: { id: 'u' }, isLoaded: true, isSignedIn: true }) }))
vi.mock('@/hooks/useSessions', () => ({
  useSessionList: ({ filters }: { filters: unknown }) => {
    data.filters.push(filters)
    return data.list
  },
}))
vi.mock('@/hooks/useClients', () => ({ useClients: () => ({ data: { clients: data.clients } }) }))
vi.mock('@/hooks/useDirectory', () => ({ useDirectory: () => ({ directory: data.agents }) }))
vi.mock('@/hooks/useRules', () => ({ useRules: () => ({ data: data.rules && { rules: data.rules } }) }))

import { SessionsPage } from '@/components/sessions/sessions-page'
import { SESSION_LIST_QUERY_STORAGE_KEY } from '@/lib/session-list-state'

const NO_TOKEN = { client_id: 'no_token', name: 'No token', has_token: false }
const summary = (id: string, title: string | null, state: string, updated: string, more: Partial<SessionSummary> = {}): SessionSummary => ({
  session_id: id, client_label: 'Laptop', client: { client_id: 'client_ci', name: 'CI bot', has_token: true }, title,
  agents: [{ agent_id: 'travel', name: 'Travel Planner Agent' }], state: state as SessionSummary['state'], reason: null,
  paused_agent_id: null, conversation_id: null, opened_at: updated, last_activity_at: updated, closed_at: null,
  total_steps: 1, steps: [{ step_id: `${id}-1`, number: 1, agent_id: 'travel', state: state as SessionSummary['state'], reason: null }], ...more,
})
const clientView = (id: string, name: string) => ({ client_id: id, name, has_token: true })

const THREE = [
  summary('a', 'Generate a travel plan', 'waiting_on_owner', '2026-10-14T21:16:00Z'),
  summary('b', 'Weather in Kyoto', 'completed', '2026-10-15T09:47:00Z'),
  summary('c', null, 'closed', '2026-09-02T10:00:00Z', { client: NO_TOKEN, client_label: 'Blossom' }),
]

function setList(more: Record<string, unknown> = {}) {
  data.list = {
    sessions: THREE, total: 3, hasNextPage: false, isPending: false, isError: false, isShowingMore: false, isFetchNextPageError: false,
    dataUpdatedAt: NOW, data: {}, refetch: vi.fn(), showMore: vi.fn(), ...more,
  }
}

beforeEach(() => {
  nav.query = ''
  nav.replace.mockReset()
  data.clients = []
  data.agents = []
  data.rules = undefined
  data.filters = []
  setList()
})
afterEach(cleanup)
afterEach(arrive)

const table = () => screen.getByRole('table', { name: 'Sessions' })
const rows = () => within(table()).getAllByRole('row').slice(1).map(row => within(row).getByRole('link').textContent)
const box = (name: string) => screen.getByRole<HTMLSelectElement>('combobox', { name })
const options = (name: string) => within(box(name)).getAllByRole('option').map(option => option.textContent)
const lastFilters = () => data.filters.at(-1) as SessionListFilters
const wentTo = () => nav.replace.mock.lastCall?.[0]
const header = (name: string) => within(table()).getByRole('columnheader', { name })

describe('SessionsPage', () => {
  it('lists sessions with client, status, messages and last activity', () => {
    render(<SessionsPage />)
    expect(screen.getByRole('heading', { level: 1, name: 'Sessions' })).toBeInTheDocument()
    expect(screen.getByText('What your clients and agents sent to each other.')).toBeInTheDocument()
    expect(within(table()).getAllByRole('columnheader').map(cell => cell.textContent))
      .toEqual(['Session', 'Client', 'Status', 'Messages sent', 'Last activity'])
    expect(rows()).toEqual(['Weather in Kyoto', 'Generate a travel plan', 'Untitled session'])
    const cells = within(screen.getByRole('link', { name: 'Weather in Kyoto' }).closest('tr')!).getAllByRole('cell')
    expect(cells.slice(1).map(cell => cell.textContent)).toEqual(['CI bot', 'Completed', '1 message: Completed', '13 min ago'])
    expect(screen.getByRole('link', { name: 'Weather in Kyoto' })).toHaveAttribute('href', '/sessions/b')
    expect(screen.getByRole('status')).toHaveTextContent('3 sessions')
  })

  it('shows the name a program gave itself only without a token', () => {
    render(<SessionsPage />)
    expect(screen.queryByText(/Laptop/)).toBeNull()
    expect(screen.getByRole('cell', { name: 'No token “Blossom”' })).toBeInTheDocument()
  })

  it('clears the search with Escape', () => {
    nav.query = 'q=kyoto'
    render(<SessionsPage />)
    // Escape that ends the choice of a Chinese word is no such Escape.
    fireEvent.keyDown(screen.getByRole('searchbox'), { key: 'Escape', isComposing: true })
    fireEvent.keyDown(screen.getByRole('searchbox'), { key: 'Escape', keyCode: 229 })
    expect(nav.replace).not.toHaveBeenCalled()
    fireEvent.keyDown(screen.getByRole('searchbox'), { key: 'Escape' })
    expect(wentTo()).toBe('/sessions')
  })

  it('remembers the view for the way back from a session', () => {
    nav.query = 'status=completed'
    render(<SessionsPage />)
    expect(window.sessionStorage.getItem(SESSION_LIST_QUERY_STORAGE_KEY)).toBe('status=completed')
  })

  it('asks the backend for client, agent, rule and last activity, and filters the rest itself', () => {
    render(<SessionsPage />)
    expect(lastFilters()).toEqual({ clientIds: [] })
    cleanup()

    nav.query = 'client=client_ci&client=no_token&agent=travel&rule=rule_1&updated=today&q=kyoto&status=completed&created=30d&sort=name'
    render(<SessionsPage />)
    const midnight = new Date()
    midnight.setHours(0, 0, 0, 0)
    expect(lastFilters()).toEqual({ clientIds: ['client_ci', 'no_token'], agentIds: ['travel'], ruleId: 'rule_1', activeSince: midnight.toISOString() })
  })

  it('shows the failed ones of the last 30 days as one chip, taken off as one', async () => {
    nav.query = 'agent=travel&updated=30d&failed=1'
    render(<SessionsPage />)
    expect(lastFilters()).toMatchObject({ failed: true, activeSince: expect.any(String) })
    expect(screen.getAllByRole('button', { name: /^Remove filter/ })).toHaveLength(1)
    await userEvent.click(screen.getByRole('button', { name: 'Remove filter: Failed in the last 30 days' }))
    expect(wentTo()).toBe('/sessions?agent=travel')
  })

  it('writes each filter to the address, on top of a change that is still on its way', async () => {
    nav.replace.mockImplementation(navigate)
    data.agents = [{ id: 'travel', name: 'Travel Planner Agent' }]
    render(<SessionsPage />)
    await userEvent.selectOptions(box('Status'), 'Needs approval')
    expect(nav.replace).toHaveBeenLastCalledWith('/sessions?status=waiting_on_owner', { scroll: false })
    await userEvent.selectOptions(box('Agent'), 'Travel Planner Agent')
    await userEvent.selectOptions(box('Created'), 'Last 7 days')
    fireEvent.change(screen.getByRole('searchbox', { name: 'Search sessions' }), { target: { value: 'kyoto' } })
    expect(wentTo()).toBe('/sessions?q=kyoto&status=waiting_on_owner&agent=travel&created=7d')
  })

  it('names the clients as the rows do, and an unknown one from a row or by its id', () => {
    data.clients = [clientView('client_ops', 'Ops bot'), clientView('hybro_orchestrator', 'Hybro Orchestrator Agent')]
    nav.query = 'client=client_ci'
    render(<SessionsPage />)
    expect(options('Client')).toEqual(['All', 'CI bot', 'Hybro Chat', 'No token', 'Ops bot'])
    expect(box('Client')).toHaveDisplayValue('CI bot')
    cleanup()

    nav.query = 'client=client_gone&agent=agent_gone'
    render(<SessionsPage />)
    expect(box('Client')).toHaveDisplayValue('client_gone')
    expect(box('Agent')).toHaveDisplayValue('agent_gone')
  })

  it('says how many an old address chose, and lets a choice replace them, also "All"', async () => {
    nav.query = 'status=completed,closed'
    render(<SessionsPage />)
    expect(rows()).toEqual(['Weather in Kyoto', 'Untitled session'])
    expect(box('Status')).toHaveDisplayValue('2 selected')
    await userEvent.selectOptions(box('Status'), 'All')
    expect(wentTo()).toBe('/sessions')
    await userEvent.selectOptions(box('Status'), 'Failed')
    expect(wentTo()).toBe('/sessions?status=failed')
  })

  it('starts each order at its natural end, and a second click on a header turns it round', async () => {
    const user = userEvent.setup()
    const { rerender } = render(<SessionsPage />)
    expect(header('Last activity')).toHaveAttribute('aria-sort', 'descending')
    expect(header('Session')).toHaveAttribute('aria-sort', 'none')
    for (const [name, query] of [
      ['Session', 'sort=name&dir=asc'], ['Client', 'sort=client&dir=asc'], ['Status', 'sort=status&dir=asc'], ['Messages sent', 'sort=messages'],
    ]) {
      await user.click(within(header(name)).getByRole('button'))
      expect(wentTo()).toBe(`/sessions?${query}`)
      await user.selectOptions(box('Sort'), name === 'Session' ? 'Name' : name)
      expect(wentTo()).toBe(`/sessions?${query}`)
    }
    await user.selectOptions(box('Sort'), 'Created')
    expect(wentTo()).toBe('/sessions?sort=created')

    nav.query = 'sort=name&dir=asc'
    nav.replace.mockReset()
    rerender(<SessionsPage />)
    expect(header('Session')).toHaveAttribute('aria-sort', 'ascending')
    expect(box('Sort')).toHaveDisplayValue('Name')
    expect(options('Sort')).toEqual(['Last activity', 'Created', 'Name', 'Client', 'Status', 'Messages sent'])
    await user.click(within(header('Session')).getByRole('button'))
    expect(wentTo()).toBe('/sessions?sort=name')
  })

  it('clears the filters and keeps the order', async () => {
    render(<SessionsPage />)
    expect(screen.queryByRole('button', { name: 'Clear' })).toBeNull()
    cleanup()

    nav.query = 'sort=name&agent=travel&rule=r&updated=7d&q=x'
    render(<SessionsPage />)
    await userEvent.click(screen.getByRole('button', { name: 'Clear' }))
    expect(wentTo()).toBe('/sessions?sort=name')
  })

  it('shows the rule and the last activity as chips that can be taken off', async () => {
    nav.replace.mockImplementation(navigate)
    data.rules = [{ rule_id: 'rule_1', agent_id: 'travel' }, { rule_id: 'rule_any', agent_id: null }]
    data.agents = [{ id: 'travel', name: 'Travel Planner Agent' }]
    nav.query = 'rule=rule_1&updated=30d'
    const { rerender } = render(<SessionsPage />)
    const rule = screen.getByRole('button', { name: 'Remove filter: Permission for Travel Planner Agent' })
    await userEvent.click(screen.getByRole('button', { name: 'Remove filter: Active in the last 30 days' }))
    expect(wentTo()).toBe('/sessions?rule=rule_1')
    rule.focus()
    await userEvent.keyboard('{Enter}')
    expect(wentTo()).toBe('/sessions')
    // The chip goes, so the keyboard goes on from the search box.
    expect(screen.getByRole('searchbox')).toHaveFocus()

    await arrive()
    nav.query = 'rule=rule_any&updated=today'
    rerender(<SessionsPage />)
    expect(screen.getByRole('button', { name: 'Remove filter: Permission for every other agent' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Remove filter: Active today' })).toBeInTheDocument()
    nav.query = 'rule=rule_gone'
    rerender(<SessionsPage />)
    expect(screen.getByRole('button', { name: 'Remove filter: A deleted permission' })).toBeInTheDocument()
    // Not known yet is not deleted.
    data.rules = undefined
    rerender(<SessionsPage />)
    expect(screen.getByRole('button', { name: 'Remove filter: One permission' })).toBeInTheDocument()
  })
})

describe('SessionsPage with older sessions', () => {
  it('offers the next ones by number while the backend does all the filtering', async () => {
    setList({ hasNextPage: true, total: 70 })
    nav.query = 'agent=travel'
    render(<SessionsPage />)
    expect(screen.getByRole('status')).toHaveTextContent('70 sessions')
    expect(screen.queryByText(/loaded so far/)).toBeNull()
    await userEvent.click(screen.getByRole('button', { name: 'Show 67 more' }))
    expect(data.list.showMore).toHaveBeenCalledTimes(1)
    cleanup()

    setList({ hasNextPage: true, total: 500 })
    render(<SessionsPage />)
    expect(screen.getByRole('button', { name: 'Show 100 more' })).toBeInTheDocument()
  })

  it('has no button when the older ones are all here already', () => {
    setList({ hasNextPage: true, total: 3 })
    render(<SessionsPage />)
    expect(screen.queryByRole('button', { name: /more$|older/ })).toBeNull()
    cleanup()
    nav.query = 'sort=name'
    render(<SessionsPage />)
    expect(screen.queryByRole('button', { name: /more$|older/ })).toBeNull()
    expect(screen.queryByText(/loaded so far/)).toBeNull()
  })

  it.each([
    ['q=kyoto', '1 session shown'], ['status=completed', '1 session shown'], ['created=30d', '3 sessions shown'], ['sort=name&dir=asc', '3 sessions shown'], ['dir=asc', '3 sessions shown'],
  ])('says that %s covers only what is loaded, without a total', async (query, count) => {
    setList({
      hasNextPage: true,
      total: 500,
      sessions: THREE.map(session => ({ ...session, opened_at: new Date().toISOString() })),
    })
    nav.query = query
    render(<SessionsPage />)
    expect(screen.getByText('Search, status, created date and order cover only the 3 sessions loaded so far.')).toBeInTheDocument()
    expect(screen.getByRole('status')).toHaveTextContent(count)
    expect(document.body.textContent).not.toContain('500')
    await userEvent.click(screen.getByRole('button', { name: 'Load older sessions' }))
    expect(data.list.showMore).toHaveBeenCalled()
  })

  it('claims nothing about older sessions when a search finds none', async () => {
    setList({ hasNextPage: true, total: 500 })
    nav.query = 'q=nothing&sort=name'
    render(<SessionsPage />)
    expect(screen.getByText('No match in the 3 sessions loaded so far.')).toBeInTheDocument()
    expect(screen.queryByText('No sessions match.')).toBeNull()
    expect(screen.getAllByText(/loaded so far/)).toHaveLength(1)
    expect(screen.getByRole('button', { name: 'Load older sessions' })).toBeInTheDocument()
    await userEvent.click(screen.getByRole('button', { name: 'Clear search and filters' }))
    expect(wentTo()).toBe('/sessions?sort=name')
  })

  it('keeps the rows and the button when older ones fail to load, and loads only once at a time', async () => {
    setList({ hasNextPage: true, total: 70, isError: true, isFetchNextPageError: true })
    const { rerender } = render(<SessionsPage />)
    expect(rows()).toHaveLength(3)
    expect(screen.getByRole('alert')).toHaveTextContent("Older sessions couldn't load. Try again.")
    expect(screen.queryByText("Sessions couldn't load.")).toBeNull()
    await userEvent.click(screen.getByRole('button', { name: 'Show 67 more' }))
    expect(data.list.showMore).toHaveBeenCalledTimes(1)

    setList({ hasNextPage: true, total: 70, isShowingMore: true })
    rerender(<SessionsPage />)
    const button = screen.getByRole('button', { name: 'Show 67 more' })
    expect(button).toHaveAttribute('aria-disabled', 'true')
    await userEvent.click(button)
    expect(data.list.showMore).not.toHaveBeenCalled()
  })
})

describe('SessionsPage without rows', () => {
  it('shows loading rows, and no text about an empty list', () => {
    setList({ sessions: [], total: 0, isPending: true, data: undefined })
    render(<SessionsPage />)
    expect(within(table()).getAllByRole('row').length).toBeGreaterThan(1)
    expect(screen.queryByText(/No sessions|sessions$/)).toBeNull()
  })

  it('offers a retry when the list fails to load', async () => {
    setList({ sessions: [], total: 0, isError: true, data: undefined })
    render(<SessionsPage />)
    expect(screen.getByText("Sessions couldn't load.")).toBeInTheDocument()
    expect(screen.queryByText(/No sessions/)).toBeNull()
    await userEvent.click(screen.getByRole('button', { name: 'Retry' }))
    expect(data.list.refetch).toHaveBeenCalled()
  })

  it('says when nothing matches', () => {
    nav.query = 'q=nothing'
    render(<SessionsPage />)
    expect(screen.getByText('No sessions match.')).toBeInTheDocument()
    cleanup()
    setList({ sessions: [], total: 0 })
    nav.query = 'agent=travel'
    render(<SessionsPage />)
    expect(screen.getByText('No sessions match.')).toBeInTheDocument()
  })

  it('says how a session starts when there is none', () => {
    setList({ sessions: [], total: 0 })
    nav.query = 'q=kyoto'
    render(<SessionsPage />)
    expect(screen.getByText('No sessions yet. They show up here when a client sends its first message.')).toBeInTheDocument()
  })
})
