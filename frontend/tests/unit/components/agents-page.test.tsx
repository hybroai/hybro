import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, screen, within } from '@testing-library/react'
import { iconBeside } from '../../utils/own-icon'
import userEvent from '@testing-library/user-event'
import { arrive, navigate } from '../../utils/navigation'
import { render } from '../../utils/test-utils'
import { createAgent } from '../../fixtures'
import type { Agent } from '@/lib/types/agent'

const NOW = Date.parse('2026-10-15T10:00:00Z')
const nav = vi.hoisted(() => ({ query: '', replace: vi.fn(), push: vi.fn() }))
const data = vi.hoisted(() => ({ directory: {} as Record<string, unknown>, usage: {} as Record<string, unknown>, filters: [] as unknown[] }))
vi.mock('next/navigation', () => ({
  useSearchParams: () => new URLSearchParams(nav.query),
  usePathname: () => '/agents',
  useRouter: () => nav,
}))
vi.mock('@/lib/auth', () => ({ useUser: () => ({ user: { id: 'u' }, isLoaded: true, isSignedIn: true }) }))
vi.mock('@/hooks/useDirectory', () => ({ useDirectory: () => data.directory }))
vi.mock('@/hooks/useSessionUsage', () => ({ useSessionUsage: () => data.usage }))
vi.mock('@/hooks/useRules', () => ({ useRules: () => ({ data: { rules: [] }, isError: false }) }))
vi.mock('@/hooks/useSessions', () => ({
  useSessionList: ({ filters }: { filters: unknown }) => {
    data.filters.push(filters)
    return { sessions: [], total: 0, data: {}, isPending: false }
  },
}))

import { AgentsPage } from '@/components/agents/agents-page'
import { useNotificationsStore } from '@/stores/notifications-store'
import { useRoomUiStore } from '@/stores/room-ui-store'

const AGENTS: Agent[] = [
  createAgent({ agent_id: 'w', name: 'Weather Agent', description: 'Says the weather.', source: 'bundled', status: 'inactive', inactive_reason: 'provider_not_configured' }),
  createAgent({ agent_id: 'b', name: 'Billing Agent', description: 'Compares invoices.', icon_url: 'https://icons.example/own.png', source: 'cloud', skills: [{ id: 's', name: 'Compare', tags: [], examples: [] }] }),
  createAgent({ agent_id: 'd', name: 'Diagnostics Agent', description: 'Checks services.', source: 'local', status: 'inactive' }),
]
const GROUPS = [{ group_id: 'g1', name: 'Finance', type: 'user', owner_id: 'u', agents: ['b', 'w'] }, { group_id: 'g2', name: 'Travel', type: 'user', owner_id: 'u', agents: ['w'] }]
const USED = { agent_id: 'b', sessions: 46, finished: 44, failed: 1, last_session_at: '2026-10-15T09:54:00Z' }

function setData(directory: Record<string, unknown> = {}, usage: Record<string, unknown> = {}) {
  data.directory = { records: AGENTS, groups: GROUPS, groupsLoaded: true, agentsError: null, refreshAgents: vi.fn(), ...directory }
  data.usage = { data: { agents: [USED] }, dataUpdatedAt: NOW, isError: false, refetch: vi.fn(), ...usage }
}
beforeEach(() => {
  nav.query = ''
  data.filters = []
  setData()
})
afterEach(async () => {
  cleanup()
  await arrive()
  nav.replace.mockReset()
  vi.clearAllMocks()
})

const table = () => screen.getByRole('table', { name: 'Agents' })
const heads = () => within(table()).getAllByRole('columnheader').map(cell => cell.textContent)
const names = () => within(table()).getAllByRole('row').slice(1).map(row => within(row).getByRole('link').textContent)
const cells = (name: string) => within(screen.getByRole('link', { name }).closest('tr')!).getAllByRole('cell').slice(1).map(cell => cell.textContent)
const box = (name: string) => screen.getByRole<HTMLSelectElement>('combobox', { name })
const options = (name: string) => within(box(name)).getAllByRole('option').map(option => option.textContent)
const wentTo = () => nav.replace.mock.lastCall?.[0]

