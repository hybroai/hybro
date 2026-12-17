import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'

const nav = vi.hoisted(() => ({
  query: '',
  replace: vi.fn(),
  push: vi.fn(),
}))
const data = vi.hoisted(() => ({
  sessions: [] as Record<string, unknown>[],
  hasMore: false,
  placeholder: false,
  clients: [] as Record<string, unknown>[],
  calls: [] as { userId: string; enabled: boolean; clientIds?: readonly string[] }[],
}))

vi.mock('next/navigation', () => ({
  useSearchParams: () => new URLSearchParams(nav.query),
  usePathname: () => '/sessions',
  useRouter: () => ({ replace: nav.replace, push: nav.push }),
}))
vi.mock('next/link', () => ({
  default: ({ children, href, ...props }: React.ComponentProps<'a'>) => <a href={String(href)} {...props}>{children}</a>,
}))
vi.mock('@/lib/auth', () => ({ useUser: () => ({ user: { id: 'u' }, isLoaded: true, isSignedIn: true }) }))
vi.mock('@/hooks/useSessions', () => ({
  useSessions: (options: { userId: string; enabled: boolean; clientIds?: readonly string[] }) => {
    data.calls.push(options)
    return {
      data: { sessions: data.sessions, has_more: data.hasMore },
      isLoading: false,
      isError: false,
      isSuccess: true,
      isPlaceholderData: data.placeholder,
      refetch: vi.fn(),
    }
  },
}))
vi.mock('@/hooks/useClients', () => ({
  useClients: () => ({ data: { clients: data.clients }, isLoading: false, isError: false }),
}))

import { SessionsTablePage } from '@/components/sessions/session-table'
import { SESSION_LIST_QUERY_STORAGE_KEY } from '@/lib/session-list-state'

const summary = (id: string, title: string | null, label: string | null, state: string, updated: string) => ({
  session_id: id, client_label: label, client: { client_id: 'client_ci', name: 'CI bot', has_token: true }, title, agents: [{ agent_id: 'travel', name: 'Travel Planner Agent' }], state,
  paused_agent_id: null, conversation_id: `conv-${id}`, opened_at: updated, last_activity_at: updated, closed_at: null,
})

const clientView = (id: string, name: string) => ({
  client_id: id, name, has_token: true, answer_grant: false, token_last4: '1234', created_at: '2026-10-01T00:00:00Z',
  last_used_at: null, last_used_via: null, revoked_at: null, managed: false,
})

beforeEach(() => {
  nav.query = ''
  data.hasMore = false
  data.placeholder = false
  data.clients = []
  data.calls = []
  nav.replace.mockReset()
  nav.push.mockReset()
  data.sessions = [
    summary('a', 'Generate a travel plan', 'Northside buyer agent', 'waiting_on_owner', '2026-10-14T21:16:00Z'),
    summary('b', 'Weather in Kyoto', 'Blossom Lettings client', 'completed', '2026-10-15T09:47:00Z'),
    summary('c', null, 'Blossom Lettings client', 'closed', '2026-09-02T10:00:00Z'),
  ]
})
afterEach(cleanup)

function rows() {
  const [, ...body] = within(screen.getByRole('table', { name: 'Inbox' })).getAllByRole('row')
  return body.map(row => within(row).queryByRole('link')?.textContent)
}

