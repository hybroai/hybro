'use client'

import { useEffect, useRef } from 'react'
import { useIsMutating, useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { toast } from 'sonner'
import { listRules, type RuleList, type RuleView } from '@/lib/api/rules'
import { changeRules, type RuleChange } from '@/lib/rules'

export const rulesQueryKey = ['rules'] as const

// Hybro often runs on this computer, so it answers when the browser reports no
// network. Held back, a change would be sent later, unseen.
const ALWAYS = { networkMode: 'always' } as const

/** The owner's check rules, in order, read on every opening and focus, and each `pollMs`. Not by itself while `paused`. */
export function useRules({ pollMs, paused = false }: { pollMs?: number; paused?: boolean } = {}) {
  const { data, isError, refetch } = useQuery<RuleList>({
    ...ALWAYS,
    queryKey: rulesQueryKey,
    queryFn: ({ signal }) => listRules(signal),
    staleTime: 0,
    // A failed read says so at once.
    retry: false,
    refetchInterval: paused ? false : pollMs,
    refetchOnWindowFocus: !paused,
    refetchOnReconnect: !paused,
  })
  return { data, isError, retry: () => { void refetch() } }
}

/**
 * One change at a time, also after the page was left and opened again: `busy`
 * is true for every page. `problem` is why this page's last change did not work.
 */
export function useRuleChange() {
  const queryClient = useQueryClient()
  const busy = useIsMutating({ mutationKey: rulesQueryKey }) > 0
  const onPage = useRef(true)
  useEffect(() => {
    onPage.current = true
    return () => { onPage.current = false }
  }, [])
  const { mutate, data: outcome, reset } = useMutation({
    ...ALWAYS,
    mutationKey: rulesQueryKey,
    mutationFn: ({ shown, change }: Wanted) => changeRules(shown, change),
    onSuccess: async ({ rules, problem }, { done }) => {
      // A read still on its way could bring back the list from before.
      await queryClient.cancelQueries({ queryKey: rulesQueryKey })
      if (rules) queryClient.setQueryData<RuleList>(rulesQueryKey, { rules })
      else {
        // The page tries again, or says that its list may be old. The next page does not get that list.
        await queryClient.invalidateQueries({ queryKey: rulesQueryKey })
        queryClient.removeQueries({ queryKey: rulesQueryKey, type: 'inactive' })
      }
      if (rules && !problem) toast.success(done(rules))
      // Nobody would see it where the page was.
      else if (!onPage.current) toast.error(problem)
    },
  })
  /** `onEnd` runs when the page still stands. */
  const change = (wanted: Wanted, onEnd: () => void) => {
    if (queryClient.isMutating({ mutationKey: rulesQueryKey })) return
    mutate(wanted, { onSuccess: onEnd })
  }
  return { change, busy, problem: outcome?.problem ?? null, reset }
}

interface Wanted {
  /** The rules the owner decided on. */
  shown: RuleView[]
  change: RuleChange
  /** What to say when it applies. */
  done: (rules: RuleView[]) => string
}
