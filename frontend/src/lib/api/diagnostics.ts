// The stored log (backend `api_gateway/routes/diagnostics_routes.py`), for the owner only.
import { apiGet } from '../api-client'
import { getApiUrl } from '../utils'

export interface LogEntry {
  id: string
  timestamp: string
  level: string
  event: string
  trace_id: string | null
  fields: Record<string, unknown>
}

export interface LogFilter {
  /** This level and the more serious ones. */
  level?: string
  since?: string
  /** Only entries older than the one with this id. */
  before?: string | null
}

export interface LogPage {
  /** Newest first. */
  entries: LogEntry[]
  /** For the next page; null when there is none. */
  before: string | null
}

export const LOG_PAGE = 50
/** The backend waits 30 s for a database that is gone; nobody waits that long for a log. */
const READ_LIMIT_MS = 10_000

/**
 * One page of the log. Hybro stores what happened in general and every warning in two places,
 * with one id for an entry that is in both. Both are read with the same filter and put together
 * here; what the cut leaves out comes with the next page, so nothing is skipped.
 */
export async function readLog(filter: LogFilter, signal?: AbortSignal): Promise<LogPage> {
  const query = new URLSearchParams({ limit: String(LOG_PAGE) })
  for (const [name, value] of Object.entries(filter)) if (value) query.set(name, value)
  const read = (store: 'events' | 'logs') =>
    apiGet<{ items: LogEntry[]; next_before: string | null }>(getApiUrl(`diagnostics/${store}?${query}`), undefined, signal, READ_LIMIT_MS)
  const [events, logs] = await Promise.all([read('events'), read('logs')])

  const all = [...new Map([...events.items, ...logs.items].map(entry => [entry.id, entry])).values()]
    .sort((a, b) => (a.id < b.id ? 1 : -1))
  const entries = all.slice(0, LOG_PAGE)
  const more = all.length > LOG_PAGE || events.next_before !== null || logs.next_before !== null
  return { entries, before: more ? entries[entries.length - 1].id : null }
}
