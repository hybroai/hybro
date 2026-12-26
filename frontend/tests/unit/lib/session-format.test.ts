import { describe, expect, it } from 'vitest'
import { formatSessionDuration, formatSessionTime, sessionClientName } from '@/lib/session-format'

describe('session formatting', () => {
  it('calls the client of the built-in chat Hybro Chat, whatever its record says', () => {
    expect(sessionClientName({ client: { client_id: 'hybro_orchestrator', name: 'Hybro orchestrator', has_token: false } })).toBe('Hybro Chat')
    expect(sessionClientName({ client: { client_id: 'client-1', name: 'GitHub Actions', has_token: true } })).toBe('GitHub Actions')
  })

  it('formats times in English regardless of the browser locale', () => {
    expect(formatSessionTime('2026-10-14T18:04:58Z', 'UTC')).toBe('Oct 14, 6:04 PM')
    expect(formatSessionTime('not a date', 'UTC')).toBe('')
    expect(formatSessionTime(null, 'UTC')).toBe('')
  })

  it('formats durations compactly', () => {
    expect(formatSessionDuration(28807)).toBe('29s')
    expect(formatSessionDuration(130000)).toBe('2m 10s')
    expect(formatSessionDuration(null)).toBe('')
  })
})
