import { describe, expect, it } from 'vitest'
import {
  applyAgentListState, DEFAULT_AGENT_LIST_STATE, naturalAgentDir, parseAgentListState, serializeAgentListState, type AgentListState, type AgentRow,
} from '@/lib/agent-list-state'
import type { AgentGroup } from '@/lib/types/agent-group'
import { createAgent } from '../../fixtures'

const parse = (query: string) => parseAgentListState(new URLSearchParams(query))
const group = (id: string, name: string): AgentGroup => ({ group_id: id, name, type: 'user', owner_id: 'u', agents: [] })
const usage = (last: string) => ({ agent_id: '', sessions: 1, finished: 1, failed: 0, last_session_at: last, sessions_by_day: [], failed_by_day: [] })

const rows: AgentRow[] = [
  { agent: createAgent({ agent_id: 'b', name: 'Billing', description: 'Compares invoices', source: 'cloud' }), groups: [group('g1', 'Finance')], usage: usage('2026-10-10T10:00:00Z') },
  { agent: createAgent({ agent_id: 'n', name: 'never', source: 'local', status: 'inactive' }), groups: [] },
  { agent: createAgent({ agent_id: 'w', name: 'Weather', source: 'bundled', status: 'inactive', inactive_reason: 'provider_not_configured' }), groups: [group('g1', 'Finance'), group('g2', 'Travel')], usage: usage('2026-10-12T10:00:00Z') },
  { agent: createAgent({ agent_id: 'a', name: 'Another', source: 'bundled', status: 'inactive', inactive_reason: 'image_model_not_configured' }), groups: [] },
]
const apply = (patch: Partial<AgentListState>) => applyAgentListState(rows, { ...DEFAULT_AGENT_LIST_STATE, ...patch }).map(row => row.agent.agent_id)

describe('agents list address', () => {
  it('round-trips every filter and the sort', () => {
    const state: AgentListState = { q: 'a & b', status: 'provider', group: 'g/1', origin: 'bundled', sort: 'used', dir: 'desc', add: true }
    expect(parse(serializeAgentListState(state))).toEqual(state)
  })

  it('leaves defaults out and ignores unknown values', () => {
    expect(serializeAgentListState(DEFAULT_AGENT_LIST_STATE)).toBe('')
    expect(parse('status=toString&origin=hub&sort=x&dir=up&add=yes&tab=1')).toEqual(DEFAULT_AGENT_LIST_STATE)
    expect(parse('add=1').add).toBe(true)
  })
})

describe('applyAgentListState', () => {
  it('sorts by name, whatever its letters', () => {
    expect(apply({})).toEqual(['a', 'b', 'n', 'w'])
    expect(apply({ dir: 'desc' })).toEqual(['w', 'n', 'b', 'a'])
  })

  it('finds a name, a description and a group', () => {
    expect(apply({ q: ' INVOICES ' })).toEqual(['b'])
    expect(apply({ q: 'travel' })).toEqual(['w'])
    expect(apply({ q: 'nothing' })).toEqual([])
  })

  it('filters by status, group and origin, all together', () => {
    expect(apply({ status: 'online' })).toEqual(['b'])
    expect(apply({ status: 'offline' })).toEqual(['n'])
    expect(apply({ status: 'provider' })).toEqual(['w'])
    expect(apply({ status: 'image' })).toEqual(['a'])
    expect(apply({ group: 'g1' })).toEqual(['b', 'w'])
    expect(apply({ origin: 'local' })).toEqual(['n'])
    expect(apply({ group: 'g1', origin: 'bundled' })).toEqual(['w'])
  })

  it('keeps what was never used last in both directions', () => {
    expect(naturalAgentDir('used')).toBe('desc')
    expect(apply({ sort: 'used', dir: 'desc' })).toEqual(['w', 'b', 'a', 'n'])
    expect(apply({ sort: 'used', dir: 'asc' })).toEqual(['b', 'w', 'a', 'n'])
  })

  it('sorts by status and origin, then name', () => {
    expect(apply({ sort: 'status' })).toEqual(['b', 'w', 'a', 'n'])
    expect(apply({ sort: 'origin' })).toEqual(['a', 'w', 'n', 'b'])
  })
})
