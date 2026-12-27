import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import type { SessionStep, SessionStepQuestion } from '@/lib/api/session'
import { Lanes } from '@/components/sessions/lanes'

const START = Date.parse('2026-12-25T08:00:00Z')
const MIN = 60_000
const at = (minutes: number) => new Date(START + minutes * MIN).toISOString()
const CLIENT = { client_id: 'client-1', name: 'GitHub Actions', has_token: true }

function step(id: number, from: number, to: number | null, overrides: Partial<SessionStep> = {}): SessionStep {
  return {
    step_id: `cr-${id}`, client_id: 'client-1', prompt: `Prompt ${id}`, files: [], agent_id: 'agent-1', agent_name: 'Build Agent', skill: null,
    chosen_by: 'named', state: 'completed', reason: null, agent_message: null, result: null, reply_files: [], sent_at: at(from), started_at: at(from),
    finished_at: to === null ? null : at(to), duration_ms: null, questions: [], ...overrides,
  }
}
function asked(by: 'system' | 'agent', from: number, to: number | null): SessionStepQuestion {
  return {
    question_id: `q-${from}`, asked_by: by, prompt_type: null, asked_at: at(from), items: [], outcome: to === null ? 'pending' : 'answered',
    resolved_at: to === null ? null : at(to), answers: [], answered_by: null, answered_by_client_id: null,
  }
}

function show(steps: SessionStep[], { client = CLIENT, now = 60, selected = null as string | null } = {}) {
  const onSelect = vi.fn()
  const onJump = vi.fn()
  const { container } = render(<Lanes steps={steps} client={client} now={START + now * MIN} selected={selected} onSelect={onSelect} onJump={onJump} />)
  const blocks = Array.from(container.querySelectorAll<HTMLElement>('[data-block]'))
  return {
    onSelect,
    onJump,
    blocks,
    /** Each block's start and width, in percent of the lane. */
    places: blocks.map(({ style }) => ['--left', '--width'].map(name => Math.round(parseFloat(style.getPropertyValue(name)) * 10) / 10)),
    parts: blocks.map(block => Array.from(block.querySelectorAll<HTMLElement>('[data-part]')).map(part => [part.dataset.part, Math.round(Number(part.style.flexGrow) * 100)])),
  }
}

afterEach(cleanup)

describe('Lanes', () => {
  it('has one lane for each agent, with a block for each message in the order of time', () => {
    const { places, parts, blocks } = show([
      step(1, 0, 1), step(2, 1, 3, { agent_id: 'agent-2', agent_name: 'Test Agent' }), step(3, 3, 4),
    ])
    expect(screen.getAllByRole('button').map(button => button.getAttribute('aria-label'))).toEqual(['Only Build Agent', 'Only Test Agent'])
    expect(places).toEqual([[0, 25], [75, 25], [25, 50]])
    expect(parts).toEqual([[['working', 100]], [['working', 100]], [['working', 100]]])
    // A narrow block keeps 10 px and ends inside its lane.
    expect(blocks[1]).toHaveClass('left-[min(var(--left),calc(100%-10px))]', 'w-[max(10px,var(--width))]')
  })

  it.each([
    ['approved, then done', { questions: [asked('system', 0, 1)] }, 4, [['owner', 25], ['working', 75]]],
    ['its agent asked the client', { questions: [asked('agent', 1, 2)] }, 4, [['working', 25], ['client', 25], ['working', 50]]],
    ['waits for the client now', { state: 'waiting_on_client', questions: [asked('agent', 1, null)] }, null, [['working', 50], ['client', 50]]],
    ['held now', { state: 'waiting_on_owner', questions: [asked('system', 0, null)] }, null, [['owner', 100]]],
    ['failed', { state: 'failed', reason: 'agent_failed' }, 2, [['failed', 100]]],
    ['failed after a question', { state: 'failed', reason: 'agent_failed', questions: [asked('agent', 1, 2)] }, 4, [['working', 25], ['client', 25], ['failed', 50]]],
    ['canceled', { state: 'failed', reason: 'canceled:client_canceled' }, 2, [['stopped', 100]]],
    ['refused', { state: 'rejected', questions: [asked('system', 0, 2)] }, 2, [['owner', 100], ['stopped', 0]]],
    ['denied at once', { state: 'denied' }, 0, [['stopped', 100]]],
    ['ended, but nobody knows when', { state: 'failed', reason: 'run_not_started' }, null, [['failed', 100]]],
  ] as [string, Partial<SessionStep>, number | null, [string, number][]][])('cuts a message that is %s into its parts', (_name, overrides, to, expected) => {
    expect(show([step(1, 0, to, overrides), step(2, 1, 2)], { now: 2 }).parts[0]).toEqual(expected)
  })

  it('shows a question from Hybro Chat as one for you', () => {
    const chat = { client_id: 'hybro_orchestrator', name: 'Hybro orchestrator', has_token: false }
    expect(show([step(1, 0, null, { state: 'waiting_on_client', questions: [asked('agent', 0, null)] })], { client: chat }).parts).toEqual([[['owner', 100]]])
  })

  it('shortens the pauses and a message held for 10 hours, so that the others can be seen', () => {
    const { places } = show([
      step(1, 0, 5), step(2, 600, 605), step(3, 610, null, { state: 'waiting_on_owner', questions: [asked('system', 610, null)] }),
    ], { now: 1210 })
    // 5 min of work, 5 of pause, 5 of work, 5 of pause, 5 of waiting.
    expect(places).toEqual([[0, 20], [40, 20], [80, 20]])
  })

  it('keeps 60 messages with pauses inside the lane and in order', () => {
    const { places } = show(Array.from({ length: 60 }, (_, index) => step(index, index * 90, index * 90 + 1)), { now: 60 * 90 })
    expect(places).toHaveLength(60)
    expect(places.every(([left, width], index) => left + width <= 100.1 && (index === 0 || left > places[index - 1][0]))).toBe(true)
  })

  it('goes to a message with the mouse only, and picks an agent by its name', () => {
    const { blocks, onJump, onSelect } = show([step(1, 0, 1), step(2, 1, 2)], { selected: 'agent-1' })
    expect(blocks[1]).toHaveAttribute('tabindex', '-1')
    expect(blocks[1].closest('[aria-hidden="true"]')).not.toBeNull()
    fireEvent.click(blocks[1])
    expect(onJump).toHaveBeenCalledWith('cr-2')
    const name = screen.getByRole('button', { name: 'Only Build Agent' })
    expect(name).toHaveAttribute('aria-pressed', 'true')
    fireEvent.click(name)
    expect(onSelect).toHaveBeenCalledWith(null)
  })
})
