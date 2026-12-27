import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, render, screen, waitFor, within } from '../../utils/test-utils'
import userEvent from '@testing-library/user-event'
import { stubFetchWithoutSignal } from '../../utils/fetch-without-signal'
import { EMPTY, FINANCE, serveGroups, TRAVEL } from '../../utils/serve-groups'

const NOW = Date.parse('2026-12-26T10:00:00Z')
const nav = vi.hoisted(() => ({ query: '', replace: vi.fn(), push: vi.fn() }))
const data = vi.hoisted(() => ({ list: {} as Record<string, unknown>, asked: [] as { enabled: boolean; filters: Record<string, unknown> }[] }))
vi.mock('next/navigation', () => ({
  useSearchParams: () => new URLSearchParams(nav.query),
  usePathname: () => '/groups/g%201',
  useRouter: () => nav,
}))
vi.mock('next/link', () => ({
  default: ({ children, href, prefetch: _prefetch, ...props }: React.ComponentProps<'a'> & { prefetch?: boolean }) => <a href={String(href)} {...props}>{children}</a>,
}))
vi.mock('@/lib/config', () => ({ publicConfig: () => ({ api_base_url: 'https://hybro.example', api_prefix: '/api/v1', inspection_timeout_ms: 30_000 }) }))
const auth = vi.hoisted(() => ({ userId: 'owner', user: { id: 'owner' }, isLoaded: true, isSignedIn: true, getToken: async () => null }))
vi.mock('@/lib/auth', async original => ({ ...await original<typeof import('@/lib/auth')>(), useUser: () => auth, useAuth: () => auth }))
vi.mock('@/hooks/useSessionUsage', () => ({ useSessionUsage: () => ({ data: { agents: [] }, dataUpdatedAt: NOW, isError: false }) }))
vi.mock('@/hooks/useSessions', () => ({
  useSessionList: (asked: { enabled: boolean; filters: Record<string, unknown> }) => {
    data.asked.push(asked)
    return asked.enabled ? data.list : { ...data.list, sessions: [], data: undefined, isPending: true }
  },
}))
vi.mock('sonner', () => ({ toast: { success: vi.fn(), error: vi.fn() } }))

import { toast } from 'sonner'
import { menuLines } from '../../utils/menu-lines'
import { GroupPage } from '@/components/groups/group-page'
import { useRoomUiStore } from '@/stores/room-ui-store'

const session = {
  session_id: 's1', client_label: null, client: { client_id: 'c', name: 'CI', has_token: true }, title: 'Release checkout', agents: [], state: 'completed', reason: null,
  paused_agent_id: null, conversation_id: null, opened_at: '2026-12-26T09:00:00Z', last_activity_at: '2026-12-26T09:30:00Z', closed_at: null, total_steps: 1, steps: [],
}

beforeEach(() => {
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
  nav.query = ''
  data.asked = []
  data.list = { sessions: [session], total: 12, data: {}, dataUpdatedAt: NOW, isPending: false, isError: false, hasNextPage: false, refetch: vi.fn(), showMore: vi.fn() }
  stubFetchWithoutSignal()
})
afterEach(() => {
  cleanup()
  vi.clearAllMocks()
  vi.unstubAllGlobals()
})

const title = (name = 'Finance') => screen.findByRole('heading', { level: 1, name })
const region = (name: string) => screen.getByRole('region', { name })
async function choose(action: string) {
  await userEvent.click(screen.getByRole('button', { name: /^Actions for/ }))
  await userEvent.click(await screen.findByRole('menuitem', { name: action }))
}

