import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '../../utils/test-utils'
import { useQueryClient } from '@tanstack/react-query'
import userEvent from '@testing-library/user-event'
import { stubFetchWithoutSignal } from '../../utils/fetch-without-signal'
import { arrive, navigate } from '../../utils/navigation'
import { BILLING, FINANCE, serveGroups, WEATHER } from '../../utils/serve-groups'

const NOW = Date.parse('2026-12-26T10:00:00Z')
const nav = vi.hoisted(() => ({ query: '', replace: vi.fn(), push: vi.fn() }))
const data = vi.hoisted(() => ({ usage: {} as Record<string, unknown>, list: {} as Record<string, unknown>, asked: [] as { enabled: boolean; filters: Record<string, unknown> }[] }))
vi.mock('next/navigation', () => ({
  useSearchParams: () => new URLSearchParams(nav.query),
  usePathname: () => '/groups',
  useRouter: () => nav,
}))
vi.mock('next/link', () => ({
  default: ({ children, href, prefetch: _prefetch, ...props }: React.ComponentProps<'a'> & { prefetch?: boolean }) => <a href={String(href)} {...props}>{children}</a>,
}))
vi.mock('@/lib/config', () => ({ publicConfig: () => ({ api_base_url: 'https://hybro.example', api_prefix: '/api/v1', inspection_timeout_ms: 30_000 }) }))
const auth = vi.hoisted(() => ({ userId: 'owner', user: { id: 'owner' }, isLoaded: true, isSignedIn: true, getToken: async () => null }))
vi.mock('@/lib/auth', async original => ({ ...await original<typeof import('@/lib/auth')>(), useUser: () => auth, useAuth: () => auth }))
vi.mock('@/hooks/useSessionUsage', () => ({ useSessionUsage: () => data.usage }))
vi.mock('@/hooks/useSessions', () => ({
  useSessionList: (asked: { enabled: boolean; filters: Record<string, unknown> }) => {
    data.asked.push(asked)
    return asked.enabled ? data.list : { ...data.list, sessions: [], data: undefined, isPending: true }
  },
}))

import { GroupsPage } from '@/components/groups/groups-page'
import { useNotificationsStore } from '@/stores/notifications-store'
import { useRoomUiStore } from '@/stores/room-ui-store'

const session = (index: number) => ({
  session_id: `s${index}`, client_label: null, client: { client_id: 'c', name: 'CI', has_token: true }, title: `Release ${index}`, agents: [], state: 'completed', reason: null,
  paused_agent_id: null, conversation_id: null, opened_at: '2026-12-26T09:00:00Z', last_activity_at: `2026-12-26T09:3${index}:00Z`, closed_at: null, total_steps: 1, steps: [],
})
const setUsage = (more: Record<string, unknown> = {}) => {
  data.usage = { data: { agents: [{ agent_id: 'b/1', last_session_at: '2026-12-26T09:54:00Z' }] }, dataUpdatedAt: NOW, isError: false, refetch: vi.fn(), ...more }
}

beforeEach(() => {
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
  nav.query = ''
  data.asked = []
  data.list = { sessions: Array.from({ length: 5 }, (_, index) => session(index)), total: 5, data: {}, dataUpdatedAt: NOW, isPending: false, isError: false }
  setUsage()
  stubFetchWithoutSignal()
})
afterEach(async () => {
  cleanup()
  await arrive()
  nav.replace.mockReset()
  vi.clearAllMocks()
  vi.unstubAllGlobals()
})

const table = () => screen.getByRole('table', { name: 'Groups' })
const heads = () => within(table()).getAllByRole('columnheader').map(cell => cell.textContent)
const names = () => within(table()).queryAllByRole('link').map(link => link.textContent)
const cells = (name: string) => within(screen.getByRole('link', { name }).closest('tr')!).getAllByRole('cell').slice(1).map(cell => cell.textContent)
const loaded = () => screen.findByRole('link', { name: 'Finance' })
const detail = (pane: HTMLElement, term: string) => within(pane).getByText(term).nextElementSibling

