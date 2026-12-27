import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, render, screen, waitFor, within } from '@testing-library/react'
import { iconBeside } from '../../utils/own-icon'
import userEvent from '@testing-library/user-event'
import { ApiError } from '@/lib/api-client'
import { rangeStart } from '@/lib/session-list-state'
import { createAgent } from '../../fixtures'

const nav = vi.hoisted(() => ({ query: '', replace: vi.fn(), push: vi.fn() }))
const data = vi.hoisted(() => ({ directory: {} as Record<string, unknown>, usage: {} as Record<string, unknown>, list: {} as Record<string, unknown>, filters: [] as unknown[] }))
const api = vi.hoisted(() => ({ getAgent: vi.fn(), deleteAgent: vi.fn() }))
vi.mock('next/navigation', () => ({
  useSearchParams: () => new URLSearchParams(nav.query),
  usePathname: () => '/agents/t',
  useRouter: () => nav,
}))
vi.mock('@/lib/auth', () => ({ useUser: () => ({ user: { id: 'owner' }, isLoaded: true, isSignedIn: true }) }))
vi.mock('@/lib/api/agent', () => api)
vi.mock('@/hooks/useDirectory', () => ({ useDirectory: () => data.directory }))
vi.mock('@/hooks/useSessionUsage', () => ({ useSessionUsage: () => data.usage }))
vi.mock('@/hooks/useRules', () => ({ useRules: () => ({ data: { rules: [] }, isError: false, retry: vi.fn() }) }))
vi.mock('@/hooks/useSessions', () => ({
  useSessionList: ({ filters }: { filters: unknown }) => {
    data.filters.push(filters)
    return data.list
  },
}))
vi.mock('sonner', () => ({ toast: { success: vi.fn(), error: vi.fn() } }))

import { toast } from 'sonner'
import { menuLines } from '../../utils/menu-lines'
import { AgentPage } from '@/components/agents/agent-page'
import { useRoomUiStore } from '@/stores/room-ui-store'

const NOW = Date.parse('2026-10-15T10:00:00Z')
const AGENT = createAgent({
  agent_id: 't', name: 'Test Agent', description: 'Runs tests.', icon_url: 'https://icons.example/own.png', provider_id: 'owner', source: 'cloud', documentation_url: 'https://docs.example.com',
  skills: [
    { id: '1', name: 'Run browser tests', description: 'Clicks through the app.', tags: ['x'], examples: ['Test the login page.', 'Second example'] },
    { id: '2', name: 'Run unit tests', description: '', tags: [], examples: [] },
  ],
})
const session = (id: string, title: string, at: string) => ({
  session_id: id, client_label: null, client: { client_id: 'c', name: 'CI', has_token: true }, title, agents: [], state: 'completed', reason: null,
  paused_agent_id: null, conversation_id: null, opened_at: at, last_activity_at: at, closed_at: null, total_steps: 1, steps: [],
})

let client: QueryClient
const page = () => <QueryClientProvider client={client}><AgentPage agentId="t" /></QueryClientProvider>
const menu = () => screen.queryByRole('button', { name: 'Actions for Test Agent' })
/** Opens the menu of the page and gives back what it offers. */
async function openMenu() {
  await userEvent.click(await screen.findByRole('button', { name: 'Actions for Test Agent' }))
  return menuLines()
}
const card = (name: string) => screen.getByRole('region', { name })

