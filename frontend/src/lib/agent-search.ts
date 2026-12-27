import type { Agent } from '@/lib/types/response'

/** What the lists search and show of an agent. */
export interface SearchedAgent {
  id: string
  name: string
  description: string
  skills: string[]
  tags: string[]
  status: Agent['status']
  provider?: string
  /** The address of its own icon, as its card says it. */
  icon?: string | null
}

export function projectAgent(agent: Agent): SearchedAgent {
  return {
    id: agent.agent_id,
    name: agent.name || agent.agent_id,
    description: agent.description ?? '',
    skills: agent.skills.map((skill) => skill.name),
    tags: [...new Set(agent.skills.flatMap((skill) => skill.tags))],
    status: agent.status,
    provider: agent.provider_organization || agent.provider_name || undefined,
    icon: agent.icon_url,
  }
}

const includes = (value: string | null | undefined, needle: string) => Boolean(value?.toLowerCase().includes(needle))

export function agentMatches(agent: SearchedAgent, query: string, groupNames: readonly string[]): boolean {
  const needle = query.trim().toLowerCase()
  if (!needle) return true
  return [agent.name, agent.description, agent.provider, ...agent.skills, ...agent.tags, ...groupNames]
    .some((value) => includes(value, needle))
}
