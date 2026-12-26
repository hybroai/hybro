import { describe, expect, it } from 'vitest'
import { logEventText } from '@/lib/log-events'

const text = (event: string, fields: Record<string, unknown> = {}) => logEventText({ event, fields })

describe('logEventText', () => {
  it('says the common events in plain words', () => {
    expect(text('agent_deactivated')).toBe('Agent went offline')
    expect(text('agent_health_probe_failed')).toBe('Agent did not answer')
    expect(text('startup_completed')).toBe('Hybro started')
  })

  it.each([
    ['done', 'Agent finished its work'],
    ['failed', 'Agent could not finish'],
    ['canceled', 'Agent was stopped'],
    ['waiting', 'Agent is waiting for an answer'],
    ['something new', 'Step call ended'],
  ])('says how the work of an agent ended: %s', (state, words) => {
    expect(text('step_call_ended', { state })).toBe(words)
  })

  it('shows any other event by its own name', () => {
    expect(text('index_creation_failed')).toBe('Index creation failed')
    // Not a word that every object has.
    expect(text('constructor')).toBe('Constructor')
  })
})