describe('SessionsTablePage', () => {
  it('lists sessions as tickets with name, status, client, and times', () => {
    render(<SessionsTablePage />)

    expect(screen.getByRole('heading', { level: 1, name: 'Inbox' })).toBeInTheDocument()
    for (const name of ['Name', 'Status', 'Client', 'Created', 'Updated']) {
      expect(screen.getByRole('columnheader', { name: new RegExp(name) })).toBeInTheDocument()
    }
    expect(rows()).toEqual(['Weather in Kyoto', 'Generate a travel plan', 'Untitled session'])
    const first = screen.getAllByRole('row')[1]
    expect(within(first).getAllByText('CI bot').length).toBeGreaterThan(0)
    expect(within(first).getAllByTitle('Name the client gave; not verified')[0]).toHaveTextContent('Blossom Lettings client')
    expect(within(first).getByText('Completed')).toBeInTheDocument()
    expect(screen.getByText('3 sessions')).toBeInTheDocument()
    expect(document.body.textContent).not.toMatch(/[一-鿿]/)
  })

  it('applies filters and sort from the URL', () => {
    nav.query = 'status=waiting_on_owner,closed&sort=name&dir=asc'
    render(<SessionsTablePage />)
    expect(rows()).toEqual(['Generate a travel plan', 'Untitled session'])
    expect(screen.getByText('2 of 3 sessions')).toBeInTheDocument()
    expect(screen.getByRole('columnheader', { name: /Name/ })).toHaveAttribute('aria-sort', 'ascending')
  })

  it('writes search text to the URL', () => {
    render(<SessionsTablePage />)
    fireEvent.change(screen.getByRole('searchbox', { name: 'Search sessions' }), { target: { value: 'kyoto' } })
    expect(nav.replace).toHaveBeenCalledWith('/sessions?q=kyoto', { scroll: false })
  })

  it('sorts by a column header and flips direction on the second click', () => {
    nav.query = 'sort=created'
    render(<SessionsTablePage />)
    fireEvent.click(within(screen.getByRole('columnheader', { name: /Created/ })).getByRole('button', { name: /Created/ }))
    expect(nav.replace).toHaveBeenCalledWith('/sessions?sort=created&dir=asc', { scroll: false })
  })

  it('filters a column from its menu', async () => {
    render(<SessionsTablePage />)
    await userEvent.click(screen.getByRole('button', { name: 'Filter by status' }))
    await userEvent.click(screen.getByRole('menuitemcheckbox', { name: 'Needs you' }))
    expect(nav.replace).toHaveBeenCalledWith('/sessions?status=waiting_on_owner', { scroll: false })
  })

  it('shows the client and the label it gave beside it, marked as given', () => {
    render(<SessionsTablePage />)
    const row = screen.getByRole('link', { name: 'Weather in Kyoto' }).closest('tr')!
    expect(within(row).getAllByText('CI bot').length).toBeGreaterThan(0)
    const label = within(row).getAllByTitle('Name the client gave; not verified')[0]
    expect(label).toHaveTextContent('Blossom Lettings client')
  })

  it('offers each client once in the client filter and filters by its id', async () => {
    data.sessions = [...data.sessions, { ...summary('d', 'Unsigned', 'CI bot', 'completed', '2026-10-15T10:00:00Z'), client: { client_id: 'no_token', name: 'No token', has_token: false } }]
    render(<SessionsTablePage />)
    await userEvent.click(screen.getByRole('button', { name: 'Filter by client' }))
    expect(screen.getAllByRole('menuitemcheckbox').map(item => item.textContent)).toEqual(['CI bot', 'No token'])
    await userEvent.click(screen.getByRole('menuitemcheckbox', { name: 'No token' }))
    expect(nav.replace).toHaveBeenCalledWith('/sessions?client=no_token', { scroll: false })
  })

  it('opens filtered to one client from a link', () => {
    data.sessions = [...data.sessions, { ...summary('d', 'Unsigned', 'CI bot', 'completed', '2026-10-15T10:00:00Z'), client: { client_id: 'no_token', name: 'No token', has_token: false } }]
    nav.query = 'client=no_token'
    render(<SessionsTablePage />)
    // A label that claims to be the CI bot does not put the session under it.
    expect(rows()).toEqual(['Unsigned'])
  })

  it('explains an empty result and clears the filters', () => {
    nav.query = 'q=nothing-matches&sort=name'
    render(<SessionsTablePage />)
    expect(screen.getByText('No sessions match these filters.')).toBeInTheDocument()
    fireEvent.click(screen.getAllByRole('button', { name: 'Clear filters' })[0])
    expect(nav.replace).toHaveBeenCalledWith('/sessions?sort=name', { scroll: false })
  })

  it('opens a ticket when its row is clicked and remembers the list view', () => {
    nav.query = 'status=completed'
    render(<SessionsTablePage />)
    fireEvent.click(screen.getAllByRole('row')[1])
    expect(nav.push).toHaveBeenCalledWith('/sessions/b')
    expect(window.sessionStorage.getItem(SESSION_LIST_QUERY_STORAGE_KEY)).toBe('status=completed')
  })

  it('explains how sessions start when there are none', () => {
    data.sessions = []
    render(<SessionsTablePage />)
    expect(screen.getByText(/No sessions yet/)).toBeInTheDocument()
  })
})

