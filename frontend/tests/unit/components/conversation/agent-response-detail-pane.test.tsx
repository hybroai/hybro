import React from 'react'
import { describe, expect, it, vi } from 'vitest'
import userEvent from '@testing-library/user-event'
import { cleanup, render, screen, within } from '../../../utils/test-utils'
import { AgentResponseDetailPane } from '@/components/conversation/AgentResponseDetailPane'
import type { AgentResponseDetail } from '@/lib/selectors/conversation-types'
import { TASK_STATE } from '@/lib/types/sse'

vi.mock('next/link', () => ({
  default: ({ children, href, onClick, ...rest }: { children: React.ReactNode; href: string; onClick?: React.MouseEventHandler; [k: string]: unknown }) => (
    <a href={href} onClick={onClick} {...rest}>{children}</a>
  ),
}))

const detail: AgentResponseDetail = {
  messageId: 'agent-1',
  agentId: 'researcher-1',
  agentName: 'Researcher Alex',
  display: {
    label: 'Completed',
    tone: 'done',
    ariaLabel: 'Researcher Alex completed',
  },
  taskDescription: 'Research a2a agents',
  content: '# Report\n\nA2A findings.',
  isStreaming: false,
  taskStatus: TASK_STATE.COMPLETED,
  taskStatusMessage: null,
  taskError: null,
  requestMessage: {
    id: 'user-1',
    conversationId: 'room-1',
    messageType: 'user',
    content: 'help me research a2a agents',
    senderName: 'User',
    timestamp: '2026-01-01T00:00:00.000Z',
    source: 'db',
    sourceVersion: 1,
    displayType: 'user-bubble',
    isEphemeral: false,
    createdAt: 0,
    updatedAt: 0,
  },
}

