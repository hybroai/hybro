import { describe, expect, it } from 'vitest'
import { chartLines, dayName } from '@/lib/usage-chart'

describe('chartLines', () => {
  it.each([
    [0, [0, 1]], [1, [0, 1]], [3, [0, 1, 2, 3]], [4, [0, 1, 2, 3, 4]], [5, [0, 2, 4, 6]], [15, [0, 5, 10, 15]], [16, [0, 5, 10, 15, 20]],
    [40, [0, 10, 20, 30, 40]], [41, [0, 20, 40, 60]], [1234, [0, 500, 1000, 1500]], [70_000, [0, 20_000, 40_000, 60_000, 80_000]],
  ])('for a highest day of %i', (highest, lines) => {
    expect(chartLines(highest)).toEqual(lines)
  })
})

it('names a day by its own date, whatever the zone of the browser', () => {
  const zone = process.env.TZ
  try {
    for (const TZ of ['America/Los_Angeles', 'Pacific/Kiritimati', 'UTC']) {
      process.env.TZ = TZ
      expect(dayName('2026-12-05')).toBe('Dec 5')
    }
  } finally {
    process.env.TZ = zone
  }
})
