'use client'

import { useMemo } from 'react'
import { useRoomHistory } from '@/hooks/useRoomHistory'
import { useSessions, waitingOnOwnerCount } from '@/hooks/useSessions'
import type { RoomHistoryResponse } from '@/lib/api/room'
import type { SessionListResponse } from '@/lib/api/session'

/** The sessions with a message that a rule holds; undefined without a list. */
export const waitingSessions = (list: SessionListResponse | undefined) => list?.sessions.filter(({ state }) => state === 'waiting_on_owner')
/** The chats that wait for an answer; undefined without a list. */
export const waitingChats = (list: RoomHistoryResponse | undefined) => list?.items.filter(({ status }) => status === 'awaiting_input')

/**
 * What waits for the owner. The two lists never name the same thing: the
 * session of a chat's question waits for its client, and a chat whose message a
 * rule holds is running.
 */
export function useNotifications({ userId, enabled }: { userId: string; enabled: boolean }) {
  const lists = [useSessions({ userId, enabled }), useRoomHistory({ userId, enabled })] as const
  const [sessions, chats] = [lists[0].data, lists[1].data]
  const approvals = useMemo(() => waitingSessions(sessions), [sessions])
  const questions = useMemo(() => waitingChats(chats), [chats])
  /** Since when both lists are known; 0 when the last try to read one failed or waits for a connection. */
  const readAt = Math.min(...lists.map(list => list.isError || list.failureCount || list.isPaused ? 0 : list.dataUpdatedAt))
  return { approvals, questions, readAt, count: waitingOnOwnerCount(sessions?.sessions) + (questions?.length ?? 0) }
}
