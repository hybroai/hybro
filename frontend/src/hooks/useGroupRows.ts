'use client'

import { useMemo } from 'react'
import { useAgentRows } from '@/hooks/useAgentRows'
import { groupRows } from '@/lib/group-rows'

/** Every group with its agents and their last use; `rows` is missing until both the groups and the agents are there. */
export function useGroupRows() {
  const { rows: agents, groups, failed: agentsFailed, usage, groupsReading, groupsFailed, refresh } = useAgentRows()
  const figures = usage.data?.agents
  const rows = useMemo(() => agents && groups && groupRows(groups, agents, figures), [agents, groups, figures])
  return { rows, agents, failed: !rows && (agentsFailed || groupsFailed), groupsReading, groupsFailed, retry: refresh, usage }
}
