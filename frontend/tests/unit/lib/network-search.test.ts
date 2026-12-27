import { describe, expect, it } from 'vitest'
import { agentMatches } from '@/lib/network-search'
import { projectAgent } from '@/lib/network-agent'
import { createAgent } from '../../fixtures'

const writer = projectAgent(createAgent({
  agent_id: 'w', name: 'Copy Writer', description: 'Drafts articles', provider_organization: 'Acme',
  skills: [{ id: 's', name: 'blog', description: '', tags: ['c++'], examples: [] }],
}))

describe('agentMatches', () => {
  it('matches trimmed, case-insensitive substrings across fields', () => {
    for (const text of ['  WRITER ', 'articles', 'BLOG', 'acme', '   ']) expect(agentMatches(writer, text, [])).toBe(true)
    expect(agentMatches(writer, 'research', ['Research'])).toBe(true)
    expect(agentMatches(writer, 'nothing', [])).toBe(false)
  })

  it('treats regex characters literally', () => {
    expect(agentMatches(writer, 'c++', [])).toBe(true)
    expect(agentMatches(writer, '(', [])).toBe(false)
  })
})
