import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, screen, within } from '@testing-library/react'
import { iconBeside } from '../../utils/own-icon'
import userEvent from '@testing-library/user-event'
import { render } from '../../utils/test-utils'
import { createAgent } from '../../fixtures'

const NOW = Date.parse('2026-12-26T10:00:00Z')
const data = vi.hoisted(() => ({ directory: {} as Record<string, unknown>, usage: {} as Record<string, unknown>, sessions: {} as Record<string, unknown>, refetchSetup: vi.fn() }))
vi.mock('next/navigation', () => ({ useRouter: () => ({ push: vi.fn() }) }))
vi.mock('@/lib/auth', () => ({ useUser: () => ({ user: { id: 'u' }, isLoaded: true, isSignedIn: true }) }))
vi.mock('@/hooks/useDirectory', () => ({ useDirectory: () => data.directory }))
vi.mock('@/hooks/useSessionUsage', () => ({ useSessionUsage: () => data.usage }))
vi.mock('@/hooks/useSetupStatus', () => ({ useSetupStatus: () => ({ refetch: data.refetchSetup }) }))
vi.mock('@/hooks/useSessions', () => ({
  useSessions: () => data.sessions,
  useSessionList: () => ({ sessions: [], total: 0, data: {}, isPending: false }),
}))
vi.mock('@/components/setup/setup-banner', () => ({ OverviewSetupBanner: () => <p>Setup banner</p> }))
vi.mock('@/components/connect/token-requirement', () => ({ TokenRequirementNotice: () => <p>Token notice</p> }))

import { useNotificationsStore } from '@/stores/notifications-store'
import { OverviewPage } from '@/components/overview/overview-page'

const DAYS = Array.from({ length: 30 }, (_, index) => new Date(Date.UTC(2026, 10, 27 + index)).toISOString().slice(0, 10))
const lastDay = (count: number) => DAYS.map((_, index) => (index === 29 ? count : 0))
const used = (agent_id: string, sessions: number, finished: number, failed: number) => ({
  agent_id, sessions, finished, failed, last_session_at: '2026-12-26T09:58:00Z', sessions_by_day: lastDay(sessions), failed_by_day: lastDay(failed),
})
const USAGE = {
  since: '2026-11-27T00:00:00Z', days: DAYS, sessions: 167, finished: 159, failed: 7, sessions_by_day: lastDay(167), failed_by_day: lastDay(7),
  // One that is not in the list anymore is no row, and not in the number of agents.
  agents: [used('b', 46, 44, 1), used('a', 46, 0, 0), used('gone', 90, 90, 9), used('c', 63, 60, 60)], clients: [], rules: [],
}
const AGENTS = [
  createAgent({ agent_id: 'z', name: 'Unused Agent' }), createAgent({ agent_id: 'b', name: 'Build Agent' }),
  createAgent({ agent_id: 'a', name: 'Accounts Agent' }), createAgent({ agent_id: 'c', name: 'Coding Agent', icon_url: 'https://icons.example/own.png' }),
]
const none = { ...USAGE, sessions: 0, finished: 0, failed: 0, sessions_by_day: lastDay(0), failed_by_day: lastDay(0), agents: [] }

function set({ usage = {}, directory = {}, total = 200 }: { usage?: object; directory?: object; total?: number } = {}) {
  data.usage = { data: USAGE, dataUpdatedAt: NOW, isError: false, isPending: false, refetch: vi.fn(), ...usage }
  data.directory = { records: AGENTS, groups: [], groupsLoaded: true, agentsError: null, refreshAgents: vi.fn(), ...directory }
  data.sessions = { data: { sessions: [], total }, isLoading: false }
}
beforeEach(() => set())
afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

const card = (name: string) => within(screen.getByRole('region', { name }))
const table = () => screen.getByRole('table', { name: 'Agents' })
const rows = () => within(table()).getAllByRole('row').slice(1).map(row => within(row).getAllByRole('cell').map(cell => cell.querySelector('a')?.textContent ?? cell.textContent))
const chart = () => screen.queryByRole('img', { name: /sessions? in the last 30 days, per day/ })

