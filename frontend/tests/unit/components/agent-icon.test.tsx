import { afterEach, beforeAll, describe, expect, it, vi } from 'vitest'
import { fireEvent } from '@testing-library/react'
import { cleanup, render, screen } from '../../utils/test-utils'
import { createAgent } from '../../fixtures'
import type { AgentResponseDetail } from '@/lib/selectors/conversation-types'
import { getAgentAvatarUri } from '@/lib/agent-avatar'
import type { UseCaseTemplate } from '@/lib/use-case-templates'
import { Youtube } from 'lucide-react'

const ICON = 'https://icons.example/agent.png'

const data = vi.hoisted(() => ({ catalog: [] as unknown[] }))

vi.mock('@/hooks/room/useAgentCatalog', () => ({ useCachedAgentCatalog: () => data.catalog }))

import { AgentIcon } from '@/components/agent-icon'
import { AgentCard } from '@/components/conversation/AgentCard'
import { AgentResponseDetailPane } from '@/components/conversation/AgentResponseDetailPane'
import { RoomChatInput } from '@/components/room-chat-input'
import { UseCaseCard } from '@/components/use-case-card'

const display = { label: 'Completed', tone: 'done', ariaLabel: 'Completed' } as const
const template: UseCaseTemplate = {
  id: 't', icon: Youtube, title: 'Title', description: 'Text', prefillMessage: '', tag: null,
  agents: [{ agentId: 'a', agentName: 'Writer' }],
}

const agentWith = (icon: string) => createAgent({ agent_id: 'a', name: 'Writer', icon_url: icon })

const places: [string, (icon: string) => React.ReactElement][] = [
  ['the agent call in Chat', () =>
    <AgentCard agentId="a" agentName="Writer" taskDescription="" display={display} />],
  ['the detail pane in Chat', () =>
    <AgentResponseDetailPane onClose={vi.fn()} detail={{
      messageId: 'm', agentId: 'a', agentName: 'Writer', display, taskDescription: '',
      content: 'Text', isStreaming: false,
    } as unknown as AgentResponseDetail} />],
  ['the @ list', icon => <RoomChatInput onSubmit={vi.fn()} agents={[{ id: 'a', name: 'Writer', iconUrl: icon }]} />],
  ['a use case card', icon => <UseCaseCard template={template} catalog={[agentWith(icon)]} onClick={vi.fn()} />],
]

const isShown = (img: HTMLImageElement) => img.style.display !== 'none' && !img.classList.contains('hidden')
const images = (container: HTMLElement) => Array.from(container.querySelectorAll<HTMLImageElement>('img'))
const shown = (container: HTMLElement) => images(container).filter(isShown).map(img => img.getAttribute('src'))

async function show(name: string, element: (icon: string) => React.ReactElement, icon: string) {
  data.catalog = [agentWith(icon)]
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
