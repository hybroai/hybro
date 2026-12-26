import type { LogEntry } from '@/lib/api/diagnostics'

/** An entry as the diagnostics API gives it; invented values. A higher id is newer. */
export function logEntry(id: number, overrides: Partial<LogEntry> = {}): LogEntry {
  return {
    id: String(id),
    timestamp: new Date(Date.UTC(2026, 11, 26, 12) - (1000 - id) * 60_000).toISOString(),
    level: 'info',
    event: 'startup_completed',
    trace_id: null,
    fields: {},
    ...overrides,
  }
}