describe('SessionsTablePage client filter on the server', () => {
  it('asks the server for the clients in the URL, and for every session without', () => {
    nav.query = 'client=client_ci&client=no_token'
    render(<SessionsTablePage />)
    expect(data.calls.at(-1)?.clientIds).toEqual(['client_ci', 'no_token'])
    cleanup()

    nav.query = ''
    render(<SessionsTablePage />)
    expect(data.calls.at(-1)?.clientIds).toEqual([])
  })

  it('asks the server for a client repeated in the URL once', () => {
    nav.query = 'client=client_ci&client=no_token&client=client_ci'
    render(<SessionsTablePage />)
    expect(data.calls.at(-1)?.clientIds).toEqual(['client_ci', 'no_token'])
  })

  it('counts a client repeated in the URL once toward the 100', async () => {
    data.clients = [clientView('client_ops', 'Ops bot')]
    const ids = Array.from({ length: 99 }, (_, index) => `client_${String(index).padStart(3, '0')}`)
    nav.query = [...ids, 'client_000'].map(id => `client=${id}`).join('&')
    render(<SessionsTablePage />)
    await userEvent.click(screen.getByRole('button', { name: 'Filter by client' }))
    expect(screen.getByRole('menuitemcheckbox', { name: 'Ops bot' })).not.toHaveAttribute('aria-disabled')
  }, 20_000)

  it('offers the owner\'s clients that no loaded session has, and No token', async () => {
    data.clients = [clientView('client_ci', 'CI bot'), clientView('hybro_orchestrator', 'Hybro Orchestrator Agent'), clientView('client_ops', 'Ops bot')]
    nav.query = 'client=client_gone'
    render(<SessionsTablePage />)
    await userEvent.click(screen.getByRole('button', { name: 'Filter by client' }))
    expect(screen.getAllByRole('menuitemcheckbox').map(item => item.textContent)).toEqual([
      'CI bot', 'client_gone', 'Hybro Orchestrator Agent', 'No token', 'Ops bot',
    ])
    await userEvent.click(screen.getByRole('menuitemcheckbox', { name: 'Ops bot' }))
    expect(nav.replace).toHaveBeenCalledWith('/sessions?client=client_gone&client=client_ops', { scroll: false })
  })

  it('disables the unchecked clients once 100 are checked', async () => {
    data.clients = [clientView('client_ops', 'Ops bot')]
    nav.query = Array.from({ length: 100 }, (_, index) => `client=client_${String(index).padStart(3, '0')}`).join('&')
    render(<SessionsTablePage />)
    await userEvent.click(screen.getByRole('button', { name: 'Filter by client' }))
    expect(screen.getByRole('menuitemcheckbox', { name: 'Ops bot' })).toHaveAttribute('aria-disabled', 'true')
    expect(screen.getByRole('menuitemcheckbox', { name: 'client_000' })).not.toHaveAttribute('aria-disabled')
    // The menu holds 102 items.
  }, 20_000)

  it('says no session matches when the server lists none for a client filter', () => {
    data.sessions = []
    nav.query = 'client=client_ops'
    render(<SessionsTablePage />)
    expect(screen.getByText('No sessions match these filters.')).toBeInTheDocument()
    expect(screen.queryByText(/No sessions yet/)).not.toBeInTheDocument()
  })

  it('still explains how sessions start when only a search is typed', () => {
    data.sessions = []
    nav.query = 'q=kyoto'
    render(<SessionsTablePage />)
    expect(screen.getByText(/No sessions yet/)).toBeInTheDocument()
  })

  it('says the list holds the 100 most recently active sessions when there are more', () => {
    data.hasMore = true
    render(<SessionsTablePage />)
    expect(screen.getByText(/Showing the 100 most recently active sessions, plus those waiting on you\./)).toBeInTheDocument()
    expect(screen.getByText(/Filter by client to narrow the list\./)).toBeInTheDocument()
    cleanup()

    nav.query = 'client=client_ci'
    render(<SessionsTablePage />)
    expect(screen.getByText(/Showing the 100 most recently active sessions/)).toBeInTheDocument()
    expect(screen.queryByText(/Filter by client to narrow the list/)).not.toBeInTheDocument()
    expect(screen.getByText(/3 of 3 sessions/)).toBeInTheDocument()
  })

  it('shows loading rows, not an empty result, while a client filter loads', () => {
    data.placeholder = true
    data.hasMore = true
    nav.query = 'client=client_ops'
    render(<SessionsTablePage />)
    expect(screen.queryByText('No sessions match these filters.')).not.toBeInTheDocument()
    expect(rows()).toHaveLength(5)
    expect(screen.queryByText(/of 3 sessions/)).not.toBeInTheDocument()
    expect(screen.queryByText(/Showing the 100/)).not.toBeInTheDocument()
  })
})

describe('SessionsTablePage URL updates', () => {
  it('keeps an earlier filter when the next change comes before the re-render', async () => {
    render(<SessionsTablePage />)
    await userEvent.click(screen.getByRole('button', { name: 'Filter by status' }))
    await userEvent.click(screen.getByRole('menuitemcheckbox', { name: 'Needs you' }))
    await userEvent.keyboard('{Escape}')
    // The mocked router never updates the URL, like a replace still in flight.
    fireEvent.change(screen.getByRole('searchbox', { name: 'Search sessions' }), { target: { value: 'kyoto' } })
    expect(nav.replace).toHaveBeenLastCalledWith('/sessions?q=kyoto&status=waiting_on_owner', { scroll: false })
  })
})
