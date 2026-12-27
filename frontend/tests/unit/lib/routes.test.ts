import { describe, expect, it } from 'vitest'
import { routes } from '@/lib/routes'
import { parseSessionListState } from '@/lib/session-list-state'

describe('canonical portal routes', () => {
  it('encodes room and agent identifiers as single path segments', () => {
    expect(routes.room('room/id')).toBe('/room/room%2Fid')
    expect(routes.agent('agent/id')).toBe('/agents/agent%2Fid')
  })

  it('links to one message of a session, whatever text its id is', () => {
    const link = new URL(routes.sessionMessage('a/b', 'x/y&z=1#2'), 'http://localhost')
    expect(link.pathname).toBe('/sessions/a%2Fb')
    expect([...link.searchParams]).toEqual([['message', 'x/y&z=1#2']])
    expect(link.hash).toBe('')
  })

  it('links to the sessions that fit', () => {
    expect(routes.sessionsWith({})).toBe('/sessions')
    const failed = routes.sessionsWith({ updated: '30d', failed: true })
    expect(failed).toBe('/sessions?updated=30d&failed=1')
    expect(parseSessionListState(new URL(failed, 'http://localhost').searchParams).failed).toBe(true)
    const link = new URL(routes.sessionsWith({ agent: 'a&b', client: 'c', updated: '30d', failed: false }), 'http://localhost')
    expect([...link.searchParams]).toEqual([['agent', 'a&b'], ['client', 'c'], ['updated', '30d']])
    expect(parseSessionListState(link.searchParams)).toMatchObject({ agent: 'a&b', client: ['c'], updated: '30d' })
    expect(parseSessionListState(new URL(routes.sessionsWith({ rule: 'r&1' }), 'http://localhost').searchParams).rule).toBe('r&1')
  })

  it('exposes the new information architecture', () => {
    expect(routes.overview).toBe('/')
    expect(routes.agents).toBe('/agents')
    expect(routes.groups).toBe('/groups')
    expect(routes.groupsMap).toBe('/groups?view=map')
    expect(routes.group('group/1')).toBe('/groups/group%2F1')
    expect(routes.addAgent).toBe('/agents?add=1')
    expect(routes.clients).toBe('/clients')
    expect(routes.addClient).toBe('/clients?add=1')
    expect(routes.logs).toBe('/settings/system?tab=logs')
    expect(routes.client('client/1')).toBe('/clients/client%2F1')
    expect(routes.connect).toBe('/connect')
    expect(routes.connectWith('http')).toBe('/connect?with=http')
    expect(routes.rules).toBe('/permissions')
    expect(routes.addRule('a&b')).toBe('/permissions?add=a%26b')
  })
})