describe('the list of groups', () => {
  it('shows each group in the stored order, with its size, agents and last use', async () => {
    serveGroups()
    render(<GroupsPage />)
    expect(screen.getByRole('heading', { level: 1, name: 'Groups' })).toBeInTheDocument()
    expect(screen.getByText('Sets of agents. A client or a chat can use a whole group.')).toBeInTheDocument()
    expect(await loaded()).toHaveAttribute('href', '/groups/g%201')
    expect(heads()).toEqual(['Group', 'Size', 'Agents', 'Last used'])
    expect(names()).toEqual(['Finance', 'Travel', 'Empty'])
    expect(cells('Finance')).toEqual(['3 agents', 'Weather Agent, Removed agent, Billing Agent', '6 min ago'])
    expect(cells('Travel')).toEqual(['1 agent', 'Weather Agent', 'Not in the last 30 days'])
    expect(cells('Empty')).toEqual(['No agents', '', 'Not in the last 30 days'])
    expect(screen.getByRole('status')).toHaveTextContent('3 groups')
  })

  it('leaves the last use empty while it loads, and out when it could not', async () => {
    serveGroups()
    setUsage({ data: undefined })
    const { rerender } = render(<GroupsPage />)
    await loaded()
    expect(cells('Finance').at(-1)).toBe('')
    setUsage({ data: undefined, isError: true })
    rerender(<GroupsPage />)
    expect(heads()).toEqual(['Group', 'Size', 'Agents'])
    expect(document.body.textContent).not.toContain('30 days')
  })

  it('keeps the search in the address, and clears it', async () => {
    serveGroups()
    nav.replace.mockImplementation(navigate)
    const { unmount } = render(<GroupsPage />)
    await loaded()
    await userEvent.type(screen.getByRole('searchbox', { name: 'Search groups' }), 'billing')
    expect(names()).toEqual(['Finance'])
    expect(nav.replace.mock.lastCall?.[0]).toBe('/groups?q=billing')
    unmount()
    nav.query = 'q=zzz'
    render(<GroupsPage />)
    expect(await screen.findByText('No groups match.')).toBeInTheDocument()
    screen.getByRole('button', { name: 'Clear search' }).focus()
    await userEvent.keyboard('{Enter}')
    expect(nav.replace.mock.lastCall?.[0]).toBe('/groups')
    expect(screen.getByRole('searchbox')).toHaveFocus()
  })

  it.each(['groups', 'agents'] as const)('says when the %s could not load, and reads both again', async what => {
    const state = serveGroups()
    state.failing.add(what)
    render(<GroupsPage />)
    expect(within(table()).getAllByRole('row').length).toBeGreaterThan(1)
    expect(await screen.findByRole('alert')).toHaveTextContent("Groups couldn't load.")
    expect(document.body.textContent).not.toMatch(/secret|No groups/)
    state.failing.clear()
    await userEvent.click(screen.getByRole('button', { name: 'Retry' }))
    await loaded()
    expect(screen.queryByRole('alert')).toBeNull()
    expect(state.reads).toBe(2)
  })

  it('offers the first group, and opens its page once it is made', async () => {
    const state = serveGroups([])
    render(<GroupsPage />)
    const first = (await screen.findByText('No groups yet.')).parentElement!
    await userEvent.click(within(first).getByRole('button', { name: 'Create group' }))
    const window = await screen.findByRole('dialog', { name: 'Create group' })
    await userEvent.type(within(window).getByLabelText('Name'), 'Engineering')
    await userEvent.click(await within(window).findByRole('checkbox', { name: 'Billing Agent' }))
    await userEvent.click(within(window).getByRole('button', { name: 'Create group' }))
    await waitFor(() => expect(nav.push).toHaveBeenCalledWith('/groups/new'))
    expect(state.sent).toEqual([['POST', { owner_id: 'owner', name: 'Engineering', description: '', agents: ['b/1'] }]])
  })

  it('gives the focus back to the button of the window', async () => {
    serveGroups()
    render(<GroupsPage />)
    await loaded()
    await userEvent.click(screen.getByRole('button', { name: 'Create group' }))
    await screen.findByRole('dialog', { name: 'Create group' })
    await userEvent.keyboard('{Escape}')
    expect(screen.getByRole('button', { name: 'Create group' })).toHaveFocus()
  })
})