function setUsage(more: Record<string, unknown> = {}) {
  data.usage = {
    data: { agents: [{ agent_id: 't', sessions: 46, finished: 44, failed: 1, last_session_at: '2026-10-15T09:59:00Z' }] },
    dataUpdatedAt: NOW, isError: false, isPending: false, refetch: vi.fn(), ...more,
  }
}
beforeEach(() => {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  nav.query = ''
  data.filters = []
  data.directory = { records: undefined, groups: [{ group_id: 'g/1', name: 'Engineering', agents: ['t'] }], groupsLoaded: true, agentsError: null, refreshAgents: vi.fn() }
  data.list = {
    sessions: [session('old', 'Older', '2026-10-14T10:00:00Z'), session('new', 'Release checkout', '2026-10-15T09:59:00Z')], total: 46,
    data: {}, dataUpdatedAt: NOW, isPending: false, isError: false, hasNextPage: false, refetch: vi.fn(), showMore: vi.fn(),
  }
  setUsage()
  api.getAgent.mockResolvedValue({ success: true, agent: AGENT })
})
afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('AgentPage', () => {
  it('shows the icon of the agent', async () => {
    render(page())
    await screen.findByRole('heading', { level: 1, name: 'Test Agent' })
    expect(iconBeside('Test Agent')).toBe('https://icons.example/own.png')
  })

  it('shows the agent, its figures, what it can do and its details', async () => {
    render(page())
    expect(await screen.findByRole('heading', { level: 1, name: 'Test Agent' })).toBeInTheDocument()
    expect(within(screen.getByRole('navigation', { name: 'breadcrumb' })).getByRole('link', { name: 'Agents' })).toHaveAttribute('href', '/agents')
    expect(screen.getByText('Online')).toBeInTheDocument()
    expect(screen.getByText('Runs tests.')).toBeInTheDocument()
    expect(screen.getByText('Remote agent')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Engineering' })).toHaveAttribute('href', '/groups/g%2F1')
    expect(screen.getByRole('link', { name: 'Documentation' })).toHaveAttribute('href', 'https://docs.example.com')

    expect(card('Sessions')).toHaveTextContent('46Last 30 days')
    expect(card('Error rate')).toHaveTextContent('2.3%1 of 44 finished sessions')
    // The agent's own messages failed, which is not the list's "failed".
    expect(within(card('Error rate')).queryByRole('link')).toBeNull()
    expect(card('Last used')).toHaveTextContent('1 min agoRelease checkout')
    expect(screen.getByRole('tab', { name: 'Sessions (46)' })).toBeInTheDocument()

    expect(screen.getByText('Pick an example to try it in a chat.')).toBeInTheDocument()
    expect(screen.getByText('Clicks through the app.')).toBeInTheDocument()
    expect(screen.queryByText('Second example')).toBeNull()
    const headings = screen.getAllByRole('heading', { level: 2 }).map(heading => heading.textContent)
    expect(headings.slice(headings.indexOf('What it can do'))).toEqual(['What it can do', 'Permission', 'Technical details'])
    expect(screen.getByRole('link', { name: 'Add a permission' })).toHaveAttribute('href', '/permissions?add=t')
    expect(screen.getByText('Agent ID').nextElementSibling).toHaveTextContent('t')
    expect(screen.getByText('Version').nextElementSibling).toHaveTextContent('1.0.0')
    expect(screen.getByRole('button', { name: 'Show address' })).toBeInTheDocument()
  })

  it('starts a chat, plain or with an example', async () => {
    render(page())
    expect(await openMenu()).toEqual(['Chat', '-', 'Delete'])
    await userEvent.click(screen.getByRole('menuitem', { name: 'Chat' }))
    expect(useRoomUiStore.getState().pendingChatHandoff).toEqual({ draft: '', seedAgents: [AGENT] })
    await userEvent.click(screen.getByRole('button', { name: 'Test the login page.' }))
    expect(useRoomUiStore.getState().pendingChatHandoff).toEqual({ draft: 'Test the login page.', seedAgents: [AGENT] })
    expect(nav.push).toHaveBeenCalledWith('/chat')
  })

  it('shows its sessions of 30 days on a tab of its own address', async () => {
    const { rerender } = render(page())
    await userEvent.click(await screen.findByRole('tab', { name: 'Sessions (46)' }))
    expect(nav.replace).toHaveBeenCalledWith('/agents/t?tab=sessions', { scroll: false })
    nav.query = 'tab=sessions'
    rerender(page())
    expect(screen.getByRole('table', { name: 'Sessions' })).toBeInTheDocument()
    expect(data.filters.at(-1)).toEqual({ agentIds: ['t'], activeSince: new Date(rangeStart('30d')!).toISOString() })
    expect(screen.getByRole('link', { name: 'All sessions with this agent' })).toHaveAttribute('href', '/sessions?agent=t')
    data.list = { ...data.list, sessions: [], total: 0 }
    rerender(page())
    expect(screen.getByText('No client has used it in the last 30 days.')).toBeInTheDocument()
  })

  it('says it when it was not used', async () => {
    setUsage({ data: { agents: [] } })
    render(page())
    await screen.findByRole('heading', { level: 1 })
    expect(card('Sessions')).toHaveTextContent('0Last 30 days')
    expect(card('Error rate')).toHaveTextContent('—No finished sessions in the last 30 days')
    expect(card('Last used')).toHaveTextContent('Not in the last 30 days')
    expect(screen.getByRole('tab', { name: 'Sessions (0)' })).toBeInTheDocument()
  })

  it('shows an error and never a zero when the figures fail', async () => {
    setUsage({ data: undefined, isError: true })
    render(page())
    expect(await screen.findByRole('alert')).toHaveTextContent("The figures couldn't load.")
    expect(screen.queryByRole('region', { name: 'Sessions' })).toBeNull()
    expect(screen.getByRole('tab', { name: 'Sessions' })).toBeInTheDocument()
    await userEvent.click(screen.getByRole('button', { name: 'Retry' }))
    expect(data.usage.refetch).toHaveBeenCalled()
  })

  it('shows the copy of the list while the agent is asked', () => {
    api.getAgent.mockImplementation(() => new Promise(() => {}))
    data.directory.records = [AGENT]
    render(page())
    expect(screen.getByRole('heading', { level: 1, name: 'Test Agent' })).toBeInTheDocument()
  })

  it.each([
    ['inactive', null, 'Offline'], ['inactive', 'provider_not_configured', 'Needs model provider'],
  ] as const)('has no chat while it is %s (%s)', async (status, reason, label) => {
    api.getAgent.mockResolvedValue({ success: true, agent: { ...AGENT, status, inactive_reason: reason } })
    render(page())
    expect(await screen.findByText(label)).toBeInTheDocument()
    expect(await openMenu()).toEqual(['Delete'])
    await userEvent.keyboard('{Escape}')
    expect(screen.queryByRole('button', { name: 'Test the login page.' })).toBeNull()
    expect(screen.queryByText('Pick an example to try it in a chat.')).toBeNull()
    expect(screen.queryAllByRole('link', { name: 'Settings, Model provider' })).toHaveLength(reason ? 1 : 0)
  })

  it.each([
    ['an answer without it', () => api.getAgent.mockResolvedValue({ success: false, status_code: 404 })],
    ['the copy of a deleted one', () => api.getAgent.mockResolvedValue({ success: true, agent: { ...AGENT, status: 'deleted' } })],
    ['a 404', () => api.getAgent.mockRejectedValue(new ApiError(404, 'x'))],
  ])('says that it is gone after %s', async (_, set) => {
    set()
    data.directory.records = [AGENT]
    render(page())
    expect(await screen.findByText("This agent isn't here anymore.")).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'All agents' })).toHaveAttribute('href', '/agents')
    expect(screen.getByRole('link', { name: 'Its sessions' })).toHaveAttribute('href', '/sessions?agent=t')
  })

  it('offers a retry when it cannot load', async () => {
    api.getAgent.mockRejectedValue(new ApiError(500, 'secret'))
    render(page())
    expect(await screen.findByRole('alert')).toHaveTextContent("This agent couldn't load.")
    api.getAgent.mockResolvedValue({ success: true, agent: AGENT })
    await userEvent.click(screen.getByRole('button', { name: 'Retry' }))
    expect(await screen.findByRole('heading', { level: 1, name: 'Test Agent' })).toBeInTheDocument()
  })

  it.each([
    ['another owner', { provider_id: 'other' }], ['a local agent', { source: 'local' }], ['a bundled agent', { source: 'bundled' }],
  ] as const)('cannot delete %s', async (_, more) => {
    api.getAgent.mockResolvedValue({ success: true, agent: { ...AGENT, ...more } })
    render(page())
    await screen.findByRole('heading', { level: 1 })
    expect(await openMenu()).toEqual(['Chat'])
    await userEvent.keyboard('{Escape}')
    expect(screen.queryAllByText('Hybro deletes a local agent by itself after it has been stopped for a while.'))
      .toHaveLength('source' in more && more.source === 'local' ? 1 : 0)
  })

  it('has no menu when there is nothing in it', async () => {
    api.getAgent.mockResolvedValue({ success: true, agent: { ...AGENT, source: 'local', status: 'inactive' } })
    render(page())
    await screen.findByRole('heading', { level: 1 })
    expect(menu()).toBeNull()
  })

  it('gives the focus back to the menu when nothing is deleted', async () => {
    render(page())
    await openMenu()
    await userEvent.click(screen.getByRole('menuitem', { name: 'Delete' }))
    expect(screen.getByRole('button', { name: 'Cancel' })).toHaveFocus()
    await userEvent.click(screen.getByRole('button', { name: 'Cancel' }))
    await waitFor(() => expect(menu()).toHaveFocus())
    expect(screen.queryByRole('alertdialog')).toBeNull()
    expect(api.deleteAgent).not.toHaveBeenCalled()
  })

  it('takes no link that is not http', async () => {
    api.getAgent.mockResolvedValue({ success: true, agent: { ...AGENT, documentation_url: 'javascript:alert(1)' } })
    render(page())
    await screen.findByRole('heading', { level: 1 })
    expect(screen.queryByRole('link', { name: 'Documentation' })).toBeNull()
  })

  const confirmDelete = async () => {
    await openMenu()
    await userEvent.click(screen.getByRole('menuitem', { name: 'Delete' }))
    const dialog = screen.getByRole('alertdialog', { name: 'Delete Test Agent?' })
    expect(dialog).toHaveTextContent('Clients can no longer send messages to it. Past sessions stay.')
    await userEvent.click(within(dialog).getByRole('button', { name: 'Delete' }))
  }

  it('deletes it after a question, and does not read it again', async () => {
    api.deleteAgent.mockResolvedValue({ success: true })
    const invalidate = vi.spyOn(client, 'invalidateQueries')
    const { unmount } = render(page())
    await confirmDelete()
    await waitFor(() => expect(nav.replace).toHaveBeenCalledWith('/agents'))
    expect(api.deleteAgent).toHaveBeenCalledWith({ agent_id: 't' })
    expect(invalidate.mock.calls.map(([filters]) => filters?.queryKey?.[0]).sort()).toEqual(['agents', 'directory'])
    expect(toast.success).toHaveBeenCalledWith('Test Agent deleted.')
    expect(screen.getByRole('heading', { level: 1, name: 'Test Agent' })).toBeInTheDocument()
    expect(api.getAgent).toHaveBeenCalledTimes(1)
    unmount()
    await waitFor(() => expect(client.getQueryData(['agent', 't'])).toBeUndefined())
  })

  it('takes nobody away from the page they went to meanwhile', async () => {
    let done!: (answer: object) => void
    api.deleteAgent.mockImplementation(() => new Promise(resolve => { done = resolve }))
    const invalidate = vi.spyOn(client, 'invalidateQueries')
    const { unmount } = render(page())
    await confirmDelete()
    // No second one while it runs.
    await openMenu()
    expect(screen.getByRole('menuitem', { name: 'Delete' })).toHaveAttribute('aria-disabled', 'true')
    unmount()
    done({ success: true })
    await waitFor(() => expect(toast.success).toHaveBeenCalledWith('Test Agent deleted.'))
    expect(invalidate).toHaveBeenCalledTimes(2)
    expect(nav.replace).not.toHaveBeenCalled()
    await waitFor(() => expect(client.getQueryData(['agent', 't'])).toBeUndefined())
  })

  it('stays when it cannot be deleted', async () => {
    api.deleteAgent.mockResolvedValue({ success: false, error: 'secret' })
    render(page())
    await confirmDelete()
    await waitFor(() => expect(toast.error).toHaveBeenCalledWith("The agent couldn't be deleted. Try again."))
    expect(nav.replace).not.toHaveBeenCalled()
    expect(await openMenu()).toEqual(['Chat', '-', 'Delete'])
    expect(screen.getByRole('menuitem', { name: 'Delete' })).not.toHaveAttribute('aria-disabled')
  })
})
