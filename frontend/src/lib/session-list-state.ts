// The search, filters and order of the sessions list, kept in the URL so Back,
// refresh, and shared links return to the same view.
import type { SessionSummary } from '@/lib/api/session'
import { sessionClientLabel, sessionClientName } from '@/lib/session-format'
import { SESSION_STATUS, sessionStatus, type SessionStatus } from '@/lib/status'

export type SessionSortField = 'updated' | 'created' | 'name' | 'client' | 'status' | 'messages'
export type SessionSortDir = 'asc' | 'desc'
export type SessionTimeRange = 'any' | 'today' | '7d' | '30d'

export interface SessionListState {
  q: string
  status: SessionStatus[]
  /** Client ids. */
  client: string[]
  /** An agent id, or ''. */
  agent: string
  /** A rule id, or ''. */
  rule: string
  created: SessionTimeRange
  updated: SessionTimeRange
  /** Only those that failed; never without `updated` 30d, as the figures count them. */
  failed: boolean
  sort: SessionSortField
  dir: SessionSortDir
}

export const DEFAULT_SESSION_LIST_STATE: SessionListState = {
  q: '',
  status: [],
  client: [],
  agent: '',
  rule: '',
  created: 'any',
  updated: 'any',
  failed: false,
  sort: 'updated',
  dir: 'desc',
}

// The list's query string, kept per tab so a session's back link returns to it.
export const SESSION_LIST_QUERY_STORAGE_KEY = 'hybro:sessions-list-query'

const TIME_RANGES: SessionTimeRange[] = ['any', 'today', '7d', '30d']
const SORT_FIELDS: SessionSortField[] = ['updated', 'created', 'name', 'client', 'status', 'messages']
// The ids the list route accepts, and how many clients at once.
const CLIENT_ID_PATTERN = /^[A-Za-z0-9._:-]{1,128}$/
const MAX_CLIENT_FILTER = 100
const MAX_ID_LENGTH = 256
const UNTITLED = 'Untitled session'

export function sessionName(session: Pick<SessionSummary, 'title'>): string {
  return session.title?.trim() || UNTITLED
}

export function sessionStatusOf(session: SessionSummary): SessionStatus {
  return sessionStatus({ state: session.state, reason: session.reason, clientId: session.client.client_id })
}

/** The order a field starts with: A to Z, who has to act first, else the newest or the most first. */
export function naturalDir(field: SessionSortField): SessionSortDir {
  return field === 'name' || field === 'client' || field === 'status' ? 'asc' : 'desc'
}

function timeRange(value: string | null): SessionTimeRange {
  return TIME_RANGES.find(range => range === value) ?? 'any'
}

function identifier(value: string | null): string {
  const id = value?.trim() ?? ''
  return id.length <= MAX_ID_LENGTH ? id : ''
}

export function parseSessionListState(params: URLSearchParams): SessionListState {
  // A value the server would refuse is left out, so a hand-edited URL never
  // makes a list request that cannot succeed.
  const status = (params.get('status') ?? '')
    .split(',')
    .filter((value): value is SessionStatus => Object.hasOwn(SESSION_STATUS, value))
  return {
    // `name` was a filter of its own.
    q: params.get('q') ?? params.get('name') ?? '',
    status: [...new Set(status)],
    client: [...new Set(params.getAll('client').filter(value => CLIENT_ID_PATTERN.test(value)))].slice(0, MAX_CLIENT_FILTER),
    agent: identifier(params.get('agent')),
    rule: identifier(params.get('rule')),
    created: timeRange(params.get('created')),
    updated: timeRange(params.get('updated')),
    failed: params.get('failed') === '1' && params.get('updated') === '30d',
    sort: SORT_FIELDS.find(field => field === params.get('sort')) ?? 'updated',
    dir: params.get('dir') === 'asc' ? 'asc' : 'desc',
  }
}

export function serializeSessionListState(state: SessionListState): string {
  const params = new URLSearchParams()
  if (state.q) params.set('q', state.q)
  if (state.status.length) params.set('status', state.status.join(','))
  for (const client of state.client) params.append('client', client)
  if (state.agent) params.set('agent', state.agent)
  if (state.rule) params.set('rule', state.rule)
  if (state.created !== 'any') params.set('created', state.created)
  if (state.updated !== 'any') params.set('updated', state.updated)
  if (state.failed) params.set('failed', '1')
  if (state.sort !== 'updated') params.set('sort', state.sort)
  if (state.dir !== 'desc') params.set('dir', state.dir)
  return params.toString()
}

/** The filters the browser applies, to the loaded sessions only. */
export function hasLocalFilters(state: SessionListState): boolean {
  return Boolean(state.q.trim() || state.status.length || state.created !== 'any')
}

/** The filters the backend applies, to every session. */
export function hasBackendFilters(state: SessionListState): boolean {
  return Boolean(state.client.length || state.agent || state.rule || state.updated !== 'any')
}

export function hasActiveFilters(state: SessionListState): boolean {
  return hasLocalFilters(state) || hasBackendFilters(state)
}

/** Midnight of the range's first day, with today as its last, in the browser's zone. */
export function rangeStart(range: SessionTimeRange, now: number = Date.now()): number | null {
  if (range === 'any') return null
  const start = new Date(now)
  start.setHours(0, 0, 0, 0)
  start.setDate(start.getDate() - { today: 0, '7d': 6, '30d': 29 }[range])
  return start.getTime()
}

function matchesSearch(session: SessionSummary, needle: string): boolean {
  if (!needle) return true
  return [
    sessionName(session),
    sessionClientName(session),
    sessionClientLabel(session) ?? '',
    session.session_id,
    ...session.agents.flatMap(agent => [agent.name ?? '', agent.agent_id]),
  ].join('\n').toLowerCase().includes(needle)
}

const STATUS_ORDER = Object.keys(SESSION_STATUS)

function compare(a: SessionSummary, b: SessionSummary, field: SessionSortField): number {
  switch (field) {
    case 'name':
      return sessionName(a).localeCompare(sessionName(b), 'en')
    case 'client':
      return sessionClientName(a).localeCompare(sessionClientName(b), 'en')
    case 'status':
      return STATUS_ORDER.indexOf(sessionStatusOf(a)) - STATUS_ORDER.indexOf(sessionStatusOf(b))
    case 'messages':
      return a.total_steps - b.total_steps
    case 'created':
      return Date.parse(a.opened_at) - Date.parse(b.opened_at)
    case 'updated':
      return Date.parse(a.last_activity_at) - Date.parse(b.last_activity_at)
  }
}

/** The loaded sessions that fit the browser's filters, in order. */
export function applySessionListState(
  sessions: readonly SessionSummary[],
  state: SessionListState,
  now: number = Date.now(),
): SessionSummary[] {
  const needle = state.q.trim().toLowerCase()
  const created = rangeStart(state.created, now)
  const sign = state.dir === 'asc' ? 1 : -1
  return sessions
    .filter(session => (
      matchesSearch(session, needle)
      && (!state.status.length || state.status.includes(sessionStatusOf(session)))
      && (created === null || Date.parse(session.opened_at) >= created)
    ))
    // Ties fall back to the most recently active first.
    .sort((a, b) => sign * compare(a, b, state.sort) || compare(b, a, 'updated'))
}
