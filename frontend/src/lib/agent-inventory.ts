import type { Agent } from '@/lib/types/response'

/**
 * Every agent the owner has that is not deleted, including local and bundled
 * agents that are not running. Rules name these, so they are not "missing".
 */
export function mergeAgentDirectory(discovered: Agent[], registered: Agent[]): Agent[] {
  const agentsById = new Map<string, Agent>()

  for (const agent of discovered) {
    agentsById.set(agent.agent_id, agent)
  }

  // The registered response contains Remote agents that may be inactive and
  // therefore absent from public discovery. It is the authoritative copy.
  for (const agent of registered) {
    agentsById.set(agent.agent_id, agent)
  }

  return [...agentsById.values()].filter(agent => agent.status !== 'deleted')
}
