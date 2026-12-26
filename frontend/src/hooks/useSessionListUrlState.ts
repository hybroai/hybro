'use client'

import { useUrlState } from '@/hooks/useUrlState'
import { parseSessionListState, serializeSessionListState } from '@/lib/session-list-state'

export const useSessionListUrlState = () => useUrlState(parseSessionListState, serializeSessionListState)
