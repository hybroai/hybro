// What the search in the top bar finds, from lists that are already loaded.
import { Component, CircleX, Layers, Moon, Plug, Plus, Server, ShieldCheck, SquarePen, Sun, UserRound, Bell, type LucideIcon } from 'lucide-react'
import { clientName, clientVia } from '@/components/clients/client-details'
import type { ClientView } from '@/lib/api/clients'
import type { RuleView } from '@/lib/api/rules'
import type { SessionSummary } from '@/lib/api/session'
import { AGENT_ORIGIN, agentName } from '@/lib/agent-list-state'
import { agentMatches, projectAgent } from '@/lib/agent-search'
import { CONSUMER_NAV } from '@/lib/consumer-nav'
import { groupRows, groupSize, searchGroups } from '@/lib/group-rows'
import { routes } from '@/lib/routes'
import { ruleLines } from '@/lib/rules'
import { applySessionListState, DEFAULT_SESSION_LIST_STATE, sessionName, sessionStatusOf } from '@/lib/session-list-state'
import { CLIENT_STATUS, clientStatus, RULE_ANSWER, SESSION_STATUS } from '@/lib/status'
import type { Agent } from '@/lib/types/agent'
import type { AgentGroup } from '@/lib/types/agent-group'

/** A place to go to, or (without `href`) something the search does itself. */
export interface SearchItem {
  id: string
  label: string
  hint?: string
  icon?: LucideIcon
  /** The agent whose picture stands in place of an icon. */
  agent?: { id: string; icon: string | null | undefined }
  href?: string
}

export interface SearchGroup {
  label: string
  items: SearchItem[]
}

/** The lists to search; one that is missing gives no results. Groups and rules need the agents. */
export interface SearchSources {
  agents?: Agent[]
  groups?: AgentGroup[]
  clients?: ClientView[]
  sessions?: SessionSummary[]
  rules?: RuleView[]
  dark: boolean
}

export const NOTIFICATIONS = 'action:notifications'
export const THEME = 'action:theme'

/** An entry with other words that find it. */
type Entry = SearchItem & { also?: string }

const PAGE_WORDS: Record<string, string> = {
  [routes.rules]: 'rules',
  [routes.settingsModelProvider]: 'api key openai anthropic model',
  [routes.connect]: 'mcp http token',
  [routes.groups]: 'network',
  [routes.settingsConfiguration]: 'configuration',
  [routes.settingsSystem]: 'logs restart status',
}

const PAGES: Entry[] = [
  ...CONSUMER_NAV.flatMap(({ entries }) => entries).flatMap(entry => (entry.pages ?? [entry]).map(({ name, url, icon }) => ({
    id: `page:${url}`, label: name, hint: name === entry.name ? undefined : entry.name, icon, href: url, also: PAGE_WORDS[url],
  }))),
  { id: 'page:account', label: 'Account', icon: UserRound, href: routes.account, also: 'password email' },
]

const actions = (dark: boolean): Entry[] => [
  { id: NOTIFICATIONS, label: 'Open notifications', icon: Bell, also: 'approvals inbox waiting' },
  { id: 'action:failed', label: 'See failed sessions', icon: CircleX, href: routes.sessionsWith({ updated: '30d', failed: true }), also: 'error' },
  { id: 'action:chat', label: 'New chat', icon: SquarePen, href: routes.chat },
  { id: 'action:agent', label: 'Add agent', icon: Plus, href: routes.addAgent },
  { id: 'action:client', label: 'Create client', icon: Plus, href: routes.addClient },
  { id: 'action:logs', label: 'Open logs', icon: Server, href: routes.logs, also: 'error' },
  { id: 'action:rule', label: 'Add permission', icon: Plus, href: routes.addRule(''), also: 'rules' },
  { id: THEME, label: dark ? 'Use light mode' : 'Use dark mode', icon: dark ? Sun : Moon, also: 'theme' },
]

/** The groups of results, in the order they are shown; without text, the first pages and actions and the newest sessions. */
export function searchConsole(query: string, { agents, groups, clients, sessions, rules, dark }: SearchSources): SearchGroup[] {
  const text = query.trim().toLowerCase()
  const words = text.split(/\s+/)
  const byWords = (entries: Entry[]) => entries.filter(({ label, hint = '', also = '' }) => {
    const all = `${label} ${hint} ${also}`.toLowerCase()
    return words.every(word => all.includes(word))
  })
  /** A name that starts with the text comes first, then one that holds it: a cut never hides the exact name. */
  const best = (items: SearchItem[]) => {
    const rank = ({ label }: SearchItem) => [0, 1].find(kind => (kind ? label.toLowerCase().includes(text) : label.toLowerCase().startsWith(text))) ?? 2
    return [0, 1, 2].flatMap(kind => items.filter(item => rank(item) === kind))
  }

  const found: SearchGroup[] = [
    { label: 'Go to', items: best(byWords(PAGES)).slice(0, text ? 6 : 4) },
    { label: 'Actions', items: best(byWords(actions(dark))).slice(0, 5) },
  ]
  const add = (label: string, max: number, items: SearchItem[] = []) => { if (text) found.push({ label, items: best(items).slice(0, max) }) }

  const names = new Map(agents?.map(agent => [agent.agent_id, agentName(agent)]))
  add('Agents', 4, agents
    ?.filter(agent => agentMatches(projectAgent(agent), text, (groups ?? []).filter(group => group.agents.includes(agent.agent_id)).map(({ name }) => name)))
    .map(agent => ({ id: `agent:${agent.agent_id}`, label: agentName(agent), hint: AGENT_ORIGIN[agent.source], agent: { id: agent.agent_id, icon: agent.icon_url }, href: routes.agent(agent.agent_id) })))
  add('Groups', 3, agents && groups && searchGroups(groupRows(groups, agents.map(agent => ({ agent }))), text)
    .map(row => ({ id: `group:${row.group.group_id}`, label: row.group.name, hint: groupSize(row), icon: Component, href: routes.group(row.group.group_id) })))
  add('Clients', 4, clients
    ?.filter(client => [clientName(client), clientVia(client)].some(value => value?.toLowerCase().includes(text)))
    .map(client => ({ id: `client:${client.client_id}`, label: clientName(client), hint: CLIENT_STATUS[clientStatus(client)].label, icon: Plug, href: routes.client(client.client_id) })))
  found.push({
    label: 'Recent sessions',
    items: applySessionListState(sessions ?? [], { ...DEFAULT_SESSION_LIST_STATE, q: text }).slice(0, text ? 5 : 3)
      .map(session => ({ id: `session:${session.session_id}`, label: sessionName(session), hint: SESSION_STATUS[sessionStatusOf(session)].label, icon: Layers, href: routes.session(session.session_id) })),
  })
  // The Permissions page explains the others: of a deleted agent, off beside another one, or never applied.
  add('Permissions', 3, agents && rules && byWords(ruleLines(rules).flatMap(({ kind, agentId, rule }) => {
    const name = agentId === null ? 'Every other agent' : names.get(agentId)
    if (!name || (kind !== 'agent' && kind !== 'rest')) return []
    const label = `${name}: ${RULE_ANSWER[rule?.answer ?? 'allow'].label.toLowerCase()}`
    return { id: `rule:${agentId ?? ''}:${rule?.rule_id ?? ''}`, label, hint: rule && !rule.enabled ? 'Off' : undefined, icon: ShieldCheck, href: routes.rules }
  })))
  return found.filter(({ items }) => items.length)
}
