import { afterEach, describe, expect, it, vi } from 'vitest'
import type { SessionSummary } from '@/lib/api/session'
import {
  DEFAULT_SESSION_LIST_STATE,
  applySessionListState,
  hasActiveFilters,
  hasLocalFilters,
  naturalDir,
  parseSessionListState,
  rangeStart,
  serializeSessionListState,
  sessionName,
  type SessionListState,
} from '@/lib/session-list-state'

afterEach(() => { vi.unstubAllEnvs() })

const NOW = new Date(2026, 9, 15, 12).getTime()
const at = (month: number, day: number, hour = 0, minute = 0) => new Date(2026, month - 1, day, hour, minute).toISOString()

const session = (id: string, overrides: Partial<SessionSummary> = {}): SessionSummary => ({
  session_id: id,
  client_label: `Client ${id}`,
  client: { client_id: 'no_token', name: 'No token', has_token: false },
  title: `Request ${id}`,
  agents: [{ agent_id: 'travel', name: 'Travel Planner Agent' }],
  state: 'completed',
  reason: null,
  paused_agent_id: null,
  conversation_id: `conv-${id}`,
  opened_at: at(10, 15, 9),
  last_activity_at: at(10, 15, 9, 5),
  closed_at: null,
  total_steps: 0,
  steps: [],
  ...overrides,
})
const hybroChat = { client_id: 'hybro_orchestrator', name: 'Hybro Orchestrator Agent', has_token: false }

const sessions = [
  session('a', { title: 'Generate a travel plan', client_label: 'Northside buyer agent', state: 'waiting_on_owner', opened_at: at(10, 14, 21), last_activity_at: at(10, 14, 21), total_steps: 3 }),
  session('b', { title: 'Weather in Kyoto', client_label: 'Blossom Lettings client', opened_at: at(10, 15, 9, 46), last_activity_at: at(10, 15, 9, 47), total_steps: 12 }),
  session('c', { title: null, client_label: 'Blossom Lettings client', state: 'closed', opened_at: at(9, 1), last_activity_at: at(9, 2) }),
]
const ids = (list: SessionSummary[]) => list.map(item => item.session_id)
const parse = (query: string) => parseSessionListState(new URLSearchParams(query))
const apply = (patch: Partial<SessionListState>, list = sessions) =>
  ids(applySessionListState(list, { ...DEFAULT_SESSION_LIST_STATE, ...patch }, NOW))

describe('session list URL state', () => {
  it('round-trips every filter and the sort', () => {
    const state: SessionListState = {
      q: 'kyoto',
      status: ['waiting_on_owner', 'canceled'],
      client: ['client_ci', 'no_token'],
      agent: 'agent/1 &',
      rule: 'rule_1',
      created: '7d',
      updated: '30d',
      failed: true,
      sort: 'messages',
      dir: 'asc',
    }
    expect(parse(serializeSessionListState(state))).toEqual(state)
  })

  it('omits defaults and ignores unknown values', () => {
    expect(serializeSessionListState(DEFAULT_SESSION_LIST_STATE)).toBe('')
    expect(parse('status=bogus,closed,closed,toString&created=forever&updated=1y&sort=x&dir=up'))
      .toEqual({ ...DEFAULT_SESSION_LIST_STATE, status: ['closed'] })
  })

  it('reads the failed ones only of the last 30 days', () => {
    expect(parse('updated=30d&failed=1').failed).toBe(true)
    for (const query of ['failed=1', 'updated=7d&failed=1', 'updated=30d&failed=0', 'updated=30d']) expect(parse(query).failed).toBe(false)
  })

  it('keeps only ids the server accepts, at most 100 clients, each once', () => {
    const params = new URLSearchParams()
    for (const value of ['client_a', '', 'a/b', 'has space', 'x'.repeat(129), 'x'.repeat(128), 'no_token', 'client_a']) params.append('client', value)
    expect(parseSessionListState(params).client).toEqual(['client_a', 'x'.repeat(128), 'no_token'])

    const many = Array.from({ length: 120 }, (_, index) => `client=client_${index}`).join('&')
    expect(parse(many).client).toHaveLength(100)

    expect(parse(`agent=${'x'.repeat(257)}&rule=%20%20`)).toEqual(DEFAULT_SESSION_LIST_STATE)
    expect(parse(`agent=${'x'.repeat(256)}&rule=%20rule_1%20`)).toMatchObject({ agent: 'x'.repeat(256), rule: 'rule_1' })
  })

  it('reads old addresses', () => {
    expect(parse('status=waiting_on_owner,completed').status).toEqual(['waiting_on_owner', 'completed'])
    expect(parse('client=a&client=b').client).toEqual(['a', 'b'])
    expect(parse('name=plan').q).toBe('plan')
    expect(parse('name=plan&q=kyoto').q).toBe('kyoto')
    expect(parse('sort=name')).toMatchObject({ sort: 'name', dir: 'desc' })
  })

  it('tells filters from the sort, and those of the browser from the others', () => {
    expect(hasActiveFilters(DEFAULT_SESSION_LIST_STATE)).toBe(false)
    expect(hasActiveFilters({ ...DEFAULT_SESSION_LIST_STATE, sort: 'name' })).toBe(false)
    for (const patch of [{ client: ['x'] }, { agent: 'x' }, { rule: 'x' }, { updated: '7d' as const }]) {
      expect(hasActiveFilters({ ...DEFAULT_SESSION_LIST_STATE, ...patch })).toBe(true)
      expect(hasLocalFilters({ ...DEFAULT_SESSION_LIST_STATE, ...patch })).toBe(false)
    }
    for (const patch of [{ q: 'x' }, { status: ['failed' as const] }, { created: '7d' as const }]) {
      expect(hasActiveFilters({ ...DEFAULT_SESSION_LIST_STATE, ...patch })).toBe(true)
      expect(hasLocalFilters({ ...DEFAULT_SESSION_LIST_STATE, ...patch })).toBe(true)
    }
    expect(hasLocalFilters({ ...DEFAULT_SESSION_LIST_STATE, q: '  ' })).toBe(false)
  })
})

