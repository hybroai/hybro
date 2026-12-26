'use client'

import { useCallback, useMemo } from 'react'
import { queryOptions, useIsMutating, useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useAuth } from '@/lib/auth'
import { getAgentsByProviderId, getAllAgents } from '@/lib/api/agent'
import { mergeAgentDirectory, mergeAgents } from '@/lib/agent-inventory'
import { createAgentGroup, deleteAgentGroup, listAgentGroups, updateAgentGroup } from '@/lib/api/agent-group'
import { isBuiltinGroup } from '@/lib/types/agent-group'
import type {
  AgentGroup,
  AgentGroupCreateRequest,
  AgentGroupResponse,
  AgentGroupUpdateRequest
} from '@/lib/types/agent-group'
import type { Agent } from '@/lib/types/response'
import { placeholderAgent, projectAgent } from '@/lib/network-agent'
import type { NetworkFormValues } from '@/components/networks/types'

const EMPTY_NETWORKS: AgentGroup[] = []
const EMPTY_AGENTS: Agent[] = []
const networksKey = (ownerId: string | undefined) => ['networks', ownerId, 'groups'] as const

function isNetwork(group: AgentGroup) {
  return group.type !== 'builtin' && !isBuiltinGroup(group.group_id)
}

function isAgentGroup(value: unknown): value is AgentGroup {
  if (!value || typeof value !== 'object') return false
  const group = value as Partial<AgentGroup>
  return (
    typeof group.group_id === 'string' &&
    typeof group.name === 'string' &&
    (group.type === 'user' || group.type === 'builtin') &&
    (group.owner_id === null || typeof group.owner_id === 'string') &&
    Array.isArray(group.agents) &&
    group.agents.every((id) => typeof id === 'string')
  )
}

function confirmedGroup(response: AgentGroupResponse): AgentGroup {
  if (!response.success || !isAgentGroup(response.group)) {
    throw new Error(response.error || 'The server did not confirm the change of the group.')
  }
  return response.group
}

type SaveRequest =
  | { kind: 'create'; request: AgentGroupCreateRequest }
  | { kind: 'update'; request: AgentGroupUpdateRequest }

type SaveVariables = SaveRequest & { ownerId: string }

/** What a group holds, whatever the order of its agents. */
function holds(group: AgentGroup, { group_id: _id, agents, ...fields }: AgentGroupUpdateRequest): boolean {
  const ids = new Set(group.agents)
  return Object.entries(fields).every(([name, value]) => group[name as keyof typeof fields] === value)
    && (!agents || (new Set(agents).size === ids.size && agents.every((id) => ids.has(id))))
}

// Hybro often runs on this computer, so it answers when the browser reports no network.
const ALWAYS = { networkMode: 'always' } as const

