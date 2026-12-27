'use client'

import { useMemo } from 'react'
import { useNetworks } from '@/hooks/useNetworks'
import { useSessionUsage } from '@/hooks/useSessionUsage'
import type { AgentRow } from '@/lib/agent-list-state'

/** Every agent with its groups and figures; `rows` is missing until the agents are there. */
export function useAgentRows() {
  const { records, networks, groupsLoaded, agentsError, refreshAgents, groupsReading, groupsFailed, refresh } = useNetworks()
  const usage = useSessionUsage()
  const figures = usage.data
  const rows = useMemo(() => records?.map((agent): AgentRow => ({
    agent,
    groups: groupsLoaded ? networks.filter(group => group.agents.includes(agent.agent_id)) : undefined,
    usage: figures ? figures.agents.find(({ agent_id: id }) => id === agent.agent_id) ?? null : undefined,
  })), [records, networks, groupsLoaded, figures])
  return { rows, groups: groupsLoaded ? networks : undefined, failed: !records && agentsError !== null, retry: refreshAgents, usage, groupsReading, groupsFailed, refresh }
}
