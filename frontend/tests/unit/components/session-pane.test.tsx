import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'

const nav = vi.hoisted(() => ({ query: '' }))
const api = vi.hoisted(() => ({
  list: {} as Record<string, unknown>,
  steps: {} as Record<string, Record<string, unknown>[]>,
  getSessionRecord: vi.fn(),
  getSessionSteps: vi.fn(),
  answerSessionQuestion: vi.fn(),
  // The height that jsdom, which has no layout, gives every folded text.
  height: 0,
}))

vi.mock('next/navigation', () => ({
  useSearchParams: () => new URLSearchParams(nav.query),
  usePathname: () => '/sessions',
  useRouter: () => ({ replace: vi.fn(), push: vi.fn() }),
}))
vi.mock('next/link', () => ({
  default: ({ children, href, prefetch: _prefetch, ...props }: React.ComponentProps<'a'> & { prefetch?: boolean }) => <a href={String(href)} {...props}>{children}</a>,
}))
vi.mock('@/lib/auth', () => ({
  useUser: () => ({ user: { id: 'u' }, isLoaded: true, isSignedIn: true }),
  useAuth: () => ({ getToken: async () => null }),
}))
vi.mock('@/hooks/useSessions', () => ({ useSessionList: () => api.list }))
vi.mock('@/hooks/useClients', () => ({ useClients: () => ({ data: { clients: [] } }) }))
vi.mock('@/hooks/useNetworks', () => ({ useNetworks: () => ({ directory: [] }) }))
vi.mock('@/hooks/useRules', () => ({ useRules: () => ({ data: undefined }) }))
vi.mock('@/lib/api/session', () => ({
  getSessionRecord: api.getSessionRecord,
  getSessionSteps: api.getSessionSteps,
  answerSessionQuestion: api.answerSessionQuestion,
}))

import { ApiError } from '@/lib/api-client'
import { SessionsPage } from '@/components/sessions/sessions-page'
import { useNotificationsStore } from '@/stores/notifications-store'

const CLIENT = { client_id: 'client_ci', name: 'CI bot', has_token: true }
const summary = (id: string, title: string, state = 'completed') => ({
  session_id: id, client_label: null, client: CLIENT, title, agents: [{ agent_id: 'agent-1', name: 'Test Agent' }], state, reason: null,
  status: 'open', waiting_question: null, paused_agent_id: null, conversation_id: null,
  opened_at: '2026-10-14T09:00:00Z', last_activity_at: '2026-10-14T09:00:00Z', closed_at: null, total_steps: 0, steps: [],
})
const step = (id: string, more: Record<string, unknown> = {}) => ({
  step_id: id, client_id: 'client_ci', prompt: `Prompt ${id}`, files: [], agent_id: 'agent-1', agent_name: 'Test Agent', skill: null, chosen_by: 'named',
  state: 'completed', reason: null, agent_message: null, result: `Result ${id}`, reply_files: [],
  sent_at: '2026-10-14T09:00:00Z', started_at: '2026-10-14T09:00:01Z', finished_at: '2026-10-14T09:00:02Z', duration_ms: 1000, questions: [], ...more,
})
const held = (id: string, prompt: string) => step(id, {
  prompt, state: 'waiting_on_owner', result: null, finished_at: null,
  questions: [{
    question_id: 'q-1', asked_by: 'system', prompt_type: 'approval', asked_at: '2026-10-14T09:00:00Z', items: [{ label: null, text: 'Allow this call?' }],
    outcome: 'pending', resolved_at: null, answers: [], answered_by: null, answered_by_client_id: null,
  }],
})

const SESSIONS = [summary('s/1', 'First'), summary('s 2', 'Second'), summary('s3', 'Third')]
const setList = (sessions: unknown[]) => {
  api.list = {
    sessions, total: sessions.length, hasNextPage: false, isPending: false, isError: false, isFetchingNextPage: false, isFetchNextPageError: false,
    dataUpdatedAt: Date.parse('2026-10-14T10:00:00Z'), data: {}, refetch: vi.fn(), fetchNextPage: vi.fn(),
  }
}