describe('rangeStart', () => {
  const local = (range: Parameters<typeof rangeStart>[0], now: number) => new Date(rangeStart(range, now)!).toString().slice(0, 21)

  it('starts at midnight, so many days ago that today is the last one', () => {
    expect(rangeStart('any', NOW)).toBeNull()
    expect(local('today', NOW)).toBe('Thu Oct 15 2026 00:00')
    expect(local('7d', NOW)).toBe('Fri Oct 09 2026 00:00')
    expect(local('30d', NOW)).toBe('Wed Sep 16 2026 00:00')
    // The same all day, so the list is not asked for again.
    expect(rangeStart('30d', NOW + 11 * 3_600_000)).toBe(rangeStart('30d', NOW))
  })

  it('starts at midnight also over a change of the clock', () => {
    vi.stubEnv('TZ', 'America/New_York')
    const now = new Date(2026, 10, 3, 12).getTime()
    expect(new Date(rangeStart('7d', now)!).toISOString()).toBe('2026-10-28T04:00:00.000Z')
    expect(new Date(rangeStart('today', now)!).toISOString()).toBe('2026-11-03T05:00:00.000Z')
  })
})

describe('applySessionListState', () => {
  it('sorts by the last activity by default', () => {
    expect(apply({})).toEqual(['b', 'a', 'c'])
  })

  it('searches names, clients, client labels, agents, and session ids', () => {
    expect(apply({ q: 'kyoto' })).toEqual(['b'])
    expect(apply({ q: ' Northside ' })).toEqual(['a'])
    expect(apply({ q: 'no token' })).toEqual(['b', 'a', 'c'])
    expect(apply({ q: 'travel planner' })).toEqual(['b', 'a', 'c'])
    expect(apply({ q: 'C' })).toContain('c')
  })

  it('filters by the word a session shows', () => {
    const list = [
      session('owner', { state: 'waiting_on_owner' }),
      session('client', { state: 'waiting_on_client' }),
      session('chat', { state: 'waiting_on_client', client: hybroChat }),
      session('failed', { state: 'failed', reason: 'agent_failed' }),
      session('canceled', { state: 'failed', reason: 'canceled:client_canceled' }),
    ]
    expect(apply({ status: ['waiting_on_client'] }, list)).toEqual(['client'])
    expect(apply({ status: ['needs_answer'] }, list)).toEqual(['chat'])
    expect(apply({ status: ['failed'] }, list)).toEqual(['failed'])
    expect(apply({ status: ['canceled'] }, list)).toEqual(['canceled'])
    expect(apply({ status: ['waiting_on_owner', 'failed'] }, list)).toEqual(['owner', 'failed'])
    // In the order of who has to act.
    expect(apply({ sort: 'status', dir: 'asc' }, list)).toEqual(['owner', 'chat', 'failed', 'client', 'canceled'])
  })

  it('filters by the day a session was created', () => {
    expect(apply({ created: 'today' })).toEqual(['b'])
    expect(apply({ created: '30d' })).toEqual(['b', 'a'])
  })

  it('leaves the filters of the backend to the backend', () => {
    expect(apply({ client: ['client_ci'], agent: 'x', rule: 'x', updated: 'today' })).toEqual(['b', 'a', 'c'])
  })

  it('sorts by any field in either direction, ties by the last activity', () => {
    expect(apply({ sort: 'created', dir: 'asc' })).toEqual(['c', 'a', 'b'])
    expect(apply({ sort: 'name', dir: 'asc' })).toEqual(['a', 'c', 'b'])
    expect(apply({ sort: 'messages', dir: 'desc' })).toEqual(['b', 'a', 'c'])
    expect(apply({ sort: 'messages', dir: 'asc' })).toEqual(['c', 'a', 'b'])
    expect(apply({ sort: 'client', dir: 'asc' })).toEqual(['b', 'a', 'c'])
  })

  it('starts each field in its natural order', () => {
    expect((['name', 'client', 'status', 'created', 'updated', 'messages'] as const).map(naturalDir))
      .toEqual(['asc', 'asc', 'asc', 'desc', 'desc', 'desc'])
  })

  it('sorts Hybro Chat by the name it shows, and never by a label', () => {
    const list = [
      session('chat', { client: hybroChat }),
      session('hy', { client: { client_id: 'c1', name: 'Hybro Zed', has_token: true } }),
      session('none', { client_label: 'Aaa' }),
    ]
    expect(apply({ sort: 'client', dir: 'asc' }, list)).toEqual(['chat', 'hy', 'none'])
  })
})

describe('sessionName', () => {
  it('uses the title, or a fallback for a session without one', () => {
    expect(sessionName(sessions[0])).toBe('Generate a travel plan')
    expect(sessionName(sessions[2])).toBe('Untitled session')
  })
})
