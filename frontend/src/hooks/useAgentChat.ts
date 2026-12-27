'use client'

import { useCallback } from 'react'
import { useRouter } from 'next/navigation'
import { routes } from '@/lib/routes'
import type { Agent } from '@/lib/types/agent'
import type { AgentGroup } from '@/lib/types/agent-group'
import { useRoomUiStore } from '@/stores/room-ui-store'

/** Opens a new chat with one agent, and `draft` in its box. */
export function useAgentChat() {
  const router = useRouter()
  return useCallback((agent: Agent, draft = '') => {
    useRoomUiStore.getState().setPendingChatHandoff({ draft, seedAgents: [agent] })
    router.push(routes.chat)
  }, [router])
}

/** Opens a new chat with a group. */
export function useGroupChat() {
  const router = useRouter()
  return useCallback((group: AgentGroup) => {
    useRoomUiStore.getState().setPendingChatHandoff({ draft: '', seedGroup: group })
    router.push(routes.chat)
  }, [router])
}