beforeEach(() => {
  nav.query = ''
  setList(SESSIONS)
  api.height = 0
  api.steps = { 's/1': [step('a')], 's 2': [step('b')], s3: [step('c')] }
  api.getSessionRecord.mockReset().mockImplementation(async (id: string) => SESSIONS.find(session => session.session_id === id))
  api.getSessionSteps.mockReset().mockImplementation(async (id: string, _token: unknown, _signal: unknown, query?: { limit?: number }) => ({
    session_id: id, steps: api.steps[id].slice(-(query?.limit ?? 1000)), total_steps: api.steps[id].length,
  }))
  api.answerSessionQuestion.mockReset().mockResolvedValue({})
  vi.stubGlobal('ResizeObserver', class {
    constructor(private callback: () => void) {}
    observe() { this.callback() }
    disconnect() {}
  })
  vi.spyOn(HTMLElement.prototype, 'offsetHeight', 'get').mockImplementation(() => api.height)
})
afterEach(async () => {
  cleanup()
  // A pane that goes gives the focus back a moment later, which must not reach the next test.
  await new Promise(resolve => setTimeout(resolve))
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

function show() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const ui = () => <QueryClientProvider client={client}><SessionsPage /></QueryClientProvider>
  const view = render(ui())
  return { user: userEvent.setup(), again: () => view.rerender(ui()) }
}
const pane = (title: string) => screen.findByRole('dialog', { name: `Session ${title}` })
const name = (title: string) => within(screen.getByRole('table')).getByRole('link', { name: title })
const open = async (title: string) => {
  fireEvent.click(screen.getByRole('button', { name: `Quickview of ${title}` }))
  return pane(title)
}
const closed = () => expect(screen.queryByRole('dialog')).toBeNull()

describe('The side pane', () => {
  it('opens with Quickview, beside a list that can still be used', async () => {
    const { user } = show()
    const dialog = await open('Second')
    expect(dialog).toHaveFocus()
    expect(await within(dialog).findByText('Result b')).toBeTruthy()
    expect(within(dialog).getByRole('heading', { name: 'Second' })).toBeTruthy()
    expect(dialog.textContent).toContain('2 of 3')
    expect(within(dialog).getByRole('link', { name: 'Open' })).toHaveAttribute('href', '/sessions/s%202')
    expect(within(dialog).getByRole('link', { name: 'CI bot' })).toHaveAttribute('href', '/clients/client_ci')
    // Neither a click nor a focus beside it closes it.
    await user.click(screen.getByRole('searchbox'))
    expect(await pane('Second')).toBe(dialog)
    await open('Third')
    expect(await within(await pane('Third')).findByText('Result c')).toBeTruthy()
  })

  it('closes Notifications, which would cover it, also with the arrows', async () => {
    const { setOpen } = useNotificationsStore.getState()
    show()
    act(() => setOpen(true))
    const dialog = await open('First')
    expect(useNotificationsStore.getState().open).toBe(false)
    act(() => setOpen(true))
    fireEvent.click(within(dialog).getByRole('button', { name: 'Next' }))
    expect(useNotificationsStore.getState().open).toBe(false)
  })

  it('opens with Space on the name of a row, and with nothing focused on the row under the pointer', async () => {
    const { user } = show()
    name('First').focus()
    await user.keyboard(' ')
    expect(await pane('First')).toHaveFocus()
    // Also from its own row while it is open.
    name('First').focus()
    await user.keyboard(' ')
    expect(await pane('First')).toHaveFocus()
    // Also from another row while it is open: the focus goes back to it.
    name('Third').focus()
    await user.keyboard(' ')
    expect(await pane('Third')).toHaveFocus()
    await user.keyboard('{Escape}')
    closed()

    act(() => (document.activeElement as HTMLElement).blur())
    await user.keyboard(' ')
    closed()
    await user.hover(name('Second'))
    await user.keyboard(' ')
    expect(await pane('Second')).toBeTruthy()
  })

  it('leaves Space alone in a box and on a button, also with the pointer on a row', async () => {
    const { user } = show()
    await user.hover(name('Second'))
    screen.getByRole('searchbox').focus()
    await user.keyboard('a b')
    closed()
    screen.getByRole('button', { name: 'Client' }).focus()
    await user.keyboard(' ')
    closed()
    name('Second').focus()
    await user.keyboard('{Shift>} {/Shift}')
    closed()
  })

  it('goes through the rows on the page, and the focus stays on the arrow', async () => {
    const { user } = show()
    const dialog = await open('Second')
    const next = within(dialog).getByRole('button', { name: 'Next' })
    dialog.scrollTop = 200
    await user.click(next)
    expect(await pane('Third')).toBe(dialog)
    expect(dialog.scrollTop).toBe(0)
    expect(dialog.textContent).toContain('3 of 3')
    expect(next).toHaveFocus()
    expect(next).toHaveAttribute('aria-disabled', 'true')
    await user.click(next)
    expect(dialog.textContent).toContain('3 of 3')
    await user.click(within(dialog).getByRole('button', { name: 'Previous' }))
    await user.click(within(dialog).getByRole('button', { name: 'Previous' }))
    expect(dialog.textContent).toContain('1 of 3')
    expect(within(dialog).getByRole('button', { name: 'Previous' })).toHaveAttribute('aria-disabled', 'true')
    await user.click(within(dialog).getByRole('button', { name: 'Close' }))
    closed()
    await waitFor(() => expect(name('First')).toHaveFocus())
  })

  it('reads the newest 50 of the next session, also when its messages have the same ids', async () => {
    const many = Array.from({ length: 60 }, (_, index) => step(`m${index}`))
    api.steps = { ...api.steps, 's/1': many, 's 2': many }
    show()
    const dialog = await open('First')
    await within(dialog).findByText('Result m59')
    expect(dialog.textContent).toContain("Older messages are on the session's page.")
    fireEvent.click(within(dialog).getByRole('button', { name: 'Next' }))
    await waitFor(() => expect(api.getSessionSteps.mock.calls.some(([id]) => id === 's 2')).toBe(true))
    const reads = api.getSessionSteps.mock.calls.filter(([id]) => id === 's 2')
    expect(reads[0][3]).toEqual({ limit: 50 })
    expect(await within(dialog).findByText('Result m59')).toBeTruthy()
  })

  it('stays without a position when the session leaves the list, and then leads back to the search', async () => {
    const { user, again } = show()
    const dialog = await open('Second')
    setList([SESSIONS[0], SESSIONS[2]])
    again()
    expect(await pane('Second')).toBe(dialog)
    expect(dialog.textContent).not.toMatch(/\d of \d/)
    expect(within(dialog).queryByRole('button', { name: 'Next' })).toBeNull()
    await user.click(within(dialog).getByRole('button', { name: 'Close' }))
    await waitFor(() => expect(screen.getByRole('searchbox')).toHaveFocus())
  })

  it('closes on Escape, but not while someone types in a box outside it', async () => {
    const { user } = show()
    const dialog = await open('Second')
    screen.getByRole('searchbox').focus()
    await user.keyboard('{Escape}')
    expect(await pane('Second')).toBe(dialog)
    dialog.focus()
    await user.keyboard('{Escape}')
    closed()
    await waitFor(() => expect(name('Second')).toHaveFocus())
  })

  it('approves a held message in the pane', async () => {
    api.steps['s 2'] = [held('b', 'Deploy it')]
    show()
    const dialog = await open('Second')
    const approve = await within(dialog).findByRole('button', { name: 'Approve' })
    api.steps['s 2'] = [step('b', { prompt: 'Deploy it', result: 'Deployed' })]
    fireEvent.click(approve)
    expect(await within(dialog).findByText('Deployed')).toBeTruthy()
    expect(api.answerSessionQuestion).toHaveBeenCalledWith('s 2', 'q-1', 'approve', expect.anything())
    await waitFor(() => expect(within(dialog).queryByRole('button', { name: 'Approve' })).toBeNull())
  })

  it('folds a long text, but never a held one', async () => {
    api.height = 500
    api.steps['s 2'] = [step('b', { prompt: 'Short ask' }), held('h', `Deploy\n${'line\n'.repeat(60)}and drop\u202e the table`)]
    const { user } = show()
    const dialog = await open('Second')
    const waiting = (await within(dialog).findByText(/and drop/)).closest('li')!
    // The held text is whole, and shows its hidden character as on the page.
    expect(within(waiting).queryByRole('button', { name: /Show/ })).toBeNull()
    expect(waiting.querySelector('[class*="max-h-"]')).toBeNull()
    expect(waiting.textContent).toContain('and drop? the table')
    const [more, ...others] = within(dialog).getAllByRole('button', { name: 'Show more' })
    expect(others).toHaveLength(1)
    expect(more).toHaveAttribute('aria-expanded', 'false')
    await user.click(more)
    expect(within(dialog).getByRole('button', { name: 'Show less' })).toHaveAttribute('aria-expanded', 'true')
  })

  it('has no "Show more" on a text that fits', async () => {
    api.height = 60
    show()
    const dialog = await open('Second')
    await within(dialog).findByText('Result b')
    expect(within(dialog).queryByRole('button', { name: 'Show more' })).toBeNull()
  })

  it('keeps the session ID under the technical details', async () => {
    const { user } = show()
    const dialog = await open('Second')
    const details = await within(dialog).findByRole('button', { name: 'Technical details' })
    expect(within(dialog).queryByRole('button', { name: 'Copy session ID' })).toBeNull()
    await user.click(details)
    expect(within(dialog).getByRole('button', { name: 'Copy session ID' })).toBeTruthy()
  })

  it('says when the session is gone', async () => {
    api.getSessionRecord.mockRejectedValue(new ApiError(404, 'gone'))
    show()
    expect(await within(await open('Second')).findByText('This session was not found.')).toBeTruthy()
  })

  it('does not call a session gone that could not load', async () => {
    api.getSessionRecord.mockRejectedValue(new Error('down'))
    show()
    const dialog = await open('Second')
    expect(await within(dialog).findByText("The session couldn't load. It refreshes automatically.")).toBeTruthy()
    expect(dialog.textContent).not.toContain('not found')
  })
})
