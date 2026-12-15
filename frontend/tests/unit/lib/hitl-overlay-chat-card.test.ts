import { beforeEach, describe, expect, it, vi } from 'vitest'
import { createProcessingLifecycle } from '@/hooks/room/processing-lifecycle'
import { createSSEDispatcher } from '@/hooks/room/sse-handlers/dispatch'
import type { HitlPendingRequest } from '@/lib/api/hitl'
import { hitlQuestionEntityId } from '@/lib/hitl/hitl-message-projection'
import { overlayPendingHitlRequests } from '@/lib/room-sync/hitl-overlay'
import type { AnySSEFrame } from '@/lib/types/sse'
import { useMessageStore } from '@/stores/message-store'
import { useRoomUiStore } from '@/stores/room-ui-store'

vi.mock('@/lib/api/hitl', () => ({
  fetchPendingHitlRequests: vi.fn(),
}))

const timestamp = '2030-01-01T00:00:00.000Z'
const messageId = 'turn-1'

// The bundled orchestrator's pending row for a shown card (chat/orchestrator/answers.py).
// Neither pending source sends `status`, though the type names it.
const portRow: Omit<HitlPendingRequest, 'status'> = {
  request_id: 'request-1',
  message_id: messageId,
  prompt: 'Allow this call to Echo?',
  prompt_type: 'approval',
  choices: [],
  required: true,
  allow_other: false,
  source: 'supervisor',
  interaction_id: 'interaction-1',
  interaction_version: 1,
  question_count: 1,
  question_index: 0,
  client_request_id: 'client-1',
  related_message_id: 'user-1',
  created_at: '2030-01-01T00:00:05.000Z',
}

describe('the pending overlay over a chat card frame', () => {
  beforeEach(() => {
    const store = useMessageStore.getState()
    store.clearRoom()
    store.setRoom('room-1')
    useRoomUiStore.getState().resetAll()
  })

  it('keeps one entity, with the frame id, order, choices and presentation', async () => {
    const hitlRequestIndex = { current: new Map<string, string>() }
    const lifecycle = createProcessingLifecycle(() => {})
    const dispatch = createSSEDispatcher({
      conversationId: 'room-1', lifecycle, hitlRequestIndex, setCancelling: () => {},
      getAgentName: async () => 'Agent', getAgentSource: () => 'local',
      reconcileWithDb: vi.fn(), requestSnapshotRef: { current: vi.fn() },
    })
    useMessageStore.getState().upsertMessage({
      id: 'user-1', conversationId: 'room-1', messageType: 'user', content: 'Run this',
      senderName: 'You', timestamp, clientRequestId: 'client-1',
    }, 'db')
    // The frame leaves an empty choice list out.
    await dispatch({
      type: 'hitl_request', conversation_id: 'room-1', timestamp,
      data: {
        room_seq: 1, request_id: 'request-1', message_id: messageId,
        interaction_id: 'interaction-1', interaction_version: 1,
        client_request_id: 'client-1', related_message_id: 'user-1',
        question_index: 0, question_count: 1, source: 'supervisor',
        prompt: 'Allow this call to Echo?', prompt_type: 'approval',
      },
    } as AnySSEFrame)
    const before = useMessageStore.getState()
    const cardId = hitlQuestionEntityId(messageId, 'interaction-1', 'request-1', 1)
    const shown = before.entities[cardId]
    expect(shown).toBeDefined()

    await overlayPendingHitlRequests('room-1', [portRow as HitlPendingRequest], {
      hitlRequestIndex, getAgentName: async () => 'Agent', getAgentSource: () => 'local',
    })

    const after = useMessageStore.getState()
    const cards = Object.values(after.entities).filter(entity => entity.hitlRequestId === 'request-1')
    expect(cards.map(card => card.id)).toEqual([cardId])
    expect(after.orderedIds).toEqual(before.orderedIds)
    const card = after.entities[cardId]
    expect(card.hitlChoices ?? []).toEqual(shown.hitlChoices ?? [])
    expect(card.hitlPresentation).toEqual(shown.hitlPresentation)
    expect(card.hitlPromptType).toBe('approval')
    expect(card.hitlResolved).toBe(false)
  })
})
