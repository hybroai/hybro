import { cleanup, render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, describe, expect, it, vi } from 'vitest'

vi.mock('next/link', () => ({
  default: ({ children, href, prefetch: _prefetch, ...props }: React.ComponentProps<'a'> & { prefetch?: boolean }) => <a href={String(href)} {...props}>{children}</a>,
}))

import { MessageDots } from '@/components/sessions/message-dots'
import type { SessionState, SessionSummary, SessionSummaryStep } from '@/lib/api/session'

afterEach(cleanup)

const step = (number: number, state: SessionState = 'completed', reason: string | null = null): SessionSummaryStep => ({
  step_id: `step-${number}`, number, agent_id: 'agent-1', state, reason,
})
const session = (total: number, steps: SessionSummaryStep[]): SessionSummary => ({
  session_id: 'sess-1', client_label: null, client: { client_id: 'client-1', name: 'CI', has_token: true }, title: 'T',
  agents: [{ agent_id: 'agent-1', name: 'Test Agent' }], state: 'completed', reason: null, paused_agent_id: null, conversation_id: null,
  opened_at: '2026-12-25T00:00:00Z', last_activity_at: '2026-12-25T00:00:00Z', closed_at: null, total_steps: total, steps,
})
const range = (from: number, to: number) => Array.from({ length: to - from + 1 }, (_, index) => step(from + index))

/** What the row shows: each dot as its number and shape, each gap as its text. */
function drawn(container: HTMLElement) {
  return [...container.querySelectorAll('[data-dot], [data-gap]')].map(element =>
    element.hasAttribute('data-gap') ? element.textContent : `${element.getAttribute('href')!.split('step-')[1]} ${element.getAttribute('data-dot')}`)
}

describe('MessageDots', () => {
  it('shows one dot for each message up to 10', () => {
    const { container, rerender } = render(<MessageDots session={session(1, [step(1)])} />)
    expect(drawn(container)).toEqual(['1 dot'])
    expect(screen.getByText('1 message: Completed')).toBeInTheDocument()

    rerender(<MessageDots session={session(10, range(1, 10))} />)
    expect(drawn(container)).toHaveLength(10)
    expect(screen.getByText('10 messages, the last one: Completed')).toBeInTheDocument()

    rerender(<MessageDots session={session(0, [])} />)
    expect(drawn(container)).toEqual([])
    expect(screen.getByText('No messages')).toBeInTheDocument()
  })

  it('gives each state its shape', () => {
    const states = [step(1), step(2, 'waiting_on_owner'), step(3, 'waiting_on_client'), step(4, 'working'), step(5, 'failed'), step(6, 'failed', 'canceled:client_canceled'), step(7, 'denied')]
    const { container } = render(<MessageDots session={session(7, states)} />)
    expect(drawn(container)).toEqual(['1 dot', '2 ring', '3 ring', '4 arc', '5 cross', '6 dot', '7 dot'])
  })

  it('shows the first, two that matter and the last two above 10, with the size of each gap', () => {
    const { container, rerender } = render(<MessageDots session={session(11, [step(1), step(10), step(11, 'working')])} />)
    expect(drawn(container)).toEqual(['1 dot', '+8', '10 dot', '11 arc'])

    rerender(<MessageDots session={session(60, [step(1), step(10, 'failed'), step(20, 'failed'), step(30, 'failed'), step(59), step(60)])} />)
    expect(drawn(container)).toEqual(['1 dot', '+18', '20 cross', '+9', '30 cross', '+28', '59 dot', '60 dot'])
    expect(screen.getByText('60 messages, the last one: Completed')).toBeInTheDocument()
  })

  it('prefers a message that waits to newer ones that failed', () => {
    const steps = [step(1), step(5, 'waiting_on_owner'), step(20, 'failed'), step(30, 'failed'), step(59), step(60)]
    const { container } = render(<MessageDots session={session(60, steps)} />)
    expect(drawn(container)).toEqual(['1 dot', '+3', '5 ring', '+24', '30 cross', '+28', '59 dot', '60 dot'])
  })

  it('links a dot to its message for the mouse only, whatever text its id is', () => {
    const odd = { ...step(1), step_id: 'a/b&c=1#d' }
    const { container } = render(<MessageDots session={session(1, [odd])} />)
    const dot = container.querySelector('[data-dot]')!
    const link = new URL(dot.getAttribute('href')!, 'http://localhost')
    expect(link.pathname).toBe('/sessions/sess-1')
    expect(link.searchParams.get('message')).toBe('a/b&c=1#d')
    expect(dot).toHaveAttribute('tabindex', '-1')
    expect(screen.queryByRole('link')).toBeNull()
  })

  it('says which message a dot is', async () => {
    const { container } = render(<MessageDots session={session(12, [step(1), step(3, 'waiting_on_owner'), step(11), step(12)])} />)
    expect(screen.queryByRole('tooltip')).toBeNull()
    await userEvent.hover(container.querySelectorAll('[data-dot]')[1])
    expect(screen.getByRole('tooltip')).toHaveTextContent('Message 3 of 12, Test AgentNeeds approval')
    await userEvent.unhover(container.querySelectorAll('[data-dot]')[1])
    expect(screen.queryByRole('tooltip')).toBeNull()
  })
})