describe('AgentsPage', () => {
  it('lists every agent with what it does, groups, status, origin and last use', () => {
    render(<AgentsPage />)
    expect(screen.getByRole('heading', { level: 1, name: 'Agents' })).toBeInTheDocument()
    expect(screen.getByText('The agents your clients can send work to.')).toBeInTheDocument()
    expect(heads()).toEqual(['Agent', 'What it does', 'Groups', 'Status', 'Origin', 'Last used'])
    expect(names()).toEqual(['Billing Agent', 'Diagnostics Agent', 'Weather Agent'])
    expect(cells('Billing Agent')).toEqual(['Compares invoices.', 'Finance', 'Online', 'Remote', '6 min ago'])
    expect(cells('Diagnostics Agent')).toEqual(['Checks services.', 'None', 'Offline', 'Local', 'Not in the last 30 days'])
    expect(cells('Weather Agent')).toEqual(['Says the weather.', 'Finance, Travel', 'Needs model provider', 'Comes with Hybro', 'Not in the last 30 days'])
    expect(screen.getByRole('link', { name: 'Billing Agent' })).toHaveAttribute('href', '/agents/b')
    expect(screen.getByRole('status')).toHaveTextContent('3 agents')
    expect(iconBeside('Billing Agent')).toBe('https://icons.example/own.png')
    expect(iconBeside('Weather Agent')).toBeUndefined()
  })

  it('writes filters and order to the address', async () => {
    nav.replace.mockImplementation(navigate)
    const { unmount } = render(<AgentsPage />)
    expect(options('Status')).toEqual(['All', 'Online', 'Needs model provider', 'Needs image model', 'Offline'])
    expect(options('Origin')).toEqual(['All', 'Remote', 'Local', 'Comes with Hybro'])
    expect(options('Group')).toEqual(['All', 'Finance', 'Travel'])
    expect(options('Sort')).toEqual(['Name', 'Status', 'Origin', 'Last used'])
    await userEvent.selectOptions(box('Status'), 'Offline')
    expect(wentTo()).toBe('/agents?status=offline')
    await userEvent.selectOptions(box('Group'), 'Finance')
    await userEvent.selectOptions(box('Sort'), 'Last used')
    expect(wentTo()).toBe('/agents?status=offline&group=g1&sort=used&dir=desc')

    unmount()
    nav.query = 'group=g1&sort=name'
    render(<AgentsPage />)
    expect(names()).toEqual(['Billing Agent', 'Weather Agent'])
    await userEvent.click(within(within(table()).getByRole('columnheader', { name: 'Agent' })).getByRole('button'))
    expect(wentTo()).toBe('/agents?group=g1&dir=desc')
  })

  it('clears search and filters, keeps the order, and gives the keyboard the search box', async () => {
    nav.query = 'q=zzz&origin=local&sort=used&dir=desc'
    render(<AgentsPage />)
    expect(screen.getByText('No agents match.')).toBeInTheDocument()
    screen.getByRole('button', { name: 'Clear search and filters' }).focus()
    await userEvent.keyboard('{Enter}')
    expect(wentTo()).toBe('/agents?sort=used&dir=desc')
    expect(screen.getByRole('searchbox', { name: 'Search agents' })).toHaveFocus()
    expect(screen.getByRole('button', { name: 'Clear' })).toBeInTheDocument()
  })

  it('leaves the groups out, and does not filter by one, until they are there', () => {
    nav.query = 'group=g1'
    setData({ groups: [], groupsLoaded: false })
    const { rerender } = render(<AgentsPage />)
    expect(heads()).toEqual(['Agent', 'What it does', 'Status', 'Origin', 'Last used'])
    expect(screen.queryByRole('combobox', { name: 'Group' })).toBeNull()
    expect(names()).toHaveLength(3)
    expect(screen.queryByText('None')).toBeNull()
    // A group that is gone filters nothing.
    nav.query = 'group=gone'
    setData()
    rerender(<AgentsPage />)
    expect(names()).toHaveLength(3)
  })

  it('leaves last used out without the figures', () => {
    setData({}, { data: undefined, isError: true })
    render(<AgentsPage />)
    expect(heads()).toEqual(['Agent', 'What it does', 'Groups', 'Status', 'Origin'])
    expect(document.body.textContent).not.toContain('30 days')
  })

  it('shows loading rows, an error with Retry, and the first step when there is none', async () => {
    setData({ records: undefined })
    const { rerender } = render(<AgentsPage />)
    expect(within(table()).getAllByRole('row').length).toBeGreaterThan(1)
    expect(screen.queryByText(/No agents|0 agents/)).toBeNull()

    setData({ records: undefined, agentsError: 'secret text' })
    rerender(<AgentsPage />)
    expect(screen.getByRole('alert')).toHaveTextContent("Agents couldn't load.")
    expect(document.body.textContent).not.toContain('secret text')
    await userEvent.click(screen.getByRole('button', { name: 'Retry' }))
    expect(data.directory.refreshAgents).toHaveBeenCalled()

    // A failed refresh keeps what is on screen.
    setData({ agentsError: 'x' })
    rerender(<AgentsPage />)
    expect(screen.queryByRole('alert')).toBeNull()
    expect(names()).toHaveLength(3)

    setData({ records: [] })
    rerender(<AgentsPage />)
    expect(screen.getByText('No agents yet.')).toBeInTheDocument()
    expect(screen.getAllByRole('button', { name: 'Add agent' })).toHaveLength(2)
  })

  it('opens the add window by the address', async () => {
    const { unmount } = render(<AgentsPage />)
    await userEvent.click(screen.getByRole('button', { name: 'Add agent' }))
    expect(wentTo()).toBe('/agents?add=1')
    unmount()
    nav.query = 'origin=local&add=1'
    render(<AgentsPage />)
    expect(screen.getByRole('dialog', { name: 'Add agent' })).toBeInTheDocument()
    await userEvent.keyboard('{Escape}')
    expect(wentTo()).toBe('/agents?origin=local')
  })
})