describe('the map', () => {
  const view = (name: string) => screen.getByRole('radio', { name })
  /** Radix gives the focus back a moment later. */
  const later = () => act(() => new Promise<void>(done => setTimeout(done, 20)))
  const ball = (name: string) => screen.getByRole('button', { name: new RegExp(`^${name}, (group|agent)`) })
  beforeEach(() => {
    vi.stubGlobal('matchMedia', () => ({ matches: true, addEventListener() {}, removeEventListener() {} }))
    Object.assign(SVGElement.prototype, { getComputedTextLength: () => 60 })
    nav.query = 'view=map&q=billing'
    nav.replace.mockImplementation((url: string) => {
      nav.query = url.split('?')[1] ?? ''
      navigate()
    })
  })

  it('is the second view, kept in the address, with every group and agent', async () => {
    nav.query = 'q=billing'
    serveGroups()
    render(<GroupsPage />)
    await loaded()
    expect(view('List')).toBeChecked()
    await userEvent.click(view('Map'))
    expect(nav.replace.mock.lastCall?.[0]).toBe('/groups?q=billing&view=map')
    expect(screen.queryByRole('table')).toBeNull()
    expect(screen.queryByRole('searchbox')).toBeNull()
    for (const name of ['Finance', 'Travel', 'Empty', 'Billing Agent', 'Docs Agent', 'Weather Agent']) expect(ball(name)).toBeInTheDocument()
    expect(screen.getByRole('status')).toHaveTextContent('3 groups')
    await userEvent.click(view('List'))
    expect(nav.replace.mock.lastCall?.[0]).toBe('/groups?q=billing')
    expect(names()).toEqual(['Finance'])
  })

  it('opens a group or an agent beside it, and gives the focus back', async () => {
    serveGroups()
    render(<GroupsPage />)
    await waitFor(() => expect(ball('Finance')).toBeInTheDocument())
    useNotificationsStore.getState().setOpen(true)
    ball('Travel').focus()
    await userEvent.keyboard('{Enter}')
    expect(await screen.findByRole('dialog', { name: 'Group Travel' })).toHaveFocus()
    expect(useNotificationsStore.getState().open).toBe(false)
    // Through all groups, whatever the list searches.
    expect(screen.getByText('2 of 3')).toBeInTheDocument()
    // From a group straight to an agent: another pane, which keeps the focus.
    ball('Docs Agent').focus()
    await userEvent.keyboard('{Enter}')
    const pane = await screen.findByRole('dialog', { name: 'Agent Docs Agent' })
    expect(screen.queryByRole('dialog', { name: 'Group Travel' })).toBeNull()
    await later()
    expect(pane).toHaveFocus()
    expect(screen.getByText('2 of 3')).toBeInTheDocument()
    // The arrow keeps the focus, so the next press goes on.
    screen.getByRole('button', { name: 'Previous' }).focus()
    await userEvent.keyboard('{Enter}')
    await screen.findByRole('dialog', { name: 'Agent Billing Agent' })
    screen.getByRole('button', { name: 'Next' }).focus()
    await userEvent.keyboard('{Enter}{Enter}')
    await screen.findByRole('dialog', { name: 'Agent Weather Agent' })
    expect(screen.getByRole('button', { name: 'Next' })).toHaveFocus()
    await userEvent.keyboard('{Escape}')
    await waitFor(() => expect(ball('Weather Agent')).toHaveFocus())
    expect(screen.queryByRole('dialog')).toBeNull()
  })

  it.each([['map', 'List'], ['list', 'Map']])('closes the pane when the %s goes, and leaves the focus on the switch', async (from, to) => {
    nav.query = from === 'map' ? 'view=map' : ''
    serveGroups()
    render(<GroupsPage />)
    const item = await screen.findByRole(from === 'map' ? 'button' : 'link', { name: /^Finance/ })
    item.focus()
    await userEvent.keyboard(from === 'map' ? '{Enter}' : ' ')
    await screen.findByRole('dialog', { name: 'Group Finance' })
    await userEvent.click(view(to))
    expect(view(to)).toBeChecked()
    expect(screen.queryByRole('dialog')).toBeNull()
    await arrive()
    await later()
    expect(view(to)).toHaveFocus()
  })

  it('closes the pane also when a link or Back changes the view', async () => {
    serveGroups()
    const page = render(<><button>Elsewhere</button><GroupsPage /></>)
    await waitFor(() => expect(ball('Docs Agent')).toBeInTheDocument())
    ball('Docs Agent').focus()
    await userEvent.keyboard('{Enter}')
    await screen.findByRole('dialog', { name: 'Agent Docs Agent' })
    const link = screen.getByRole('button', { name: 'Elsewhere' })
    link.focus()
    for (const query of ['', 'view=map']) {
      nav.query = query
      page.rerender(<><button>Elsewhere</button><GroupsPage /></>)
      expect(screen.queryByRole('dialog')).toBeNull()
      await later()
      expect(link).toHaveFocus()
    }
  })

  it('gives the focus to the switch when the ball is gone too', async () => {
    const state = serveGroups()
    const Read = () => { const queries = useQueryClient(); return <button onClick={() => { void queries.invalidateQueries() }}>Read again</button> }
    render(<><Read /><GroupsPage /></>)
    await waitFor(() => expect(ball('Finance')).toBeInTheDocument())
    ball('Finance').focus()
    await userEvent.keyboard('{Enter}')
    await screen.findByRole('dialog', { name: 'Group Finance' })
    state.groups.splice(0, 1)
    fireEvent.click(screen.getByRole('button', { name: 'Read again' }))
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    await later()
    expect(view('Map')).toHaveFocus()
  })

  it('gives the focus to the switch when Back brings the map', async () => {
    nav.query = ''
    serveGroups()
    const page = render(<GroupsPage />)
    await loaded()
    within(table()).getByRole('link', { name: 'Finance' }).focus()
    await userEvent.keyboard(' ')
    expect(await screen.findByRole('dialog', { name: 'Group Finance' })).toHaveFocus()
    nav.query = 'view=map'
    page.rerender(<GroupsPage />)
    await later()
    expect(view('Map')).toHaveFocus()
  })

  it('has its own loading, and says when it could not', async () => {
    const state = serveGroups([])
    state.failing.add('agents')
    render(<GroupsPage />)
    expect(screen.getByRole('status', { name: 'Loading the map' })).toBeInTheDocument()
    expect(await screen.findByRole('alert')).toHaveTextContent("Groups couldn't load.")
    expect(document.querySelector('.groups-map')).toBeNull()
    state.failing.clear()
    await userEvent.click(screen.getByRole('button', { name: 'Retry' }))
    // Without a group the map still shows the agents.
    await waitFor(() => expect(ball('Billing Agent')).toBeInTheDocument())
    expect(screen.getByText('No groups yet.')).toBeInTheDocument()
  })
})

