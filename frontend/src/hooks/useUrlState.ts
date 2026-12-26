'use client'

import { startTransition, useCallback, useEffect, useMemo, useOptimistic, useRef } from 'react'
import { usePathname, useRouter, useSearchParams } from 'next/navigation'

/**
 * State kept in the address: its value, a change to it, and the query string.
 * `parse` and `serialize` stay the same functions between renders.
 */
export function useUrlState<T extends object>(
  parse: (params: URLSearchParams) => T,
  serialize: (state: T) => string,
): [T, (patch: Partial<T>) => void, string] {
  const searchParams = useSearchParams()
  const router = useRouter()
  const pathname = usePathname()
  const query = searchParams.toString()
  // What was asked for shows at once, until the router has it: a box that waited
  // for the URL would lose letters of someone who types fast.
  const [shown, show] = useOptimistic(query)
  const state = useMemo(() => parse(new URLSearchParams(shown)), [parse, shown])

  // Two quick changes, such as a filter and then typing, can come before a
  // render: the second builds on the first, not on what the last render showed.
  const latest = useRef(shown)
  useEffect(() => { latest.current = shown })

  const update = useCallback((patch: Partial<T>) => {
    const next = serialize({ ...parse(new URLSearchParams(latest.current)), ...patch })
    if (next === latest.current) return
    latest.current = next
    // A change replaces the history entry, so Back leaves the page instead of
    // stepping through every filter.
    startTransition(() => {
      show(next)
      router.replace(next ? `${pathname}?${next}` : pathname, { scroll: false })
    })
  }, [parse, serialize, pathname, router, show])

  return [state, update, query]
}
