import { http, HttpResponse } from 'msw'
import { server } from '../setup/msw-server'
import { getApiUrl } from '@/lib/utils'
import type { ClientView } from '@/lib/api/clients'

// Obviously fake tokens, as the backend returns them once.
export const TOKEN = 'hybro_client_fake-created-token-0001'
export const ROTATED = 'hybro_client_fake-rotated-token-0002'

export const CI: ClientView = {
  client_id: 'client_ci', name: 'CI bot', has_token: true, token_last4: 'c1c1', created_at: '2026-11-18T18:00:00Z',
  last_used_at: '2026-12-26T09:30:00Z', last_used_via: 'api', revoked_at: null, managed: false,
}
export const CLAUDE: ClientView = {
  ...CI, client_id: 'client_claude', name: 'Claude Code', token_last4: 'cl4d', created_at: '2026-12-02T18:00:00Z', last_used_at: '2026-12-26T09:58:00Z', last_used_via: 'mcp',
}
export const OLD: ClientView = {
  ...CI, client_id: 'client_old', name: 'Old laptop', has_token: false, token_last4: null, last_used_at: '2026-12-03T10:00:00Z', last_used_via: 'mcp', revoked_at: '2026-12-04T10:00:00Z',
}
export const FRESH: ClientView = { ...CI, client_id: 'client_desk', name: 'Support desk', created_at: '2026-12-24T18:00:00Z', last_used_at: null, last_used_via: null }
/** The client of Hybro's own chat. */
export const CHAT: ClientView = {
  ...CI, client_id: 'hybro_orchestrator', name: 'Hybro Orchestrator Agent', token_last4: 'orch', created_at: '2026-11-01T18:00:00Z', last_used_at: '2026-12-26T09:51:00Z', last_used_via: 'mcp', managed: true,
}

/** Answers the client routes from `state`, which a test can change. */
export function serveClients(clients: ClientView[]) {
  const state = {
    clients,
    requirement: { required: true, started_off: false, updated_at: '2026-11-20T00:00:00Z' },
    /** Each request, as "POST clients". */
    seen: [] as string[],
  }
  const at = (path: string) => getApiUrl(path)
  const change = (id: unknown, patch: Partial<ClientView>) => {
    state.clients = state.clients.map(client => client.client_id === id ? { ...client, ...patch } : client)
    return state.clients.find(client => client.client_id === id)!
  }
  server.use(
    http.get(at('clients'), () => {
      state.seen.push('GET clients')
      return HttpResponse.json({ clients: state.clients })
    }),
    http.get(at('clients/token-requirement'), () => {
      state.seen.push('GET requirement')
      return HttpResponse.json(state.requirement)
    }),
    http.put(at('clients/token-requirement'), async ({ request }) => {
      const { required } = await request.json() as { required: boolean }
      state.seen.push(`PUT requirement ${required}`)
      state.requirement = { ...state.requirement, required }
      return HttpResponse.json(state.requirement)
    }),
    http.post(at('clients'), async ({ request }) => {
      const { name } = await request.json() as { name: string }
      state.seen.push(`POST clients ${name}`)
      const created = { ...FRESH, client_id: 'client_new', name, token_last4: TOKEN.slice(-4) }
      state.clients = [...state.clients, created]
      return HttpResponse.json({ ...created, token: TOKEN }, { status: 201 })
    }),
    http.post(at('clients/:id/rotate'), ({ params }) => {
      state.seen.push(`POST ${params.id}/rotate`)
      return HttpResponse.json({ ...change(params.id, { token_last4: ROTATED.slice(-4) }), token: ROTATED })
    }),
    http.post(at('clients/:id/revoke'), ({ params }) => {
      state.seen.push(`POST ${params.id}/revoke`)
      return HttpResponse.json(change(params.id, { has_token: false, token_last4: null }))
    }),
    http.patch(at('clients/:id'), async ({ params, request }) => {
      const { name } = await request.json() as { name: string }
      state.seen.push(`PATCH ${params.id} ${name}`)
      return HttpResponse.json(change(params.id, { name }))
    }),
  )
  return state
}