describe('the side pane of a group', () => {
  const open = async (name = 'Finance') => {
    screen.getByRole('link', { name }).focus()
    await userEvent.keyboard(' ')
    return screen.findByRole('dialog', { name: `Group ${name}` })
  }

  it('shows what the group is, its agents and its sessions, and only Chat as a button', async () => {
    serveGroups()
    render(<GroupsPage />)
    await loaded()
    useNotificationsStore.getState().setOpen(true)
    const pane = await open()
    expect(useNotificationsStore.getState().open).toBe(false)
    expect(within(pane).getByText('For the invoices.')).toBeInTheDocument()
    const agents = within(within(pane).getByRole('region', { name: 'Agents' })).getAllByRole('listitem')
    expect(agents.map(item => item.textContent)).toEqual(['Weather AgentSays the weather.Needs model provider', 'Removed agentgone', 'Billing AgentCompares invoices.Online'])
    expect(within(agents[2]).getByRole('link', { name: 'Billing Agent' })).toHaveAttribute('href', '/agents/b%2F1')
    expect(within(agents[1]).queryByRole('link')).toBeNull()
    expect(within(pane).getByText('Release 4')).toBeInTheDocument()
    expect(within(pane).queryByText('Release 0')).toBeNull()
    expect(data.asked.at(-1)).toMatchObject({ enabled: true, filters: { agentIds: ['w', 'gone', 'b/1'] } })
    expect(within(pane).getByRole('link', { name: 'Open' })).toHaveAttribute('href', '/groups/g%201')
    expect(within(pane).queryByText('Group ID')).toBeNull()
    expect(within(pane).getAllByRole('button').map(button => button.textContent || button.getAttribute('aria-label'))).toEqual(['Previous', 'Next', 'Close', 'Chat', 'Technical details'])
    await userEvent.click(within(pane).getByRole('button', { name: 'Technical details' }))
    expect(detail(pane, 'Group ID')).toHaveTextContent('g 1')
    expect(within(pane).getByRole('button', { name: 'Copy group ID' })).toBeInTheDocument()
    await userEvent.click(within(pane).getByRole('button', { name: 'Chat' }))
    expect(useRoomUiStore.getState().pendingChatHandoff).toEqual({ draft: '', seedGroup: FINANCE })
    expect(nav.push).toHaveBeenCalledWith('/chat')
  })

  it('goes through the list, with no chat and no endless loading where nothing can answer', async () => {
    serveGroups()
    render(<GroupsPage />)
    await loaded()
    await open()
    expect(screen.getByText('1 of 3')).toBeInTheDocument()
    await userEvent.click(screen.getByRole('button', { name: 'Next' }))
    const travel = await screen.findByRole('dialog', { name: 'Group Travel' })
    // Its agent waits for a model provider. The mark of the use case is not for people.
    expect(within(travel).queryByRole('button', { name: 'Chat' })).toBeNull()
    expect(within(travel).getByText('Preset team for the “Travel Planner” use case.')).toBeInTheDocument()
    await userEvent.click(screen.getByRole('button', { name: 'Next' }))
    const empty = await screen.findByRole('dialog', { name: 'Group Empty' })
    expect(within(empty).getByText('No agents. Edit the group to add some.')).toBeInTheDocument()
    expect(within(empty).queryByRole('status', { name: 'Loading sessions' })).toBeNull()
    expect(data.asked.at(-1)?.enabled).toBe(false)
  })

  it('gives the focus back to the row, or to the search when that is gone', async () => {
    serveGroups()
    const { rerender } = render(<GroupsPage />)
    await loaded()
    await open()
    await userEvent.keyboard('{Escape}')
    expect(screen.getByRole('link', { name: 'Finance' })).toHaveFocus()
    await open('Travel')
    nav.query = 'q=Finance'
    rerender(<GroupsPage />)
    await waitFor(() => expect(names()).toEqual(['Finance']))
    expect(screen.getByRole('dialog', { name: 'Group Travel' })).toBeInTheDocument()
    await userEvent.click(screen.getByRole('button', { name: 'Close' }))
    expect(screen.getByRole('searchbox')).toHaveFocus()
  })

  it('asks for the sessions of the first 100 agents', async () => {
    const many = Array.from({ length: 103 }, (_, index) => `a${index}`)
    serveGroups([{ ...FINANCE, agents: many }], [WEATHER, BILLING])
    render(<GroupsPage />)
    await loaded()
    await open()
    expect(data.asked.at(-1)?.filters.agentIds).toEqual(many.slice(0, 100))
  })
})
