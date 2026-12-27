'use client'

import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  getTokenRequirement,
  listClients,
  setTokenRequirement,
  type ClientList,
  type TokenRequirement,
} from '@/lib/api/clients'

export const clientsQueryKey = ['clients'] as const
export const tokenRequirementQueryKey = ['clients', 'token-requirement'] as const

// Hybro often runs on this computer, so it answers when the browser reports no network.
const ALWAYS = { networkMode: 'always' } as const

/** `pollMs` reads them when the page opens, and again while it is open. */
export function useClients(enabled = true, pollMs?: number) {
  return useQuery<ClientList>({
    ...ALWAYS,
    queryKey: clientsQueryKey,
    queryFn: ({ signal }) => listClients(signal),
    enabled,
    refetchInterval: pollMs,
    refetchOnMount: pollMs ? 'always' : true,
  })
}

/** The owner's switch; the Clients page and the Overview notice share it. */
export function useTokenRequirement() {
  return useQuery<TokenRequirement>({
    ...ALWAYS,
    queryKey: tokenRequirementQueryKey,
    queryFn: ({ signal }) => getTokenRequirement(signal),
    staleTime: 30_000,
  })
}

/**
 * A request that changes a client. Its answer can hold a token, so nothing of it
 * stays once its window is gone. The clients and the requirement, whose key is
 * below theirs, are read again also after a failure: it may have been done.
 */
export function useClientRequest<Answer, Input = void>(send: (input: Input) => Promise<Answer>, onSuccess?: (answer: Answer) => void) {
  const queryClient = useQueryClient()
  return useMutation({
    ...ALWAYS,
    gcTime: 0,
    mutationFn: (input: Input) => send(input),
    onSuccess,
    onSettled: () => { void queryClient.invalidateQueries({ queryKey: clientsQueryKey }) },
  })
}

export function useSetTokenRequirement(onSuccess: () => void) {
  const queryClient = useQueryClient()
  return useClientRequest(setTokenRequirement, requirement => {
    queryClient.setQueryData(tokenRequirementQueryKey, requirement)
    onSuccess()
  })
}
