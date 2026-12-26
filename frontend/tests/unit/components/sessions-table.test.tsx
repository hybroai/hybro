import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import type { SessionSummary } from '@/lib/api/session'
import type { SessionList } from '@/hooks/useSessions'

vi.mock('next/link', () => ({
  default: ({ children, href, prefetch: _prefetch, ...props }: React.ComponentProps<'a'> & { prefetch?: boolean }) => <a href={String(href)} {...props}>{children}</a>,
}))
vi.mock('@/components/sessions/session-pane', () => ({ SessionPane: ({ sessionId }: { sessionId: string }) => <p>{`Pane of ${sessionId}`}</p> }))

import { RecentSessions } from '@/components/sessions/recent-sessions'
import { SessionsTable } from '@/components/sessions/sessions-table'

const session = (id: string, day: number, state: SessionSummary['state'] = 'completed'): SessionSummary => ({
  session_id: id, client_label: null, client: { client_id: 'client_ci', name: 'CI bot', has_token: true }, title: `Session ${id}`, agents: [], state,
  reason: null, paused_agent_id: null, conversation_id: null, opened_at: `2026-10-${day}T10:00:00Z`, last_activity_at: `2026-10-${day}T10:00:00Z`,
  closed_at: null, total_steps: 0, steps: [],
})
// As the backend sends them: one that waits for the owner first, however old it is.
const SESSIONS = [session('waiting', 10, 'waiting_on_owner'), session('new', 15), session('old', 12, 'failed')]
const list = (more: Partial<Record<keyof SessionList, unknown>> = {}) => ({
  sessions: SESSIONS, total: 3, hasNextPage: false, isPending: false, isError: false, isFetchingNextPage: false, isFetchNextPageError: false,
  dataUpdatedAt: Date.parse('2026-10-15T12:00:00Z'), data: {}, refetch: vi.fn(), showMore: vi.fn(), ...more,
}) as unknown as SessionList
const names = () => screen.getAllByRole('link', { name: /^Session/ }).map(link => link.textContent)

afterEach(cleanup)

describe('SessionsTable', () => {
  const show = (value: SessionList) => render(<SessionsTable list={value} empty="None here." focusFallback={() => null} />)

  it('without an order of its own shows the last active first, and its titles do not sort', () => {
    show(list())
    expect(names()).toEqual(['Session new', 'Session old', 'Session waiting'])
    expect(screen.getAllByRole('columnheader').map(cell => cell.textContent)).toEqual(['Session', 'Client', 'Status', 'Messages sent', 'Last activity'])
    for (const header of screen.getAllByRole('columnheader')) expect(within(header).queryByRole('button')).toBeNull()
  })

  it('shows the next ones on demand, and says what a failed read is', async () => {
    const more = list({ hasNextPage: true, total: 250, isFetchNextPageError: true })
    show(more)
    expect(screen.getByRole('alert')).toHaveTextContent("Older sessions couldn't load. Try again.")
    await userEvent.click(screen.getByRole('button', { name: 'Show 100 more' }))
    expect(more.showMore).toHaveBeenCalledTimes(1)
    cleanup()

    const failed = list({ sessions: [], data: undefined, isError: true })
    show(failed)
    expect(screen.queryByText('None here.')).toBeNull()
    await userEvent.click(within(screen.getByRole('alert')).getByRole('button', { name: 'Retry' }))
    expect(failed.refetch).toHaveBeenCalledTimes(1)
  })

  it('shows the text of its page when there is none, and not while it loads', () => {
    show(list({ sessions: [], total: 0 }))
    expect(screen.getByText('None here.')).toBeInTheDocument()
    cleanup()
    show(list({ sessions: [], isPending: true, data: undefined }))
    expect(screen.queryByText('None here.')).toBeNull()
  })

  it('opens a session beside it, and gives the focus back to its name', async () => {
    show(list())
    await userEvent.click(screen.getByRole('button', { name: 'Quickview of Session old' }))
    const pane = screen.getByRole('dialog', { name: 'Session Session old' })
    expect(pane).toHaveTextContent('2 of 3')
    expect(pane).toHaveTextContent('Pane of old')
    await userEvent.click(within(pane).getByRole('button', { name: 'Next' }))
    expect(screen.getByRole('dialog')).toHaveTextContent('Pane of waiting')
    await userEvent.keyboard('{Escape}')
    expect(screen.getByRole('link', { name: 'Session waiting' })).toHaveFocus()
  })
})

describe('RecentSessions', () => {
  it('shows up to four, the last active first, with their status', () => {
    render(<RecentSessions list={list({ sessions: [...SESSIONS, session('b', 11), session('a', 9)] })} />)
    const items = within(screen.getByRole('region', { name: 'Recent sessions' })).getAllByRole('listitem')
    expect(items.map(item => item.textContent)).toEqual(['Session newCompleted', 'Session oldFailed', 'Session bCompleted', 'Session waitingNeeds approval'])
    expect(within(items[0]).getByRole('link')).toHaveAttribute('href', '/sessions/new')
  })

  it('is left out without any, and says when it loads or could not', () => {
    const { rerender, container } = render(<RecentSessions list={list({ sessions: [] })} />)
    expect(container).toBeEmptyDOMElement()
    rerender(<RecentSessions list={list({ sessions: [], data: undefined, isPending: true })} />)
    expect(screen.getByRole('status', { name: 'Loading sessions' })).toBeInTheDocument()
    rerender(<RecentSessions list={list({ sessions: [], data: undefined, isError: true })} />)
    expect(screen.getByRole('alert')).toHaveTextContent("Sessions couldn't load.")
    // A failed refresh keeps them.
    rerender(<RecentSessions list={list({ isError: true })} />)
    expect(screen.queryByText("Sessions couldn't load.")).toBeNull()
    expect(names()).toHaveLength(3)
  })
})