describe('OverviewPage', () => {
  it('starts with what needs setup, then the figures', () => {
    render(<OverviewPage />)
    expect(screen.getByRole('heading', { level: 1, name: 'Overview' })).toBeInTheDocument()
    expect(screen.getByText('What your agents did in the last 30 days.')).toBeInTheDocument()
    expect(screen.getByText('Setup banner')).toBeInTheDocument()
    expect(screen.getByText('Token notice')).toBeInTheDocument()
    expect(card('Sessions').getByText('167')).toBeInTheDocument()
    expect(card('Error rate').getByText('4.4%')).toBeInTheDocument()
    expect(card('Error rate').getByRole('link', { name: '7 of 159 finished sessions' })).toHaveAttribute('href', '/sessions?updated=30d&failed=1')
    expect(card('Agents').getByText('3')).toBeInTheDocument()
    expect(card('Agents').getByText('With sessions in the last 30 days')).toBeInTheDocument()
  })

  it('lists every agent by its sessions, then its name', () => {
    render(<OverviewPage />)
    expect(rows()).toEqual([
      ['Coding Agent', '63', '100%', '2 min ago'],
      ['Accounts Agent', '46', '—', '2 min ago'],
      ['Build Agent', '46', '2.3%', '2 min ago'],
      ['Unused Agent', '0', '—', '—'],
    ])
    expect(screen.getByRole('link', { name: 'Coding Agent' })).toHaveAttribute('href', '/agents/c')
    expect(iconBeside('Coding Agent')).toBe('https://icons.example/own.png')
    expect(iconBeside('Build Agent')).toBeUndefined()
    expect(screen.getByRole('link', { name: 'All agents' })).toHaveAttribute('href', '/agents')
  })

  it('opens the side pane of an agent, and closes Notifications', async () => {
    useNotificationsStore.setState({ open: true })
    render(<OverviewPage />)
    await userEvent.click(screen.getByRole('button', { name: 'Quickview of Build Agent' }))
    const pane = await screen.findByRole('dialog', { name: 'Agent Build Agent' })
    expect(pane).toHaveTextContent('3 of 4')
    expect(pane).toHaveTextContent('46 in the last 30 days')
    expect(useNotificationsStore.getState().open).toBe(false)
  })

  it('changes the chart and its link with the agent, not the figures', async () => {
    render(<OverviewPage />)
    expect(chart()).toHaveAccessibleName('167 sessions in the last 30 days, per day')
    const link = () => screen.getByRole('link', { name: 'View sessions' }).getAttribute('href')
    expect(link()).toBe('/sessions?updated=30d')
    const box = screen.getByRole('combobox', { name: 'Agent' })
    expect(within(box).getAllByRole('option').map(option => option.textContent)).toEqual(['All', 'Accounts Agent', 'Build Agent', 'Coding Agent', 'Unused Agent'])
    await userEvent.selectOptions(box, 'Build Agent')
    expect(chart()).toHaveAccessibleName('46 sessions in the last 30 days, per day')
    expect(link()).toBe('/sessions?agent=b&updated=30d')
    expect(card('Sessions').getByText('167')).toBeInTheDocument()
    await userEvent.selectOptions(box, 'Unused Agent')
    expect(chart()).toBeNull()
    expect(screen.getByText('No sessions for this agent')).toBeInTheDocument()
  })

  it('leads to the first client when there was never a session', () => {
    set({ usage: { data: none }, total: 0 })
    render(<OverviewPage />)
    expect(card('Sessions').getByText('0')).toBeInTheDocument()
    expect(card('Error rate').getByText('—')).toBeInTheDocument()
    expect(card('Error rate').queryByRole('link')).toBeNull()
    expect(screen.getByText('No sessions yet')).toBeInTheDocument()
    expect(screen.getByText('Connect a client, such as Claude Code, and its work shows up here.')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Connect a client' })).toHaveAttribute('href', '/connect')
    expect(rows()).toHaveLength(4)
  })

  it('leads to the older sessions when there are some', () => {
    set({ usage: { data: none } })
    render(<OverviewPage />)
    expect(screen.getByText('No sessions in the last 30 days')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'All sessions' })).toHaveAttribute('href', '/sessions')
    expect(screen.queryByText('Connect a client')).toBeNull()
  })

  it('shows no number before it is there', () => {
    set({ usage: { data: undefined, isPending: true }, directory: { records: undefined } })
    render(<OverviewPage />)
    expect(screen.queryByRole('region', { name: 'Sessions' })).toBeNull()
    expect(screen.queryByText(/No sessions|^0$/)).toBeNull()
    expect(rows().flat().join('')).toBe('')
  })

  it('says that the figures failed, and leaves their columns out', async () => {
    set({ usage: { data: undefined, isError: true } })
    render(<OverviewPage />)
    expect(screen.getByRole('alert')).toHaveTextContent("The figures couldn't load.")
    expect(chart()).toBeNull()
    expect(rows()).toEqual([['Accounts Agent'], ['Build Agent'], ['Coding Agent'], ['Unused Agent']])
    await userEvent.click(screen.getByRole('button', { name: 'Retry' }))
    expect(data.usage.refetch).toHaveBeenCalled()
    // Behind a start of Hybro both fail at once, and the status stops asking after an error.
    expect(data.refetchSetup).toHaveBeenCalled()
  })

  it('counts no part of the agents when they failed', async () => {
    set({ directory: { records: undefined, agentsError: 'x' } })
    render(<OverviewPage />)
    expect(card('Sessions').getByText('167')).toBeInTheDocument()
    expect(screen.queryByRole('region', { name: 'Agents' })).toBeNull()
    expect(screen.getByRole('alert')).toHaveTextContent("Agents couldn't load.")
    await userEvent.click(screen.getByRole('button', { name: 'Retry' }))
    expect(data.directory.refreshAgents).toHaveBeenCalled()
  })
})
