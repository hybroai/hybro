'use client'

import { useCallback, useEffect, useRef, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { toast } from 'sonner'
import {
  getSessionRecord,
  getSessionSteps,
  type SessionRecord,
  type SessionState,
  type SessionStep,
  type SessionSteps,
  type SessionStepsQuery,
} from '@/lib/api/session'
import { ApiError } from '@/lib/api-client'
import { useAuth } from '@/lib/auth'

const ACTIVE_POLL_MS = 4_000
const IDLE_POLL_MS = 20_000

// The ticket opens on the newest Steps and loads earlier ones on request; past
// the backend's largest page it reads every Step.
const STEPS_PAGE = 50
const STEPS_MAX_PAGE = 200

// What the next steps read asks for: the newest page; every Step from the
// oldest loaded one (anchor), so loaded Steps never slide out; a bigger newest
// page (earlier); or every Step (all).
type StepsRequest =
  | { mode: 'newest' }
  | { mode: 'anchored'; since: string }
  | { mode: 'earlier'; limit: number }
  | { mode: 'all' }
type LoadedSteps = SessionSteps & { mode: StepsRequest['mode'] }

const NEWEST: StepsRequest = { mode: 'newest' }

function stepsQuery(request: StepsRequest): SessionStepsQuery | undefined {
  switch (request.mode) {
    case 'newest': return { limit: STEPS_PAGE }
    case 'anchored': return { since: request.since }
    case 'earlier': return { limit: request.limit }
    case 'all': return undefined
  }
}

// In the order the backend picks a session's state from its Steps.
const ACTIVE_STATES: SessionState[] = ['waiting_on_owner', 'waiting_on_client', 'working']
const isActive = (state: SessionState) => ACTIVE_STATES.includes(state)

// The status to show: an open session with a Step that still reads active is
// not over, whatever the record of another moment says.
function shownState(record: SessionRecord, steps: SessionStep[]): SessionState {
  if (record.state === 'closed' || isActive(record.state)) return record.state
  return ACTIVE_STATES.find(state => steps.some(step => step.state === state)) ?? record.state
}

// How soon to read again. The record and its Steps are two reads, so one can
// miss a change that the other has: until they agree, both poll as for an
// active session. An idle session reads as its newest Step, or open with none.
function pollMs(record: SessionRecord | undefined, steps: SessionStep[] | undefined): number {
  if (!record) return IDLE_POLL_MS
  if (isActive(record.state) || steps?.some(step => isActive(step.state))) return ACTIVE_POLL_MS
  if (!steps || record.state === 'closed') return IDLE_POLL_MS
  return record.state === (steps.at(-1)?.state ?? 'open') ? IDLE_POLL_MS : ACTIVE_POLL_MS
}

function isStepNotFound(error: unknown): boolean {
  if (!(error instanceof ApiError) || error.status !== 404) return false
  const detail = (error.details as { detail?: { code?: unknown } } | undefined)?.detail
  return detail?.code === 'step_not_found'
}

export const recordKey = (sessionId: string) => ['session-record', sessionId] as const
export const stepsKey = (sessionId: string) => ['session-steps', sessionId] as const

/** Reads a session: its record and its messages, the newest first and older ones on request. `removing` stops the reads. */
export function useSessionConversation(sessionId: string, { removing }: { removing: boolean }) {
  const { getToken } = useAuth()
  const queryClient = useQueryClient()

  const refetchInterval = () => pollMs(
    queryClient.getQueryData<SessionRecord>(recordKey(sessionId)),
    queryClient.getQueryData<LoadedSteps>(stepsKey(sessionId))?.steps,
  )
  const record = useQuery({
    queryKey: recordKey(sessionId),
    queryFn: ({ signal }) => getSessionRecord(sessionId, getToken, signal),
    refetchInterval,
    retry: false,
    enabled: !removing,
  })

  // The key never changes: what to ask for lives in refs the read reads, so
  // the loaded Steps stay in the query's data across every change.
  const requestRef = useRef<StepsRequest>(NEWEST)
  const anchorRef = useRef<string | null>(null)
  const mountedRef = useRef(true)
  const [loadingEarlier, setLoadingEarlier] = useState(false)
  useEffect(() => {
    mountedRef.current = true
    return () => { mountedRef.current = false }
  }, [])

  const steps = useQuery({
    queryKey: stepsKey(sessionId),
    queryFn: async ({ signal }): Promise<LoadedSteps> => {
      const request = requestRef.current
      // A read a refetch or an invalidation canceled writes nothing.
      const forget = (error: unknown) => {
        if (!signal.aborted && isStepNotFound(error)) {
          anchorRef.current = null
          requestRef.current = NEWEST
        }
      }
      let mode = request.mode
      let response: SessionSteps
      try {
        response = await getSessionSteps(sessionId, getToken, signal, stepsQuery(request))
      } catch (error) {
        if (request.mode === 'anchored') forget(error)
        throw error
      }
      const anchor = anchorRef.current
      if (request.mode === 'earlier' && anchor !== null && !response.steps.some(step => step.step_id === anchor)) {
        // More Steps were recorded since the last poll than the click asked
        // for: read from the anchor instead, so nothing loaded drops out.
        try {
          response = await getSessionSteps(sessionId, getToken, signal, { since: anchor })
        } catch (error) {
          forget(error)
          throw error
        }
        mode = 'anchored'
      }
      if (!signal.aborted && mode !== 'all' && response.steps.length > 0) {
        anchorRef.current = response.steps[0].step_id
        requestRef.current = { mode: 'anchored', since: response.steps[0].step_id }
      }
      return { ...response, mode }
    },
    enabled: record.data !== undefined && !removing,
    refetchInterval,
    // Leaving the ticket drops its Steps: a new mount starts from the newest.
    gcTime: 0,
  })

  const sessionSteps = steps.data?.steps ?? []
  const canLoadEarlier = steps.data !== undefined && steps.data.mode !== 'all'
    && steps.data.total_steps > steps.data.steps.length

  const loadEarlier = async () => {
    const limit = sessionSteps.length + STEPS_PAGE
    const request: StepsRequest = limit > STEPS_MAX_PAGE ? { mode: 'all' } : { mode: 'earlier', limit }
    const errorsBefore = steps.errorUpdateCount
    setLoadingEarlier(true)
    requestRef.current = request
    const result = await steps.refetch()
    if (!mountedRef.current) return
    setLoadingEarlier(false)
    // Retries ask for the same read; only its final failure is reported, and
    // not when a not-found anchor already sent the next read to the newest.
    if (result.status === 'error' && result.errorUpdateCount > errorsBefore && requestRef.current === request) {
      requestRef.current = anchorRef.current !== null ? { mode: 'anchored', since: anchorRef.current } : NEWEST
      toast.error("Earlier steps couldn't load. Try again.")
    }
  }

  // Stable: the bar refreshes again whenever this changes.
  const refresh = useCallback(async () => {
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: recordKey(sessionId) }),
      queryClient.invalidateQueries({ queryKey: stepsKey(sessionId) }),
      queryClient.invalidateQueries({ queryKey: ['sessions'] }),
    ])
  }, [queryClient, sessionId])

  return {
    record,
    steps,
    sessionSteps,
    // The state to show for the session, once its record is there.
    state: record.data && shownState(record.data, sessionSteps),
    canLoadEarlier,
    loadingEarlier,
    loadEarlier,
    refresh,
  }
}
