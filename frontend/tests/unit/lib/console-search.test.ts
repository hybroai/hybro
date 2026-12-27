import { describe, expect, it } from 'vitest'
import type { SessionSummary } from '@/lib/api/session'
import { searchConsole, type SearchSources } from '@/lib/console-search'
import { applySessionListState, DEFAULT_SESSION_LIST_STATE } from '@/lib/session-list-state'
import type { AgentGroup } from '@/lib/types/agent-group'
import { createAgent } from '../../fixtures'
import { CHAT, CI, FRESH } from '../../utils/serve-clients'
import { rule } from '../../utils/serve-rules'

const session = (id: string, minute: number, more: Partial<SessionSummary> = {}): SessionSummary => ({
  session_id: id, client_label: null, client: { client_id: CI.client_id, name: CI.name, has_token: true }, title: `Release ${id}`, agents: [], state: 'completed',
  reason: null, paused_agent_id: null, conversation_id: null, opened_at: '2026-12-26T09:00:00Z', last_activity_at: `2026-12-26T09:${10 + minute}:00Z`, closed_at: null, total_steps: 1, steps: [], ...more,
})
const group = (id: string, name: string, agents: string[]): AgentGroup => ({ group_id: id, name, description: '', type: 'user', owner_id: 'owner', agents } as AgentGroup)

const AGENTS = [
  ...Array.from({ length: 29 }, (_, index) => createAgent({ agent_id: `n${index}`, name: `The Deploy helper ${index}`, description: 'It ships.' })),
  createAgent({ agent_id: 'deploy', name: 'Deploy Agent', icon_url: 'https://icons.example/own.png', source: 'local' }),
  createAgent({ agent_id: 'docs', name: 'Docs Agent', description: 'Writes what deploy did.', source: 'bundled' }),
]
const ALL: SearchSources = {
  agents: AGENTS,
  groups: [group('g1', 'Engineering', ['deploy', 'docs']), group('g2', 'Travel', ['docs'])],
  clients: [CI, CHAT, FRESH],
  sessions: Array.from({ length: 7 }, (_, index) => session(`s${index}`, index)),
  rules: [rule('r1', 'deploy', 'ask'), rule('r2', 'docs', 'deny', false), rule('r3', 'gone', 'deny'), rule('r4', null, 'allow')],
  dark: false,
}
const find = (text: string, more: Partial<SearchSources> = {}) => searchConsole(text, { ...ALL, ...more })
const names = (text: string, label: string, more?: Partial<SearchSources>) => find(text, more).find(found => found.label === label)?.items.map(item => item.label) ?? []
const all = (text: string) => find(text).flatMap(found => found.items)

