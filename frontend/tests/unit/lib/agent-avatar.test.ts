import { describe, it, expect } from 'vitest'
import { agentIconAddress, getAgentAvatarUri } from '@/lib/agent-avatar'

describe('getAgentAvatarUri', () => {
  it('returns favicon.svg for system:hybro', () => {
    expect(getAgentAvatarUri('system:hybro')).toBe('/favicon.svg')
  })

  it('returns favicon.svg for system:clarifier', () => {
    expect(getAgentAvatarUri('system:clarifier')).toBe('/favicon.svg')
  })

  it('returns a dicebear data URI for a normal agent seed', () => {
    const uri = getAgentAvatarUri('agent-123')
    expect(uri).toContain('data:image/svg+xml')
    expect(uri).toContain('xmlns')
  })
})

describe('agentIconAddress', () => {
  it.each([
    'https://icons.example/a.png',
    'HTTP://localhost:9000/a.png?size=2',
    'data:image/png;base64,AAAA',
  ])('accepts %s', address => {
    expect(agentIconAddress(address)).toBe(address)
  })

  it.each([
    undefined, null, '', '/a.png', 'a.png', '//icons.example/a.png', 'http:a.png', 'https:', 'javascript:alert(1)',
    'data:text/html,<p>', 'data:image', 'blob:https://icons.example/1', 'file:///a.png', 'ftp://icons.example/a.png',
  ])('refuses %s', address => {
    expect(agentIconAddress(address)).toBeUndefined()
  })
})