describe('the page of a group', () => {
  it('shows the group, its agents and its ID', async () => {
    serveGroups()
    render(<GroupPage groupId="g 1" />)
    expect(screen.getByRole('status', { name: 'Loading group' })).toBeInTheDocument()
    await title()
    expect(within(screen.getByRole('navigation', { name: 'breadcrumb' })).getByRole('link', { name: 'Groups' })).toHaveAttribute('href', '/groups')
    expect(screen.getByText('3 agents')).toBeInTheDocument()
    expect(screen.getByText('For the invoices.')).toBeInTheDocument()
    const agents = within(region('Agents')).getAllByRole('listitem')
    expect(agents.map(item => item.textContent)).toEqual(['Weather AgentSays the weather.Needs model provider', 'Deleted agentgone', 'Billing AgentCompares invoices.Online'])
    expect(within(agents[0]).getByRole('link', { name: 'Weather Agent' })).toHaveAttribute('href', '/agents/w')
    expect(within(agents[1]).queryByRole('link')).toBeNull()
    expect(region('Technical details')).toHaveTextContent('Group IDg 1A client can pass this ID to use only these agents.')
    expect(within(region('Technical details')).getByRole('button', { name: 'Copy group ID' })).toBeInTheDocument()
  })

  it('counts its sessions as their list does, and shows them on a tab of its own', async () => {
    serveGroups()
    const { rerender } = render(<GroupPage groupId="g 1" />)
    await title()
    await userEvent.click(screen.getByRole('tab', { name: 'Sessions (12)' }))
    expect(nav.replace).toHaveBeenCalledWith('/groups/g%201?tab=sessions', { scroll: false })
    nav.query = 'tab=sessions'
    rerender(<GroupPage groupId="g 1" />)
    expect(screen.getByRole('table', { name: 'Sessions' })).toHaveTextContent('Release checkout')
    expect(data.asked.at(-1)).toMatchObject({ enabled: true, filters: { agentIds: ['w', 'gone', 'b/1'] } })
    expect(screen.queryByText(/first 100/)).toBeNull()
    // The sessions list filters by one agent.
    expect(screen.queryByRole('link', { name: /in Sessions|All sessions/ })).toBeNull()

    data.list = { ...data.list, sessions: [], total: 0 }
    rerender(<GroupPage groupId="g 1" />)
    expect(screen.getByText('No client has used its agents in the last 30 days.')).toBeInTheDocument()
    data.list = { ...data.list, data: undefined, isPending: true }
    rerender(<GroupPage groupId="g 1" />)
    expect(screen.getByRole('tab', { name: 'Sessions' })).toBeInTheDocument()
  })

  it('asks for no sessions without agents, which would be all of them', async () => {
    serveGroups()
    nav.query = 'tab=sessions'
    const { rerender } = render(<GroupPage groupId="g3" />)
    await title('Empty')
    expect(screen.getByText('No agents, so no sessions.')).toBeInTheDocument()
    expect(screen.queryByRole('table')).toBeNull()
    expect(data.asked.every(({ enabled }) => !enabled)).toBe(true)
    nav.query = ''
    rerender(<GroupPage groupId="g3" />)
    expect(region('Agents')).toHaveTextContent('No agents. Edit the group to add some.')
  })

  it('says that a large group shows the sessions of its first 100 agents', async () => {
    serveGroups([{ ...FINANCE, agents: Array.from({ length: 101 }, (_, index) => `a${index}`) }])
    nav.query = 'tab=sessions'
    render(<GroupPage groupId="g 1" />)
    await title()
    expect(screen.getByText('These are the sessions of its first 100 agents.')).toBeInTheDocument()
    expect((data.asked.at(-1)?.filters.agentIds as string[])).toHaveLength(100)
  })

  it('starts a chat with the group from its menu, only when one of its agents is online', async () => {
    serveGroups()
    const { unmount } = render(<GroupPage groupId="g 1" />)
    await title()
    expect(screen.queryByRole('button', { name: 'Chat' })).toBeNull()
    await userEvent.click(screen.getByRole('button', { name: 'Actions for Finance' }))
    expect(menuLines()).toEqual(['Chat', 'Edit', '-', 'Delete'])
    await userEvent.click(screen.getByRole('menuitem', { name: 'Chat' }))
    expect(useRoomUiStore.getState().pendingChatHandoff).toEqual({ draft: '', seedGroup: FINANCE })
    expect(nav.push).toHaveBeenCalledWith('/chat')
    unmount()
    render(<GroupPage groupId="g2" />)
    await title('Travel')
    await userEvent.click(screen.getByRole('button', { name: 'Actions for Travel' }))
    expect(menuLines()).toEqual(['Edit', '-', 'Delete'])
    expect(document.body.textContent).not.toContain('hybro-use-case')
  })

  it('says that a group is gone only after a read without it', async () => {
    const state = serveGroups([TRAVEL])
    render(<GroupPage groupId="g 1" />)
    expect(await screen.findByText("This group isn't here anymore.")).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'All groups' })).toHaveAttribute('href', '/groups')
    cleanup()
    state.failing.add('groups')
    render(<GroupPage groupId="g 1" />)
    expect(await screen.findByRole('alert')).toHaveTextContent("This group couldn't load.")
    state.failing.clear()
    state.groups = [FINANCE]
    await userEvent.click(screen.getByRole('button', { name: 'Retry' }))
    await title()
  })

  it('waits for a new read when the list from before does not have the group', async () => {
    const state = serveGroups([TRAVEL])
    const client = new QueryClient()
    const page = (groupId: string) => <QueryClientProvider client={client}><GroupPage key={groupId} groupId={groupId} /></QueryClientProvider>
    const { rerender } = render(page('g2'))
    await title('Travel')
    let answer = () => {}
    state.wait = new Promise<void>(resolve => { answer = resolve })
    state.failing.add('groups')
    rerender(page('g 1'))
    expect(await screen.findByRole('status', { name: 'Loading group' })).toBeInTheDocument()
    expect(screen.queryByText("This group isn't here anymore.")).toBeNull()
    answer()
    expect(await screen.findByRole('alert')).toHaveTextContent("This group couldn't load.")
    expect(screen.queryByText("This group isn't here anymore.")).toBeNull()
  })

  it('cannot load without the agents', async () => {
    serveGroups().failing.add('agents')
    render(<GroupPage groupId="g 1" />)
    expect(await screen.findByRole('alert')).toHaveTextContent("This group couldn't load.")
  })

  it('edits, and gives the focus back to the menu', async () => {
    const state = serveGroups()
    render(<GroupPage groupId="g 1" />)
    await title()
    await choose('Edit')
    const window = await screen.findByRole('dialog', { name: 'Edit group' })
    await userEvent.clear(within(window).getByLabelText('Name'))
    await userEvent.type(within(window).getByLabelText('Name'), 'Money')
    await userEvent.click(within(window).getByRole('button', { name: 'Save' }))
    await title('Money')
    expect(toast.success).toHaveBeenCalledWith('Group saved.')
    expect(state.sent).toEqual([['PUT', { name: 'Money' }]])
    await waitFor(() => expect(screen.getByRole('button', { name: 'Actions for Money' })).toHaveFocus())
  })

  it('leaves for the list after a delete, and does not say in between that the group is gone', async () => {
    const state = serveGroups([FINANCE, EMPTY])
    render(<GroupPage groupId="g 1" />)
    await title()
    await choose('Delete')
    const question = await screen.findByRole('alertdialog', { name: 'Delete Finance?' })
    expect(question).toHaveTextContent('The agents in it stay. Chats that use this group keep their agents.')
    await userEvent.click(within(question).getByRole('button', { name: 'Delete' }))
    await waitFor(() => expect(nav.replace).toHaveBeenCalledWith('/groups'))
    expect(toast.success).toHaveBeenCalledWith('Group deleted.')
    expect(state.groups).toEqual([EMPTY])
    expect(screen.queryByText("This group isn't here anymore.")).toBeNull()
    // The window stays until the page is left, and does nothing more.
    await userEvent.click(within(question).getByRole('button', { name: 'Delete' }))
    expect(state.sent).toEqual([['DELETE']])
  })
})
