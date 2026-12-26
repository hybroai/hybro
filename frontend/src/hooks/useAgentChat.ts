'use client'

import { useCallback } from 'react'
import { useRouter } from 'next/navigation'
import { routes } from '@/lib/routes'
import type { Agent } from '@/lib/types/agent'
import { useRoomUiStore } from '@/stores/room-ui-store'

/** Opens a new chat with one agent, and `draft` in its box. */
export function useAgentChat() {
  const router = useRouter()
  return useCallback((agent: Agent, draft = '') => {
    useRoomUiStore.getState().setPendingChatHandoff({ draft, seedAgents: [agent] })
    router.push(routes.chat)
  }, [router])
}
