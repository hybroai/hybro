import { http, HttpResponse } from 'msw'
import { server } from '../setup/msw-server'
import { createAgent } from '../fixtures'
import { getApiUrl } from '@/lib/utils'
import type { AgentGroup } from '@/lib/types/agent-group'

export const WEATHER = createAgent({ agent_id: 'w', name: 'Weather Agent', description: 'Says the weather.', source: 'bundled', status: 'inactive', inactive_reason: 'provider_not_configured' })
export const BILLING = createAgent({ agent_id: 'b/1', name: 'Billing Agent', description: 'Compares invoices.' })
export const DOCS = createAgent({ agent_id: 'd', name: 'Docs Agent', description: 'Writes pages.', source: 'local', status: 'inactive' })

const group = (group_id: string, name: string, agents: string[], description = ''): AgentGroup => ({ group_id, name, description, type: 'user', owner_id: 'owner', agents })
/** With an agent that is gone, stored twice. */
export const FINANCE = group('g 1', 'Finance', ['w', 'gone', 'b/1', 'gone'], 'For the invoices.')
export const TRAVEL = group('g2', 'Travel', ['w'], 'Preset team for the “Travel Planner” use case. [hybro-use-case:travel-planner]')
export const EMPTY = group('g3', 'Empty', [])

/** Answers the routes of groups and agents, as the backend does, from `state`, which a test can change. */
export function serveGroups(groups: AgentGroup[] = [FINANCE, TRAVEL, EMPTY], agents = [WEATHER, BILLING, DOCS]) {
  const state = {
    groups,
    agents,
    /** Each request that changes a group, with what it sends. */
    sent: [] as [method: string, body?: unknown][],
    /** How often the groups were read. */
    reads: 0,
    /** These answer with an error. */
    failing: new Set<'groups' | 'agents' | 'POST' | 'PUT' | 'DELETE'>(),
    /** These do what they should, and their answer gets lost. */
    lost: new Set<'POST' | 'PUT' | 'DELETE'>(),
    /** An answer waits for it. */
    wait: undefined as Promise<void> | undefined,
  }
  const failure = () => HttpResponse.json({ detail: 'secret text' }, { status: 500 })
  const notFound = () => HttpResponse.json({ success: false, error: 'Agent group not found', status_code: 404 })
  const change = (method: 'POST' | 'PUT' | 'DELETE', done: () => Response) => {
    if (state.failing.has(method)) return failure()
    const answer = done()
    return state.lost.has(method) ? HttpResponse.error() : answer
  }
  server.use(
    http.get(getApiUrl('agentGroups'), async () => {
      state.reads += 1
      await state.wait
      return state.failing.has('groups') ? failure() : HttpResponse.json({ success: true, groups: state.groups })
    }),
    http.post(getApiUrl('agentGroups'), async ({ request }) => {
      const body = await request.json() as AgentGroup
      state.sent.push(['POST', body])
      await state.wait
      return change('POST', () => {
        const made = { ...body, group_id: 'new', type: 'user' as const }
        state.groups = [...state.groups, made]
        return HttpResponse.json({ success: true, group: made, status_code: 200 })
      })
    }),
    http.put(getApiUrl('agentGroups/:id'), async ({ params, request }) => {
      const body = await request.json() as Partial<AgentGroup>
      state.sent.push(['PUT', body])
      await state.wait
      return change('PUT', () => {
        const old = state.groups.find(({ group_id: id }) => id === params.id)
        if (!old) return notFound()
        const changed = { ...old, ...body }
        // The database changes nothing, and the route calls that a failure.
        if (JSON.stringify(changed) === JSON.stringify(old)) return HttpResponse.json({ success: false, error: 'Failed to update agent group', status_code: 500 })
        state.groups = state.groups.map(item => item === old ? changed : item)
        return HttpResponse.json({ success: true, group: changed, status_code: 200 })
      })
    }),
    http.delete(getApiUrl('agentGroups/:id'), async ({ params }) => {
      state.sent.push(['DELETE'])
      await state.wait
      return change('DELETE', () => {
        if (!state.groups.some(({ group_id: id }) => id === params.id)) return notFound()
        state.groups = state.groups.filter(({ group_id: id }) => id !== params.id)
        return HttpResponse.json({ success: true, status_code: 200 })
      })
    }),
    http.get(getApiUrl('agent/getAllAgents'), () => state.failing.has('agents') ? failure() : HttpResponse.json({ success: true, agents: state.agents })),
    http.get(getApiUrl('agent/getAgent/me'), () => state.failing.has('agents') ? failure() : HttpResponse.json({ success: true, agents: [] })),
  )
  return state
}
