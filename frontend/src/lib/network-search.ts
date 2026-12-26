import type { NetworkAgent } from '@/lib/network-agent'

const includes = (value: string | null | undefined, needle: string) => Boolean(value?.toLowerCase().includes(needle))

export function agentMatches(agent: NetworkAgent, query: string, groupNames: readonly string[]): boolean {
  const needle = query.trim().toLowerCase()
  if (!needle) return true
  return [agent.name, agent.description, agent.provider, ...agent.skills, ...agent.tags, ...groupNames]
    .some((value) => includes(value, needle))
}
