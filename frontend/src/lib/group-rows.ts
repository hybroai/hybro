import type { UsageAgent } from '@/lib/api/session'
import { agentName, type AgentRow } from '@/lib/agent-list-state'
import type { AgentGroup } from '@/lib/types/agent-group'

/** An agent a group stores. Without `row` there is no such agent anymore: its removal leaves it in its groups. */
export interface GroupMember {
  id: string
  row?: AgentRow
}

export interface GroupRow {
  group: AgentGroup
  /** Each stored agent once, in the stored order. */
  members: GroupMember[]
  /** When one of its agents was used last in the last 30 days, null when none was, missing while that is not known. */
  used?: string | null
}

export const memberName = ({ row }: GroupMember) => (row ? agentName(row.agent) : 'Deleted agent')

export function groupSize({ members: { length } }: GroupRow): string {
  return length ? `${length} ${length === 1 ? 'agent' : 'agents'}` : 'No agents'
}

export const isOnline = ({ members }: GroupRow) => members.some(({ row }) => row?.agent.status === 'active')

/** Joins groups with the agents and, once they are known, their figures. */
export function groupRows(groups: readonly AgentGroup[], agents: readonly AgentRow[], figures?: readonly UsageAgent[]): GroupRow[] {
  const byId = new Map(agents.map(row => [row.agent.agent_id, row]))
  return groups.map(group => {
    const ids = new Set(group.agents)
    // Not by their text: a time on the full second has no fraction.
    const used = figures?.filter(({ agent_id: id }) => ids.has(id)).map(figure => figure.last_session_at)
      .sort((a, b) => Date.parse(a) - Date.parse(b)).at(-1)
    return { group, members: [...ids].map(id => ({ id, row: byId.get(id) })), used: figures && (used ?? null) }
  })
}

/** The groups whose name or an agent's name has this text. */
export function searchGroups(rows: readonly GroupRow[], query: string): GroupRow[] {
  const text = query.trim().toLowerCase()
  return rows.filter(({ group, members }) => [group.name, ...members.map(memberName)].some(name => name.toLowerCase().includes(text)))
}
