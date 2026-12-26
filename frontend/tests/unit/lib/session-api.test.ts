import { afterEach, describe, expect, it } from 'vitest'
import { http, HttpResponse } from 'msw'
import { server } from '../../setup/msw-server'
import { getApiUrl } from '@/lib/utils'
import { closeSession, deleteSession, getSessionRecord, getSessionSteps, listSessions } from '@/lib/api/session'
import { sessionClientLabel, sessionClientName } from '@/lib/session-format'

const base = getApiUrl('sessions')

afterEach(() => server.resetHandlers())

describe('session api', () => {
  it('lists the owner sessions', async () => {
    const result = await listSessions()
    expect(result.sessions[0]).toMatchObject({ session_id: 'sess-1', state: 'waiting_on_owner' })
  })

  it('reads the owner record with the conversation id', async () => {
    const record = await getSessionRecord('sess-1')
    expect(record.conversation_id).toBe('conv-1')
    expect(record.client_label).toBe('Buyer agent')
  })

  it('escapes the session id and posts the owner close', async () => {
    const seen: string[] = []
    server.use(http.post(`${base}/:id/record/close`, ({ params, request }) => {
      seen.push(`${request.method} ${String(params.id)} ${new URL(request.url).pathname}`)
      return HttpResponse.json({ session_id: params.id, status: 'closed' })
    }))
    const closed = await closeSession('a/b')
    expect(closed.status).toBe('closed')
    expect(seen[0]).toContain('/sessions/a%2Fb/record/close')
  })

  it('escapes the session id and sends the owner delete to the record', async () => {
    const seen: string[] = []
    server.use(http.delete(`${base}/:id/record`, ({ params, request }) => {
      seen.push(`${request.method} ${new URL(request.url).pathname}`)
      return HttpResponse.json({ session_id: params.id, status: 'deleted' })
    }))
    const deleted = await deleteSession('a/b')
    expect(deleted).toEqual({ session_id: 'a/b', status: 'deleted' })
    expect(seen[0]).toMatch(/^DELETE .*\/sessions\/a%2Fb\/record$/)
  })

  it('rejects a failed owner delete with its status', async () => {
    server.use(http.delete(`${base}/:id/record`, ({ params }) => HttpResponse.json(
      { detail: { code: 'step_store_unavailable', message: 'unavailable', session_id: params.id } },
      { status: 503 },
    )))
    await expect(deleteSession('sess-1')).rejects.toMatchObject({ status: 503 })
  })

  it('names the session by its client and keeps the label apart', () => {
    const client = { client_id: 'client_1', name: 'CI bot', has_token: true }
    expect(sessionClientName({ client })).toBe('CI bot')
    expect(sessionClientLabel({ client_label: 'Laptop', client })).toBe('Laptop')
    expect(sessionClientLabel({ client_label: null, client })).toBeNull()
    expect(sessionClientLabel({ client_label: ' CI bot ', client })).toBeNull()
  })

  it('lists the sessions of the given clients, one parameter each', async () => {
    const seen: string[] = []
    server.use(http.get(base, ({ request }) => {
      seen.push(new URL(request.url).search)
      return HttpResponse.json({ sessions: [], has_more: true })
    }))

    const result = await listSessions(undefined, undefined, { clientIds: ['client_a', 'no token&x'] })
    await listSessions(undefined, undefined, { clientIds: [] })
    await listSessions()

    expect(result.has_more).toBe(true)
    expect(seen).toEqual(['?client_id=client_a&client_id=no+token%26x', '', ''])
  })

  it('sends every list filter and the cursor of an older page', async () => {
    const seen: [string, string][][] = []
    server.use(http.get(base, ({ request }) => {
      seen.push([...new URL(request.url).searchParams])
      return HttpResponse.json({ sessions: [], has_more: false, total: 0, next_cursor: null })
    }))

    await listSessions(undefined, undefined, {
      clientIds: ['client_a'], agentIds: ['agent/1 &', 'agent_2'], ruleId: 'rule_1', activeSince: '2026-12-20T08:00:00.000Z', before: 'cur+sor',
    })

    expect(seen).toEqual([[
      ['client_id', 'client_a'], ['agent_id', 'agent/1 &'], ['agent_id', 'agent_2'], ['rule_id', 'rule_1'], ['active_since', '2026-12-20T08:00:00.000Z'], ['before', 'cur+sor'],
    ]])
  })

  it('reads the session steps from the owner route', async () => {
    const seen: string[] = []
    server.use(http.get(`${base}/:id/steps`, ({ params, request }) => {
      seen.push(new URL(request.url).pathname)
      return HttpResponse.json({ session_id: params.id, steps: [], total_steps: 0 })
    }))

    const result = await getSessionSteps('a/b')

    expect(result).toEqual({ session_id: 'a/b', steps: [], total_steps: 0 })
    expect(seen[0]).toContain('/sessions/a%2Fb/steps')
  })

  it('reads the newest steps or the steps from one', async () => {
    const seen: string[] = []
    server.use(http.get(`${base}/:id/steps`, ({ params, request }) => {
      seen.push(new URL(request.url).search)
      return HttpResponse.json({ session_id: params.id, steps: [], total_steps: 7 })
    }))

    await getSessionSteps('s', undefined, undefined, { limit: 50 })
    const since = await getSessionSteps('s', undefined, undefined, { since: 'cr/1 & "x"' })

    expect(since.total_steps).toBe(7)
    expect(seen).toEqual(['?limit=50', '?since=cr%2F1+%26+%22x%22'])
  })
})
