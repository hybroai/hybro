import { afterEach, beforeAll, describe, expect, it, vi } from 'vitest'
import { fireEvent } from '@testing-library/react'
import { cleanup, render, screen } from '../../utils/test-utils'
import { createAgent } from '../../fixtures'
import { AGENT_THEMES, type AgentResponseDetail } from '@/lib/selectors/conversation-types'
import { projectAgent } from '@/lib/network-agent'
import { getAgentAvatarUri } from '@/lib/agent-avatar'
import { DEFAULT_NETWORK_URL_STATE } from '@/lib/network-url-state'
import type { AgentGroup } from '@/lib/types/agent-group'
import type { UseCaseTemplate } from '@/lib/use-case-templates'
import { Youtube } from 'lucide-react'

const ICON = 'https://icons.example/agent.png'

const data = vi.hoisted(() => ({ catalog: [] as unknown[], networkAgents: [] as unknown[], getAgent: vi.fn() }))

vi.mock('@/lib/auth', () => ({
  useUser: () => ({ user: { id: 'u' }, isLoaded: true, isSignedIn: true }),
  useAuth: () => ({ getToken: async () => 'test-token', userId: 'u' }),
}))
vi.mock('next/navigation', () => ({ useParams: () => ({ id: 'a' }), useRouter: () => ({ push: vi.fn() }) }))
vi.mock('@/lib/api/agent', () => ({ getAgent: data.getAgent, deleteAgent: vi.fn() }))
vi.mock('@/hooks/room/useAgentCatalog', () => ({ useCachedAgentCatalog: () => data.catalog }))
vi.mock('@/hooks/useMcpStatus', () => ({ useMcpStatus: () => ({ status: 'ready', refresh: vi.fn() }) }))
vi.mock('@/hooks/useSetupStatus', () => ({ useSetupStatus: () => ({ data: undefined, isSuccess: false, refetch: vi.fn() }) }))
vi.mock('@/hooks/useRoomHistory', () => ({ useRoomHistory: () => ({ data: { items: [] }, isLoading: false, isError: false, refetch: vi.fn() }) }))
vi.mock('@/hooks/useSessions', () => ({ useSessions: () => ({ data: { sessions: [] }, isLoading: false, isError: false, refetch: vi.fn() }) }))
vi.mock('@/hooks/useNetworks', () => ({
  useNetworks: () => ({
    networks: [], agents: data.networkAgents, loading: false, pending: false, agentsLoading: false,
    error: null, agentsError: null, refresh: vi.fn(), refreshAgents: vi.fn(), setMembers: vi.fn(), create: vi.fn(),
  }),
}))

import { AgentIcon } from '@/components/agent-icon'
import { AgentCard } from '@/components/conversation/AgentCard'
import { AgentResponseDetailPane } from '@/components/conversation/AgentResponseDetailPane'
import { AgentPicker } from '@/components/networks/agent-picker'
import { NetworkDetailsPanel } from '@/components/networks/network-details-panel'
import { StructureView } from '@/components/networks/structure-view'
import { OverviewPage } from '@/components/overview/overview-page'
import { RoomChatInput } from '@/components/room-chat-input'
import { UseCaseCard } from '@/components/use-case-card'
import AgentPage from '@/app/(portal)/network/agents/[id]/page'

const display = { label: 'Completed', tone: 'muted', isAnimated: false, ariaLabel: 'Completed' } as const
const subnet = { group_id: 'R', name: 'Research', agents: ['a'], type: 'user', owner_id: 'u' } as AgentGroup
const template: UseCaseTemplate = {
  id: 't', icon: Youtube, title: 'Title', description: 'Text', prefillMessage: '', tag: null,
  agents: [{ agentId: 'a', agentName: 'Writer' }],
}
const panel = { pending: false, onClose: vi.fn(), onManage: vi.fn(), onDelete: vi.fn(), onSetMembers: vi.fn(), onCreateWithAgent: vi.fn() }

const agentWith = (icon: string) => createAgent({ agent_id: 'a', name: 'Writer', icon_url: icon, status: 'active', call_count: 2 })

