import type { Agent } from '@/lib/types/response'

/** What the lists search and show of an agent. */
export interface NetworkAgent {
  id: string
  name: string
  description: string
  skills: string[]
  tags: string[]
  status: Agent['status']
  provider?: string
}

export function projectAgent(agent: Agent): NetworkAgent {
  return {
    id: agent.agent_id,
    name: agent.name || agent.agent_id,
    description: agent.description ?? '',
    skills: agent.skills.map((skill) => skill.name),
    tags: [...new Set(agent.skills.flatMap((skill) => skill.tags))],
    status: agent.status,
    provider: agent.provider_organization || agent.provider_name || undefined,
  }
}
