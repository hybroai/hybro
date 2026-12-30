import { useState, useCallback } from 'react'
import { useRouter } from 'next/navigation'
import { createNewRoom } from '@/lib/api/room'
import { getActiveQueryClient } from '@/components/providers/query-provider'
import { optimisticallyUpsertCreatedRoom } from '@/lib/room-history-query'
import { toast } from "sonner"
import { useRoomUiStore } from '@/stores/room-ui-store'
import type { Agent } from '@/lib/types/agent'
import type { PendingAttachment } from '@/lib/types/attachments'
import {
  dispatchToAgentScope,
  isMentionDispatchInput,
} from '@/lib/types/agent-group'
import type { MessageDispatchInput, RoomMembershipWriteInput } from '@/lib/types/agent-group'
import { log, newRequestId } from '@/lib/log'

interface UseChatRoomCreationProps {
  userId?: string
  userName?: string
  getToken?: () => Promise<string | null>
}

interface CreateRoomOptions {
  selectedAgents?: Agent[]
  useSupervisor?: boolean
  dispatch: MessageDispatchInput
  attachments?: PendingAttachment[]
}

export function useChatRoomCreation({ userId, userName, getToken }: UseChatRoomCreationProps) {
  const router = useRouter()
  const [creating, setCreating] = useState(false)

  // Create room with user message
  const createRoomWithMessage = useCallback(async (
    userMessage: string,
    options: CreateRoomOptions
  ) => {
    const { 
      selectedAgents = [], 
      useSupervisor = true,
      dispatch,
    } = options

    if (!userId || !userName) {
      toast.error('User information not available')
      return null
    }

    if (!userMessage.trim() && !options.attachments?.length) {
      toast.error('Message cannot be empty')
      return null
    }

    try {
      setCreating(true)

      // Derive membership: Room Settings config (selectedAgents) takes priority,
      // then saved group selection, then empty snapshot.
      let membership: RoomMembershipWriteInput | undefined
      if (selectedAgents.length > 0) {
        membership = {
          membership_seed_input: 'manual',
          room_agent_ids: selectedAgents.map((agent) => agent.agent_id),
        }
      } else if (!isMentionDispatchInput(dispatch) && dispatch.message_target_mode === 'saved_group') {
        membership = { membership_seed_input: "saved_group", seed_group_id: dispatch.target_group_id }
      }

      // The first message names the room.
      // A mention reads as the agent's name (<@id|name> -> @name)
      const displayMessage = userMessage.replace(/<@[^|>]+\|([^>]+)>/g, '@$1').trim()
      const roomName = (displayMessage.length > 30
        ? `${displayMessage.substring(0, 30)}...`
        : displayMessage) || 'New Chat'

      const extendInfo = {
        use_supervisor: useSupervisor,
        initialMessage: userMessage
      }

      const response = await createNewRoom(
        roomName,
        userName,
        getToken,
        extendInfo,
        membership,
      )

      if (response.success && response.room) {
        const conversationId = response.room.conversation_id
        if (!conversationId) {
          throw new Error('Room created but no conversation_id returned')
        }

        const queryClient = getActiveQueryClient()
        if (queryClient) {
          await optimisticallyUpsertCreatedRoom(queryClient, userId, {
            conversation_id: conversationId,
            title: roomName,
            last_activity_at: response.room.room_created_at ?? new Date().toISOString(),
            is_pinned: false,
            pin_order: null,
            status: 'idle',
          })
        }

        // Store the initial message and target scope for the room page. Manual
        // agent snapshots use room_default routing; the selector shows the
        // seeded agent/team name via room membership provenance.
        useRoomUiStore.getState().setPendingRoomData(conversationId, {
          initialMessage: userMessage,
          mode: useSupervisor ? 'supervisor' : 'direct',
          agentScope: dispatchToAgentScope(dispatch),
          clientRequestId: newRequestId(),
          attachments: options.attachments,
        })
        
        return conversationId
      } else {
        throw new Error(response.error || 'Failed to create room')
      }
    } catch (error) {
      log.error('room_create_failed', { error })
      toast.error(error instanceof Error ? error.message : 'Failed to create room')
      return null
    } finally {
      setCreating(false)
    }
  }, [userId, userName, getToken])

  // Create room and navigate (main entry point)
  const createAndNavigate = useCallback(async (
    userMessage: string, 
    options: CreateRoomOptions
  ) => {
    const conversationId = await createRoomWithMessage(userMessage, options)
    
    if (conversationId) {
      router.push(`/room/${conversationId}`)
      return true
    }
    
    return false
  }, [createRoomWithMessage, router])

  return { creating, createAndNavigate }
}
