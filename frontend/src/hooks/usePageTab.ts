'use client'

import { useUrlState } from '@/hooks/useUrlState'

const parse = (params: URLSearchParams) => ({ tab: params.get('tab') === 'sessions' ? 'sessions' : 'overview' })
const serialize = ({ tab }: { tab: string }) => (tab === 'sessions' ? 'tab=sessions' : '')

/** The open tab of a page with "Overview" and "Sessions", kept in the address, and how to change it. */
export function usePageTab(): [string, (tab: string) => void] {
  const [{ tab }, update] = useUrlState(parse, serialize)
  return [tab, next => update({ tab: next })]
}