const places: [string, (icon: string) => React.ReactElement][] = [
  ['the agent call in Chat', () =>
    <AgentCard agentId="a" agentName="Writer" taskDescription="" theme={AGENT_THEMES[0]} display={display} />],
  ['the detail pane in Chat', () =>
    <AgentResponseDetailPane onClose={vi.fn()} detail={{
      messageId: 'm', agentId: 'a', agentName: 'Writer', display, taskDescription: '', theme: AGENT_THEMES[0],
      content: 'Text', isStreaming: false,
    } as unknown as AgentResponseDetail} />],
  ['the @ list', icon => <RoomChatInput onSubmit={vi.fn()} agents={[{ id: 'a', name: 'Writer', iconUrl: icon }]} />],
  ['a use case card', icon => <UseCaseCard template={template} catalog={[agentWith(icon)]} onClick={vi.fn()} />],
  ['the agent picker', icon =>
    <AgentPicker agents={[projectAgent(agentWith(icon))]} value={[]} existingIds={[]} onChange={vi.fn()} loading={false} error={null} onRetry={vi.fn()} />],
  ['the agent summary', icon =>
    <NetworkDetailsPanel selection={{ type: 'agent', agent: projectAgent(agentWith(icon)) }} networks={[subnet]} agents={[]} {...panel} />],
  ['the subnet members', icon =>
    <NetworkDetailsPanel selection={{ type: 'network', network: subnet }} networks={[subnet]} agents={[projectAgent(agentWith(icon))]} {...panel} />],
  ['the structure view', icon =>
    <StructureView agents={[projectAgent(agentWith(icon))]} networks={[]} state={{ ...DEFAULT_NETWORK_URL_STATE, view: 'structure' }} onChange={vi.fn()} details={null} />],
  ['Overview', () => <OverviewPage />],
  ['the agent page', () => <AgentPage />],
]

const isShown = (img: HTMLImageElement) => img.style.display !== 'none' && !img.classList.contains('hidden')
const images = (container: HTMLElement) => Array.from(container.querySelectorAll<HTMLImageElement>('img'))
const shown = (container: HTMLElement) => images(container).filter(isShown).map(img => img.getAttribute('src'))

async function show(name: string, element: (icon: string) => React.ReactElement, icon: string) {
  const agent = agentWith(icon)
  data.catalog = [agent]
  data.networkAgents = [projectAgent(agent)]
  data.getAgent.mockResolvedValue({ agent, message: '', success: true })
  const { container } = render(element(icon))
  if (name === 'the @ list') {
    const editor = screen.getByTestId('chat-input')
    editor.textContent = '@'
    const range = document.createRange()
    range.selectNodeContents(editor)
    range.collapse(false)
    window.getSelection()!.removeAllRanges()
    window.getSelection()!.addRange(range)
    fireEvent.input(editor)
  }
  await screen.findAllByText(name === 'a use case card' ? 'Title' : 'Writer')
  return container
}

beforeAll(() => {
  Element.prototype.scrollIntoView ??= vi.fn()
  vi.stubGlobal('IntersectionObserver', vi.fn(() => ({ observe: vi.fn(), unobserve: vi.fn(), disconnect: vi.fn() })))
})
afterEach(cleanup)

describe.each(places)('the icon in %s', (name, element) => {
  const robot = getAgentAvatarUri('a')

  it('loads without credentials or referrer and replaces the robot once loaded', async () => {
    const container = await show(name, element, ICON)
    const icons = images(container).filter(img => img.getAttribute('src') === ICON)
    expect(icons).toHaveLength(1)
    expect(icons[0]).toHaveAttribute('crossorigin', 'anonymous')
    expect(icons[0]).toHaveAttribute('referrerpolicy', 'no-referrer')
    expect(shown(container)).toEqual([robot])

    fireEvent.load(icons[0])
    expect(shown(container)).toEqual([ICON])
  })

  it('stays the robot when the icon fails', async () => {
    const container = await show(name, element, ICON)
    images(container).filter(img => img.getAttribute('src') === ICON).forEach(img => fireEvent.error(img))
    expect(shown(container)).toEqual([robot])
  })

  it('is the robot alone for an address that is not accepted', async () => {
    const container = await show(name, element, '/api/v1/icon.png')
    expect(images(container).map(img => img.getAttribute('src'))).toEqual([robot])
  })
})

it('starts with the robot again when an icon that had loaded comes back', () => {
  const { container, rerender } = render(<AgentIcon agentId="a" icon={ICON} />)
  fireEvent.load(images(container)[1])
  expect(shown(container)).toEqual([ICON])

  rerender(<AgentIcon agentId="b" icon={null} />)
  expect(shown(container)).toEqual([getAgentAvatarUri('b')])

  rerender(<AgentIcon agentId="a" icon={ICON} />)
  expect(shown(container)).toEqual([getAgentAvatarUri('a')])
})
