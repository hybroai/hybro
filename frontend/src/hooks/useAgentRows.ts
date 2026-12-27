'use client'

import { useMemo } from 'react'
import { useDirectory } from '@/hooks/useDirectory'
import { useSessionUsage } from '@/hooks/useSessionUsage'
import type { AgentRow } from '@/lib/agent-list-state'

/** Every agent with its groups and figures; `rows` is missing until the agents are there. */
export function useAgentRows() {
  const { records, groups, groupsLoaded, agentsError, refreshAgents, groupsReading, groupsFailed, refresh } = useDirectory()
  const usage = useSessionUsage()
  const figures = usage.data
  const rows = useMemo(() => records?.map((agent): AgentRow => ({
    agent,
    groups: groupsLoaded ? groups.filter(group => group.agents.includes(agent.agent_id)) : undefined,
    usage: figures ? figures.agents.find(({ agent_id: id }) => id === agent.agent_id) ?? null : undefined,
  })), [records, groups, groupsLoaded, figures])
  return { rows, groups: groupsLoaded ? groups : undefined, failed: !records && agentsError !== null, retry: refreshAgents, usage, groupsReading, groupsFailed, refresh }
}
