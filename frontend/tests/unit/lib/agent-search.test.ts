import { describe, expect, it } from 'vitest'
import { agentMatches, projectAgent } from '@/lib/agent-search'
import { createAgent } from '../../fixtures'

describe('projectAgent', () => {
  it('keeps what the lists search and show', () => {
    const agent = createAgent({
      agent_id: 'a', status: 'active', name: 'Planner', description: 'Plans', provider_organization: 'Acme', icon_url: 'https://icons.example/own.png',
      skills: [{ id: 's', name: 'Plan', description: '', tags: ['trip', 'travel'], examples: [] }],
    })
    expect(projectAgent(agent)).toEqual({
      id: 'a', name: 'Planner', description: 'Plans', skills: ['Plan'], tags: ['trip', 'travel'], status: 'active', provider: 'Acme', icon: 'https://icons.example/own.png',
    })
  })

  it('falls back to the provider name and agent id when the card is sparse', () => {
    expect(projectAgent(createAgent({ agent_id: 'b', name: '', provider_name: 'Owner' }))).toMatchObject({ name: 'b', provider: 'Owner' })
  })
})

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
