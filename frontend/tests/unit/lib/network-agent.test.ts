import { describe, expect, it } from 'vitest'
import { projectAgent } from '@/lib/network-agent'
import { createAgent } from '../../fixtures'

describe('projectAgent', () => {
  it('keeps what the lists search and show', () => {
    const agent = createAgent({
      agent_id: 'a', status: 'active', name: 'Planner', description: 'Plans', provider_organization: 'Acme',
      skills: [{ id: 's', name: 'Plan', description: '', tags: ['trip', 'travel'], examples: [] }],
    })
    expect(projectAgent(agent)).toEqual({
      id: 'a', name: 'Planner', description: 'Plans', skills: ['Plan'], tags: ['trip', 'travel'], status: 'active', provider: 'Acme',
    })
  })

  it('falls back to the provider name and agent id when the card is sparse', () => {
    expect(projectAgent(createAgent({ agent_id: 'b', name: '', provider_name: 'Owner' }))).toMatchObject({ name: 'b', provider: 'Owner' })
  })
})