describe('the side pane of an agent', () => {
  const open = async (name = 'Billing Agent') => {
    await userEvent.click(screen.getByRole('button', { name: `Quickview of ${name}` }))
    return screen.findByRole('dialog', { name: `Agent ${name}` })
  }
  const detail = (pane: HTMLElement, term: string) => within(pane).getByText(term).nextElementSibling

  it('shows the same figures as the row, and reads only its sessions', async () => {
    useNotificationsStore.setState({ open: true })
    render(<AgentsPage />)
    const pane = await open()
    expect(useNotificationsStore.getState().open).toBe(false)
    expect(within(pane).getByText('Compares invoices.')).toBeInTheDocument()
    expect(within(pane).getByText('Online')).toBeInTheDocument()
    expect(detail(pane, 'Origin')).toHaveTextContent('Remote')
    expect(detail(pane, 'Groups')).toHaveTextContent(/^Finance$/)
    expect(within(pane).getByRole('link', { name: 'Finance' })).toHaveAttribute('href', '/groups/g1')
    expect(detail(pane, 'Sessions')).toHaveTextContent('46 in the last 30 days')
    expect(detail(pane, 'Error rate')).toHaveTextContent('2.3%')
    expect(detail(pane, 'Last used')).toHaveTextContent('6 min ago')
    expect(detail(pane, 'Permission')).toHaveTextContent('Allows every message')
    expect(within(pane).getByText('Compare')).toBeInTheDocument()
    expect(within(pane).getByRole('link', { name: 'Open' })).toHaveAttribute('href', '/agents/b')
    expect(data.filters.at(-1)).toEqual({ agentIds: ['b'], activeSince: expect.any(String) })
    expect(within(pane).queryByRole('button', { name: 'Remove' })).toBeNull()
    expect(within(pane).queryByText('Agent ID')).toBeNull()
    await userEvent.click(within(pane).getByRole('button', { name: 'Technical details' }))
    expect(detail(pane, 'Version')).toHaveTextContent('1.0.0')
    expect(detail(pane, 'Agent ID')).toHaveTextContent('b')
    expect(within(pane).getByRole('button', { name: 'Show address' })).toBeInTheDocument()
  })

  it('starts a chat with the agent', async () => {
    render(<AgentsPage />)
    const pane = await open()
    await userEvent.click(within(pane).getByRole('button', { name: 'Chat' }))
    expect(useRoomUiStore.getState().pendingChatHandoff).toEqual({ draft: '', seedAgents: [AGENTS[1]] })
    expect(nav.push).toHaveBeenCalledWith('/chat')
  })

  it('goes on to the next one, which has no chat while it waits for setup', async () => {
    render(<AgentsPage />)
    await open('Diagnostics Agent')
    await userEvent.click(screen.getByRole('button', { name: 'Next' }))
    const pane = await screen.findByRole('dialog', { name: 'Agent Weather Agent' })
    expect(within(pane).queryByRole('button', { name: 'Chat' })).toBeNull()
    expect(detail(pane, 'Groups')).toHaveTextContent(/^Finance, Travel$/)
    expect(within(pane).getByRole('link', { name: 'Travel' })).toHaveAttribute('href', '/groups/g2')
    expect(pane).toHaveTextContent('Needs a model provider. Set one up in Settings, Model provider.')
    expect(within(pane).getByRole('link', { name: 'Settings, Model provider' })).toHaveAttribute('href', '/settings/model-provider')
    expect(detail(pane, 'Sessions')).toHaveTextContent('None in the last 30 days')
    expect(within(pane).queryByText('Error rate')).not.toBeNull()
    expect(within(pane).queryByText('Last used')!.nextElementSibling).toHaveTextContent('Not in the last 30 days')
  })

  it('leaves out what could not load', async () => {
    setData({ groups: [], groupsLoaded: false }, { data: undefined, isError: true })
    render(<AgentsPage />)
    const pane = await open()
    for (const term of ['Groups', 'Sessions', 'Error rate', 'Last used']) expect(within(pane).queryByText(term)).toBeNull()
  })

  it('gives the focus back to the row, and Space opens it', async () => {
    render(<AgentsPage />)
    screen.getByRole('link', { name: 'Billing Agent' }).focus()
    await userEvent.keyboard(' ')
    await screen.findByRole('dialog', { name: 'Agent Billing Agent' })
    await userEvent.keyboard('{Escape}')
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(screen.getByRole('link', { name: 'Billing Agent' })).toHaveFocus()
  })
})
