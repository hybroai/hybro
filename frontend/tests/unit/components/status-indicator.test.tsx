import { afterEach, describe, expect, it } from 'vitest'
import { cleanup, render, screen } from '@testing-library/react'
import { StatusIndicator } from '@/components/status-indicator'
import { roomStatusView, agentStatusView } from '@/lib/status'

afterEach(cleanup)

describe('StatusIndicator', () => {
  it('draws the icon and the label in the color of the state', () => {
    const { container } = render(<StatusIndicator view={agentStatusView('active')} />)
    expect(screen.getByText('Online').parentElement).toHaveClass('text-status-online')
    expect(container.querySelector('svg')).toHaveAttribute('aria-hidden', 'true')
  })

  it('turns the icon of a running state only, and never with reduced motion', () => {
    const running = render(<StatusIndicator view={roomStatusView('processing')!} />)
    expect(running.container.querySelector('svg')).toHaveClass('motion-safe:animate-spin')
    const waiting = render(<StatusIndicator view={roomStatusView('awaiting_input')!} />)
    expect(waiting.container.querySelector('svg')).not.toHaveClass('motion-safe:animate-spin')
  })

  it('keeps an accessible label when hidden visually', () => {
    render(<StatusIndicator view={agentStatusView('inactive')} hideLabel />)
    expect(screen.getByText('Offline').className).toContain('sr-only')
  })
})
