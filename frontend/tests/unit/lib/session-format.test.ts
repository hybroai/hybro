import { describe, expect, it } from 'vitest'
import {
  formatAgo, formatDay, formatFileSize, formatMessageTime, formatSessionDuration, formatSessionTime, sessionClientName,
} from '@/lib/session-format'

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

  it.each([
    [400, '0 s'],
    [42_000, '42 s'],
    [59_600, '1 min'],
    [131_000, '2 min 11 s'],
    [3_900_000, '1 h 5 min'],
    [7_200_000, '2 h'],
    [null, ''],
    [-1, ''],
  ])('formats a duration of %s ms as "%s"', (ms, text) => {
    expect(formatSessionDuration(ms)).toBe(text)
  })

  it.each([
    [-5, 'Just now'],
    [59, 'Just now'],
    [60, '1 min ago'],
    [59 * 60, '59 min ago'],
    [60 * 60, '1 h ago'],
    [23 * 3600, '23 h ago'],
    [24 * 3600, 'Yesterday'],
    [48 * 3600, '2 days ago'],
  ])('says that %s s ago is "%s"', (seconds, text) => {
    const now = Date.parse('2026-12-25T18:00:00Z')
    expect(formatAgo(new Date(now - seconds * 1000).toISOString(), now)).toBe(text)
  })

  it('shows a day, as "Today" and with the year when that is another one', () => {
    const now = new Date(2026, 11, 26, 10).getTime()
    expect(formatDay(new Date(2026, 11, 26, 0, 5).toISOString(), now)).toBe('Today')
    expect(formatDay(new Date(2026, 11, 25, 23, 55).toISOString(), now)).toBe('Dec 25')
    expect(formatDay(new Date(2025, 10, 28).toISOString(), now)).toBe('Nov 28, 2025')
    expect(formatDay('not a date', now)).toBe('')
  })

  it('shows the time of a message, with its day when that is not today', () => {
    const today = new Date(2026, 11, 25).toDateString()
    expect(formatMessageTime(new Date(2026, 11, 25, 18, 26).toISOString(), today)).toBe('6:26 PM')
    expect(formatMessageTime(new Date(2026, 11, 24, 18, 26).toISOString(), today)).toBe('Dec 24, 6:26 PM')
    expect(formatMessageTime(null, today)).toBe('')

    // Safari puts "at" and no comma between the day and the time.
    const chrome = Object.getOwnPropertyDescriptor(Intl.DateTimeFormat.prototype, 'format')!
    Object.defineProperty(Intl.DateTimeFormat.prototype, 'format', {
      configurable: true,
      get() { return (date: Date) => (chrome.get!.call(this)(date) as string).replace(', ', ' at ') },
    })
    try {
      expect(formatMessageTime(new Date(2026, 11, 25, 18, 26).toISOString(), today)).toBe('6:26 PM')
    } finally {
      Object.defineProperty(Intl.DateTimeFormat.prototype, 'format', chrome)
    }
  })

  it.each([
    [0, '0 B'],
    [1023, '1023 B'],
    [1229, '1.2 KB'],
    [5 * 1024, '5 KB'],
    [38 * 1024 + 300, '38 KB'],
    [1024 * 1024 - 1, '1 MB'],
    [2.5 * 1024 * 1024, '2.5 MB'],
    [3 * 1024 ** 3, '3 GB'],
  ])('shows %s bytes as %s', (bytes, text) => {
    expect(formatFileSize(bytes)).toBe(text)
  })
})