export function useNetworks() {
  const { userId, getToken, isLoaded, isSignedIn } = useAuth()
  const queryClient = useQueryClient()
  const enabled = isLoaded && isSignedIn && Boolean(userId)
  const mutationKey = ['networks', userId, 'mutation'] as const
  const pending = useIsMutating({ mutationKey }) > 0

  const groupsRead = (ownerId: string | undefined) => queryOptions({
    ...ALWAYS,
    queryKey: networksKey(ownerId),
    retry: false,
    queryFn: async ({ signal }) => {
      // This client has no signal parameter. Consuming the query signal still
      // discards cancelled results on unmount, owner changes, and confirmed writes.
      signal.throwIfAborted()
      const response = await listAgentGroups(ownerId, getToken)
      signal.throwIfAborted()
      if (!response.success || !Array.isArray(response.groups) || !response.groups.every(isAgentGroup)) {
        throw new Error(response.error || 'Unable to load the groups.')
      }
      return response.groups.filter(isNetwork)
    }
  })
  // Also a group that was made in another tab.
  const groupsQuery = useQuery({ ...groupsRead(userId), enabled, refetchOnMount: 'always' })

  const discoveredQuery = useQuery({
    ...ALWAYS,
    queryKey: ['networks', userId, 'agents', 'discovered'],
    enabled,
    retry: false,
    refetchOnMount: 'always',
    refetchOnWindowFocus: true,
    queryFn: async ({ signal }) => {
      const response = await getAllAgents({ getToken, signal })
      if (!response.success || !Array.isArray(response.agents)) {
        throw new Error(response.error || 'Unable to load discovered agents.')
      }
      return response.agents
    }
  })

  const registeredQuery = useQuery({
    ...ALWAYS,
    queryKey: ['networks', userId, 'agents', 'registered'],
    enabled,
    retry: false,
    refetchOnMount: 'always',
    refetchOnWindowFocus: true,
    queryFn: async ({ signal }) => {
      signal.throwIfAborted()
      const response = await getAgentsByProviderId(getToken)
      signal.throwIfAborted()
      if (!response.success || !Array.isArray(response.agents)) {
        throw new Error(response.error || 'Unable to load registered agents.')
      }
      return response.agents
    }
  })

  const stopReading = (ownerId: string) => queryClient.cancelQueries({ queryKey: networksKey(ownerId), exact: true })
  // A write that failed may have been done, with its answer lost.
  const readAgain = async (ownerId: string) => {
    await stopReading(ownerId)
    return queryClient.fetchQuery({ ...groupsRead(ownerId), staleTime: 0 }).catch(() => undefined)
  }
  // A read may have started while the write was pending. Without a list none is
  // made out of one group: it is read.
  const changeList = async (ownerId: string, change: (groups: AgentGroup[]) => AgentGroup[]) => {
    await stopReading(ownerId)
    const groups = queryClient.getQueryData<AgentGroup[]>(networksKey(ownerId))
    if (groups) queryClient.setQueryData(networksKey(ownerId), change(groups))
    else void queryClient.invalidateQueries({ queryKey: networksKey(ownerId), exact: true })
  }

  const saveMutation = useMutation({
    ...ALWAYS,
    mutationKey,
    scope: { id: `networks:${userId}` },
    retry: false,
    onMutate: ({ ownerId }: SaveVariables) => stopReading(ownerId),
    mutationFn: async (variables: SaveVariables) => {
      try {
        return confirmedGroup(
          variables.kind === 'create'
            ? await createAgentGroup(variables.request, getToken)
            : await updateAgentGroup(variables.request, getToken)
        )
      } catch (error) {
        const groups = await readAgain(variables.ownerId)
        const { kind, request } = variables
        const saved = kind === 'update' && groups?.find((group) => group.group_id === request.group_id && holds(group, request))
        if (saved) return saved
        throw error
      }
    },
    onSuccess: (group, { ownerId }) => changeList(ownerId, (groups) => {
      if (!isNetwork(group)) return groups.filter((item) => item.group_id !== group.group_id)
      return groups.some((item) => item.group_id === group.group_id)
        ? groups.map((item) => (item.group_id === group.group_id ? group : item))
        : [...groups, group]
    })
  })

  const removeMutation = useMutation({
    ...ALWAYS,
    mutationKey,
    scope: { id: `networks:${userId}` },
    retry: false,
    onMutate: ({ ownerId }: { ownerId: string; id: string }) => stopReading(ownerId),
    mutationFn: async ({ ownerId, id }: { ownerId: string; id: string }) => {
      try {
        const response = await deleteAgentGroup(id, getToken)
        // The route answers 404 in the body. A group that is not there is deleted.
        if (!response.success && response.status_code !== 404) {
          throw new Error(response.error || 'The server did not confirm the group was deleted.')
        }
      } catch (error) {
        const groups = await readAgain(ownerId)
        if (!groups || groups.some((group) => group.group_id === id)) throw error
      }
    },
    onSuccess: (_, { ownerId, id }) => changeList(ownerId, (groups) => groups.filter((group) => group.group_id !== id))
  })

  const networks = groupsQuery.data ?? EMPTY_NETWORKS
  const catalogConfirmed = discoveredQuery.isSuccess && registeredQuery.isSuccess
  const agents = useMemo(() => {
    const projected = mergeAgents(discoveredQuery.data ?? EMPTY_AGENTS, registeredQuery.data ?? EMPTY_AGENTS).map(
      projectAgent
    )
    const knownIds = new Set(projected.map((agent) => agent.id))
    for (const network of networks) {
      for (const id of network.agents) {
        if (knownIds.has(id)) continue
        knownIds.add(id)
        projected.push(
          placeholderAgent(
            id,
            catalogConfirmed
              ? 'This agent is not in the currently visible directory.'
              : 'This agent’s details could not be verified.',
            catalogConfirmed ? 'unavailable' : 'unknown'
          )
        )
      }
    }
    return projected
  }, [discoveredQuery.data, registeredQuery.data, catalogConfirmed, networks])

  // Every agent that is not deleted, running or not; no network placeholders.
  const directory = useMemo(
    () => mergeAgentDirectory(discoveredQuery.data ?? EMPTY_AGENTS, registeredQuery.data ?? EMPTY_AGENTS).map(projectAgent),
    [discoveredQuery.data, registeredQuery.data]
  )
  // The same agents as the API gives them, once both reads are there.
  const records = useMemo(
    () => discoveredQuery.data && registeredQuery.data ? mergeAgentDirectory(discoveredQuery.data, registeredQuery.data) : undefined,
    [discoveredQuery.data, registeredQuery.data]
  )

  const requireOwner = useCallback(() => {
    if (!enabled || !userId) throw new Error('Sign in to change groups.')
    return userId
  }, [enabled, userId])
  const { mutateAsync: save } = saveMutation
  const { mutateAsync: deleteNetwork } = removeMutation

  const create = useCallback(
    async (values: NetworkFormValues): Promise<AgentGroup> => {
      const ownerId = requireOwner()
      return save({
        ownerId,
        kind: 'create',
        request: { owner_id: ownerId, name: values.name, description: values.description, agents: values.agentIds }
      })
    },
    [requireOwner, save]
  )

  const update = useCallback(
    async (id: string, fields: Omit<AgentGroupUpdateRequest, 'group_id'>): Promise<AgentGroup> =>
      save({
        ownerId: requireOwner(),
        kind: 'update',
        request: { group_id: id, ...fields }
      }),
    [requireOwner, save]
  )

  const setMembers = useCallback(
    async (id: string, ids: string[]): Promise<AgentGroup> =>
      save({
        ownerId: requireOwner(),
        kind: 'update',
        request: { group_id: id, agents: ids }
      }),
    [requireOwner, save]
  )

  const remove = useCallback(
    async (id: string): Promise<void> => {
      await deleteNetwork({ ownerId: requireOwner(), id })
    },
    [deleteNetwork, requireOwner]
  )

  const { refetch: refetchGroups } = groupsQuery
  const { refetch: refetchDiscovered } = discoveredQuery
  const { refetch: refetchRegistered } = registeredQuery
  const refreshAgents = useCallback(async (): Promise<void> => {
    if (!enabled) return
    await Promise.all([refetchDiscovered({ throwOnError: false }), refetchRegistered({ throwOnError: false })])
  }, [enabled, refetchDiscovered, refetchRegistered])
  const refresh = useCallback(async (): Promise<void> => {
    if (!enabled) return
    await Promise.all([refetchGroups({ throwOnError: false }), refreshAgents()])
  }, [enabled, refetchGroups, refreshAgents])

  return {
    networks,
    agents,
    groupsLoaded: groupsQuery.data !== undefined,
    groupsReading: groupsQuery.isFetching,
    groupsFailed: groupsQuery.isError,
    directory,
    records,
    loading: !isLoaded || groupsQuery.isLoading,
    error: groupsQuery.error?.message ?? (isLoaded && !enabled ? 'Sign in to view groups.' : null),
    agentsLoading: !isLoaded || discoveredQuery.isLoading || registeredQuery.isLoading,
    agentsError:
      discoveredQuery.error?.message ??
      registeredQuery.error?.message ??
      (isLoaded && !enabled ? 'Sign in to view agents.' : null),
    refreshing: groupsQuery.isRefetching || discoveredQuery.isFetching || registeredQuery.isFetching,
    pending,
    refresh,
    refreshAgents,
    create,
    update,
    setMembers,
    remove
  }
}
