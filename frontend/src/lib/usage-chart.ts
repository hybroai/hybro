// The lines and labels of the chart on the Overview.

/** The values of the chart's lines: up to five from 0, in steps of 1, 2, 5, 10 and so on; the last holds `highest`. */
export function chartLines(highest: number): number[] {
  let step = 1
  for (let next = 0; highest > 4 * step; next += 1) step = [2, 5, 10][next % 3] * 10 ** Math.floor(next / 3)
  return Array.from({ length: Math.max(1, Math.ceil(highest / step)) + 1 }, (_, index) => index * step)
}

/** "Dec 5" for "2026-12-05". The date has no zone, so it is read and written in the same one. */
export function dayName(date: string): string {
  return new Date(date).toLocaleDateString('en-US', { month: 'short', day: 'numeric', timeZone: 'UTC' })
}