describe('searchConsole', () => {
  it('shows the first pages, actions and the newest sessions without text', () => {
    expect(find(' ').map(({ label, items }) => [label, items.map(item => item.label)])).toEqual([
      ['Go to', ['Overview', 'Sessions', 'Chat', 'Agents']],
      ['Actions', ['Open notifications', 'See failed sessions', 'New chat', 'Add agent', 'Create client']],
      ['Recent sessions', ['Release s6', 'Release s5', 'Release s4']],
    ])
  })

  it('finds each page once, with the page above it', () => {
    const pages = 'overview sessions chat agents groups clients connect permissions model general system account'.split(' ')
      .map(text => find(text).find(({ label }) => label === 'Go to')!.items[0])
    expect(pages.map(({ label, href, hint }) => [label, href, hint])).toEqual([
      ['Overview', '/', undefined], ['Sessions', '/sessions', undefined], ['Chat', '/chat', undefined], ['Agents', '/agents', undefined], ['Groups', '/groups', 'Agents'],
      ['Clients', '/clients', undefined], ['Connect', '/connect', 'Clients'], ['Permissions', '/permissions', undefined], ['Model provider', '/settings/model-provider', 'Settings'],
      ['General', '/settings/configuration', 'Settings'], ['System', '/settings/system', 'Settings'], ['Account', '/account', undefined],
    ])
  })

  it('finds pages and actions by other words, and counts every typed word', () => {
    expect(names('API key', 'Go to')).toEqual(['Model provider'])
    expect(names('network', 'Go to')).toEqual(['Groups'])
    expect(names('mcp', 'Go to')).toEqual(['Connect'])
    expect(names('password', 'Go to')).toEqual(['Account'])
    for (const old of ['rule', 'Rules']) expect(names(old, 'Go to')).toEqual(['Permissions'])
    expect(names('add rule', 'Actions')).toEqual(['Add permission'])
    expect(names('inbox', 'Actions')).toEqual(['Open notifications'])
    expect(names('error', 'Actions')).toEqual(['See failed sessions', 'Open logs'])
    expect(names('agent add', 'Actions')).toEqual(['Add agent'])
    expect(names('agent zebra', 'Actions')).toEqual([])
  })

  it('links the actions', () => {
    const at = (text: string) => find(text).find(({ label }) => label === 'Actions')!.items[0].href
    expect(at('failed')).toBe('/sessions?updated=30d&failed=1')
    expect(at('new chat')).toBe('/chat')
    expect(at('add agent')).toBe('/agents?add=1')
    expect(at('create client')).toBe('/clients?add=1')
    expect(at('open logs')).toBe('/settings/system?tab=logs')
    expect(at('add permission')).toBe('/permissions?add=')
    expect(at('open notifications')).toBeUndefined()
  })

  it('offers the other theme', () => {
    expect(names('theme', 'Actions')).toEqual(['Use dark mode'])
    expect(names('theme', 'Actions', { dark: true })).toEqual(['Use light mode'])
  })

  it('puts the name that starts with the text first, before it cuts the group', () => {
    expect(names('deploy', 'Agents')).toEqual(['Deploy Agent', 'The Deploy helper 0', 'The Deploy helper 1', 'The Deploy helper 2'])
    expect(find('deploy agent').find(({ label }) => label === 'Agents')!.items[0]).toMatchObject({ href: '/agents/deploy', hint: 'Local', agent: { id: 'deploy', icon: 'https://icons.example/own.png' } })
  })

  it('finds an agent by its group, a group by its agent, and a client by its way', () => {
    expect(names('travel', 'Agents')).toEqual(['Docs Agent'])
    expect(find('docs').find(({ label }) => label === 'Groups')!.items.map(({ label, href, hint }) => [label, href, hint])).toEqual([['Engineering', '/groups/g1', '2 agents'], ['Travel', '/groups/g2', '1 agent']])
    expect(find('http api').find(({ label }) => label === 'Clients')!.items.map(({ label, href, hint }) => [label, href, hint])).toEqual([['CI bot', '/clients/client_ci', 'Active']])
    expect(names('hybro chat', 'Clients')).toEqual(['Hybro Chat'])
  })

  it('gives the sessions as their list does, the newest first', () => {
    const sessions = [...ALL.sessions!, session('old', 0, { title: 'CI', last_activity_at: '2026-12-01T00:00:00Z', state: 'failed' })]
    const found = find('ci', { sessions }).find(({ label }) => label === 'Recent sessions')!.items
    expect(found.map(item => item.href)).toEqual(applySessionListState(sessions, { ...DEFAULT_SESSION_LIST_STATE, q: 'ci' }).slice(0, 5).map(({ session_id: id }) => `/sessions/${id}`))
    expect(found[0].hint).toBe('Completed')
  })

  it('writes each rule as a line, and leaves out what the Permissions page has to explain', () => {
    const rules = (text: string, more?: Partial<SearchSources>) => find(text, more).find(({ label }) => label === 'Permissions')?.items.map(({ label, hint, href }) => [label, hint, href])
    expect(rules('ask deploy')).toEqual([['Deploy Agent: ask me first', undefined, '/permissions']])
    expect(rules('every')).toEqual([['Every other agent: allow', undefined, '/permissions']])
    expect(rules('docs')).toEqual([['Docs Agent: deny', 'Off', '/permissions']])
    // The rule of a removed agent.
    expect(rules('deny')).toEqual([['Docs Agent: deny', 'Off', '/permissions']])
    // One that never applies, and one that is off beside another.
    expect(rules('every', { rules: [rule('a', null, 'ask'), rule('b', null, 'deny'), rule('c', null, 'allow', false)] })).toEqual([['Every other agent: ask me first', undefined, '/permissions']])
    expect(rules('every', { rules: [] })).toEqual([['Every other agent: allow', undefined, '/permissions']])
  })

  it('gives nothing of a list that is not there, and no empty group', () => {
    expect(searchConsole('deploy', { dark: false })).toEqual([])
    expect(all('zebra')).toEqual([])
  })

  it('names every result once', () => {
    for (const text of ['', 'a', 'deploy']) {
      const ids = all(text).map(item => item.id)
      expect(new Set(ids).size).toBe(ids.length)
    }
  })
})
