import { beforeEach, describe, expect, it, vi } from 'vitest'
import { createProcessingLifecycle } from '@/hooks/room/processing-lifecycle'
import { createSSEDispatcher } from '@/hooks/room/sse-handlers/dispatch'
import { hitlQuestionEntityId } from '@/lib/hitl/hitl-message-projection'
import { selectComposerState } from '@/lib/selectors/select-composer-state'
import type { AnySSEFrame } from '@/lib/types/sse'
import { useMessageStore } from '@/stores/message-store'
import { useRoomUiStore } from '@/stores/room-ui-store'
import { useTurnStore } from '@/stores/turn-store'

const TS = '2030-01-01T00:00:00.000Z'
const CARD = hitlQuestionEntityId('run-1', 'interaction-1', 'q1', 1)

const root = {
  run_id: 'run-1', message_id: 'run-1', interaction_id: 'interaction-1', request_id: 'q1',
  related_user_message_id: 'user-1', client_request_id: 'client-1',
  question_index: 0, question_count: 1, source: 'supervisor',
}

function room() {
  const requestSnapshot = vi.fn()
  const dispatch = createSSEDispatcher({
    conversationId: 'room-1', lifecycle: createProcessingLifecycle(() => {}),
    hitlRequestIndex: { current: new Map<string, string>() }, setCancelling: () => {},
    getAgentName: async () => 'Agent', getAgentSource: () => 'local',
    requestSnapshotRef: { current: requestSnapshot },
  })
  let roomSeq = 0
  const send = (type: string, data: Record<string, unknown>) => {
    roomSeq += 1
    return dispatch({
      type, conversation_id: 'room-1', timestamp: TS, data: { ...data, room_seq: roomSeq },
    } as AnySSEFrame)
  }
  const run = (type: string, payload: Record<string, unknown>) => send('run_event', {
    event_id: `event-${type}`, run_id: 'run-1', seq: roomSeq + 1, type, payload, correlation_id: 'client-1',
  })
  return {
    requestSnapshot,
    started: () => run('run_started', {
      hybro_turn_id: 'run-1', user_message_id: 'user-1', started_at: TS, mode: 'fast',
    }),
    settled: () => run('run_settled', {
      status: 'canceled', started_at: TS, settled_at: TS, duration_ms: 0, cancellation_code: 'user_requested',
    }),
    request: (requestId = 'q1') => send('hitl_request', {
      ...root, request_id: requestId, prompt: 'Which island?', prompt_type: 'text',
    }),
    response: (status: string) => send('hitl_response', { ...root, status }),
  }
}

const composerMode = () => {
  const { entities, orderedIds } = useMessageStore.getState()
  return selectComposerState('room-1', entities, orderedIds).mode
}

describe('a question event the Turn fold ignores', () => {
  beforeEach(() => {
    useMessageStore.getState().clearRoom()
    useMessageStore.getState().setRoom('room-1')
    useRoomUiStore.getState().resetAll()
    useTurnStore.getState().clear()
    useMessageStore.getState().upsertMessage({
      id: 'user-1', conversationId: 'room-1', messageType: 'user', content: 'Plan a trip',
      senderName: 'You', timestamp: TS, clientRequestId: 'client-1',
    }, 'db')
  })

  it.each(['q1', 'q1-again'])('a request %s for a closed question opens no card', async (requestId) => {
    const live = room()
    await live.started()
    await live.request()
    expect(composerMode()).toBe('hitl_responding')
    await live.response('canceled')
    expect(composerMode()).toBe('normal')

    await live.request(requestId)

    expect(composerMode()).toBe('normal')
    expect(live.requestSnapshot).not.toHaveBeenCalled()
  })

  it('a request of a settled Turn opens no card', async () => {
    const live = room()
    await live.started()
    await live.settled()

    await live.request()

    expect(composerMode()).toBe('normal')
    expect(live.requestSnapshot).not.toHaveBeenCalled()
  })

  it('a later other status does not change the card', async () => {
    const live = room()
    await live.started()
    await live.request()
    await live.response('responded')
    const before = useMessageStore.getState().entities[CARD]
    expect(before).toMatchObject({ hitlRequestId: 'q1', hitlResolved: true })

    await live.response('canceled')

    expect(useMessageStore.getState().entities[CARD]).toEqual(before)
    expect(live.requestSnapshot).not.toHaveBeenCalled()
  })
})
