// The search, filters and order of the agents list, kept in the URL so Back,
// refresh, and shared links return to the same view.
import type { UsageAgent } from '@/lib/api/session'
import { projectAgent } from '@/lib/network-agent'
import { agentMatches } from '@/lib/network-search'
import { agentStatusView, type StatusView } from '@/lib/status'
import type { Agent } from '@/lib/types/agent'
import type { AgentGroup } from '@/lib/types/agent-group'

/** An agent with its groups and its figures of the last 30 days. */
export interface AgentRow {
  agent: Agent
  /** Missing while they are not known. */
  groups?: AgentGroup[]
  /** null when it was not used, missing while that is not known. */
  usage?: UsageAgent | null
}

/** In the order of what works first. */
export const AGENT_STATUS = {
  online: agentStatusView('active'),
  provider: agentStatusView('inactive', 'provider_not_configured'),
  image: agentStatusView('inactive', 'image_model_not_configured'),
  offline: agentStatusView('inactive'),
} satisfies Record<string, StatusView>
export type AgentStatusKey = keyof typeof AGENT_STATUS

export const AGENT_ORIGIN: Record<Agent['source'], string> = { cloud: 'Remote', local: 'Local', bundled: 'Comes with Hybro' }

export type AgentSortField = 'name' | 'status' | 'origin' | 'used'

export interface AgentListState {
  q: string
  status: AgentStatusKey | ''
  /** A group id, or ''. */
  group: string
  origin: Agent['source'] | ''
  sort: AgentSortField
  dir: 'asc' | 'desc'
  /** The window "Add agent" is open. */
  add: boolean
}

export const DEFAULT_AGENT_LIST_STATE: AgentListState = { q: '', status: '', group: '', origin: '', sort: 'name', dir: 'asc', add: false }

const SORT_FIELDS: AgentSortField[] = ['name', 'status', 'origin', 'used']
const STATUS_ORDER = Object.keys(AGENT_STATUS)

export function parseAgentListState(params: URLSearchParams): AgentListState {
  const known = <T extends object>(name: string, values: T) => {
    const value = params.get(name) ?? ''
    return Object.hasOwn(values, value) ? value as keyof T & string : ''
  }
  return {
    q: params.get('q') ?? '',
    status: known('status', AGENT_STATUS),
    group: params.get('group') ?? '',
    origin: known('origin', AGENT_ORIGIN),
    sort: SORT_FIELDS.find(field => field === params.get('sort')) ?? 'name',
    dir: params.get('dir') === 'desc' ? 'desc' : 'asc',
    add: params.get('add') === '1',
  }
}

export function serializeAgentListState(state: AgentListState): string {
  const params = new URLSearchParams()
  if (state.q) params.set('q', state.q)
  if (state.status) params.set('status', state.status)
  if (state.group) params.set('group', state.group)
  if (state.origin) params.set('origin', state.origin)
  if (state.sort !== 'name') params.set('sort', state.sort)
  if (state.dir !== 'asc') params.set('dir', state.dir)
  if (state.add) params.set('add', '1')
  return params.toString()
}

/** The order a field starts with: the last used first, else A to Z. */
export function naturalAgentDir(field: AgentSortField): 'asc' | 'desc' {
  return field === 'used' ? 'desc' : 'asc'
}

export function agentName(agent: Agent): string {
  return agent.name || agent.agent_id
}

export function agentStatusKey({ status, inactive_reason: reason }: Agent): AgentStatusKey {
  if (status === 'active') return 'online'
  if (!reason) return 'offline'
  return reason === 'provider_not_configured' ? 'provider' : 'image'
}

const lastUsed = ({ usage }: AgentRow) => usage ? Date.parse(usage.last_session_at) : null

function compare(a: AgentRow, b: AgentRow, { sort, dir }: AgentListState): number {
  const sign = dir === 'asc' ? 1 : -1
  if (sort === 'used') {
    const [x, y] = [lastUsed(a), lastUsed(b)]
    // What was not used stays last, whichever way.
    return x !== null && y !== null ? sign * (x - y) : Number(x === null) - Number(y === null)
  }
  if (sort === 'status') return sign * (STATUS_ORDER.indexOf(agentStatusKey(a.agent)) - STATUS_ORDER.indexOf(agentStatusKey(b.agent)))
  if (sort === 'origin') return sign * AGENT_ORIGIN[a.agent.source].localeCompare(AGENT_ORIGIN[b.agent.source], 'en')
  return sign * byName(a, b)
}

export function byName(a: AgentRow, b: AgentRow): number {
  return agentName(a.agent).localeCompare(agentName(b.agent), 'en')
}

/** The agents that fit the filters, in order. */
export function applyAgentListState(rows: readonly AgentRow[], state: AgentListState): AgentRow[] {
  return rows
    .filter(({ agent, groups = [] }) => (
      agentMatches(projectAgent(agent), state.q, groups.map(group => group.name))
      && (!state.status || agentStatusKey(agent) === state.status)
      && (!state.group || groups.some(group => group.group_id === state.group))
      && (!state.origin || agent.source === state.origin)
    ))
    .sort((a, b) => compare(a, b, state) || byName(a, b))
}
