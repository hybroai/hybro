import { describe, expect, it } from 'vitest'
import { groupRows, groupSize, memberName, searchGroups } from '@/lib/group-rows'
import type { UsageAgent } from '@/lib/api/session'
import type { AgentRow } from '@/lib/agent-list-state'
import { BILLING, DOCS, EMPTY, FINANCE, TRAVEL, WEATHER } from '../../utils/serve-groups'

const AGENTS: AgentRow[] = [WEATHER, BILLING, DOCS].map(agent => ({ agent }))
const used = (agent_id: string, last_session_at: string): UsageAgent => ({ agent_id, sessions: 1, finished: 1, failed: 0, last_session_at, sessions_by_day: [], failed_by_day: [] })
const FIGURES = [used('w', '2026-12-24T10:00:00Z'), used('b/1', '2026-12-25T10:00:00Z'), used('d', '2026-12-26T10:00:00Z')]

describe('groupRows', () => {
  it('shows every stored agent once, in its order, also one that is gone', () => {
    const [finance, travel, empty] = groupRows([FINANCE, TRAVEL, EMPTY], AGENTS, FIGURES)
    expect(finance.members.map(member => [member.id, member.row?.agent.name])).toEqual([['w', 'Weather Agent'], ['gone', undefined], ['b/1', 'Billing Agent']])
    expect(finance.members.map(memberName)).toEqual(['Weather Agent', 'Removed agent', 'Billing Agent'])
    expect([finance, travel, empty].map(row => groupSize(row))).toEqual(['3 agents', '1 agent', 'No agents'])
  })

  it('was last used when its last agent was, a removed one too', () => {
    expect(groupRows([FINANCE, TRAVEL, EMPTY], AGENTS, FIGURES).map(row => row.used)).toEqual(['2026-12-25T10:00:00Z', '2026-12-24T10:00:00Z', null])
    expect(groupRows([FINANCE], AGENTS, [...FIGURES, used('gone', '2026-12-25T11:00:00Z')])[0].used).toBe('2026-12-25T11:00:00Z')
    // The backend leaves out the part of a second when it is zero.
    const close = [used('w', '2026-12-25T10:00:00Z'), used('b/1', '2026-12-25T10:00:00.500000Z')]
    for (const figures of [close, close.toReversed()]) expect(groupRows([FINANCE], AGENTS, figures)[0].used).toBe('2026-12-25T10:00:00.500000Z')
    expect(groupRows([FINANCE], AGENTS, [])[0].used).toBeNull()
    // Not known yet is not "never".
    expect(groupRows([FINANCE], AGENTS)[0].used).toBeUndefined()
  })
})

it('searchGroups finds a group by its name and its agents', () => {
  const rows = groupRows([FINANCE, TRAVEL, EMPTY], AGENTS)
  const found = (text: string) => searchGroups(rows, text).map(row => row.group.name)
  expect(found(' ')).toEqual(['Finance', 'Travel', 'Empty'])
  expect(found(' trav')).toEqual(['Travel'])
  expect(found('WEATHER')).toEqual(['Finance', 'Travel'])
  expect(found('invoices')).toEqual([])
})