describe('AgentResponseDetailPane', () => {
  it('renders a full-width pane header and matching response body', () => {
    const { container } = render(<AgentResponseDetailPane detail={detail} onClose={vi.fn()} />)

    expect(screen.getByTestId('agent-response-detail-pane')).toBeInTheDocument()
    const sticky = screen.getByTestId('agent-response-detail-sticky')
    expect(sticky).toBeInTheDocument()
    expect(within(sticky).getByTestId('agent-response-detail-header')).toBeInTheDocument()
    expect(sticky.querySelector('.conversation-agent-card')).toBeNull()
    expect(container.querySelector('.conversation-detail-agent-header')).toBeTruthy()
    expect(within(sticky).getByRole('button', { name: /close agent response/i })).toBeInTheDocument()
    expect(screen.getByText('Researcher Alex')).toBeInTheDocument()
    expect(screen.getByRole('status', { name: 'Researcher Alex completed' })).toHaveTextContent('Completed')
    expect(screen.queryByText('help me research a2a agents')).not.toBeInTheDocument()
    expect(screen.getByRole('heading', { name: 'Report' })).toBeInTheDocument()
    expect(screen.getByText('A2A findings.')).toBeInTheDocument()
  })

  it('links the name to the page of the agent, and only writes the name of a part of Hybro', () => {
    cleanup()
    render(<AgentResponseDetailPane detail={detail} onClose={vi.fn()} />)
    const name = screen.getByText('Researcher Alex')
    expect(name).toHaveAttribute('href', '/agents/researcher-1')
    expect(name).toHaveClass('text-link')
    cleanup()
    render(<AgentResponseDetailPane detail={{ ...detail, agentId: undefined, agentName: 'Someone' }} onClose={vi.fn()} />)
    expect(screen.queryByRole('link', { name: 'Someone' })).not.toBeInTheDocument()
    expect(screen.getByText('Someone')).not.toHaveClass('text-link')
  })

  it('groups A2A text before data while preserving order within each type', async () => {
    const view = render(
      <AgentResponseDetailPane
        detail={{
          ...detail,
          content: 'FLATTENED OUTPUT MUST NOT RENDER',
          parts: [
            { kind: 'data', data: { client: 'Acme SaaS Inc.', premium: 37200 } },
            { kind: 'text', text: 'Submission prepared.' },
            { kind: 'text', text: '{"declared":"text"}' },
          ],
          artifacts: [{
            artifactId: 'quote-file',
            name: 'quote.pdf',
            parts: [{
              kind: 'file',
              file: { fileId: 'quote-file', name: 'quote.pdf', mime_type: 'application/pdf' },
            }],
          }],
        }}
        onClose={vi.fn()}
      />,
    )

    const pane = within(view.container).getByTestId('agent-response-detail-pane')
    expect(within(pane).queryByText('FLATTENED OUTPUT MUST NOT RENDER')).not.toBeInTheDocument()
    expect(within(pane).getByText('Submission prepared.')).toBeInTheDocument()
    expect(within(pane).getByText('{"declared":"text"}')).toBeInTheDocument()
    const jsonToggle = within(pane).getByRole('button', { name: /json.*lines/i })
    expect(jsonToggle).toHaveAttribute('aria-expanded', 'false')
    const orderedParts = [...within(pane).getByTestId('agent-response-parts').children]
    expect(orderedParts).toHaveLength(3)
    expect(orderedParts[0]).toHaveTextContent('Submission prepared.')
    expect(orderedParts[1]).toHaveTextContent('{"declared":"text"}')
    expect(orderedParts[2]).toContainElement(jsonToggle)
    const fileButton = within(pane).getByRole('button', { name: 'quote.pdf' })
    expect(jsonToggle.compareDocumentPosition(fileButton) & Node.DOCUMENT_POSITION_FOLLOWING)
      .toBeTruthy()

    await userEvent.click(jsonToggle)

    expect(jsonToggle).toHaveAttribute('aria-expanded', 'true')
    expect(pane.querySelector('pre code')).toHaveTextContent('"premium": 37200')
  })

  it('shows quoted user context when the request message includes a quote', () => {
    render(
      <AgentResponseDetailPane
        detail={{
          ...detail,
          requestMessage: {
            ...detail.requestMessage!,
            quotedText: 'task-lifecycle -> Full task',
            quotedSenderName: 'Spec Agent',
          },
        }}
        onClose={vi.fn()}
      />,
    )

    expect(screen.getByTestId('agent-detail-quoted-context')).toBeInTheDocument()
    expect(screen.getByText('Quoted from Spec Agent')).toBeInTheDocument()
    expect(screen.getByText('task-lifecycle -> Full task')).toBeInTheDocument()
  })

  it('collapses the agent task by default and expands on click', async () => {
    const view = render(<AgentResponseDetailPane detail={detail} onClose={vi.fn()} />)

    const toggle = within(view.container).getByRole('button', { name: /expand task/i })
    const taskText = within(view.container).getByText('Research a2a agents')

    expect(toggle).toHaveAttribute('aria-expanded', 'false')
    expect(taskText).toHaveClass('conversation-detail-agent-task-text-collapsed')

    await userEvent.click(toggle)

    expect(toggle).toHaveAttribute('aria-expanded', 'true')
    expect(taskText).not.toHaveClass('conversation-detail-agent-task-text-collapsed')
  })

  it('renders the full published dispatch in the task detail region', async () => {
    const dispatchText = 'Assess the supplied submission and return a final quote.'
    const view = render(
      <AgentResponseDetailPane
        detail={{ ...detail, taskDescription: dispatchText }}
        onClose={vi.fn()}
      />,
    )

    const toggle = within(view.container).getByRole('button', { name: /expand task/i })
    await userEvent.click(toggle)

    expect(within(view.container).getByText(dispatchText)).toBeVisible()
  })

  it('closes from the header button', async () => {
    const onClose = vi.fn()
    const view = render(<AgentResponseDetailPane detail={detail} onClose={onClose} />)

    await userEvent.click(within(view.container).getByRole('button', { name: /close agent response/i }))

    expect(onClose).toHaveBeenCalled()
  })
})
