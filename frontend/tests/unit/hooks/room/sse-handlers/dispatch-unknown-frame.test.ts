import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('sonner', () => ({
  toast: { info: vi.fn(), error: vi.fn(), success: vi.fn(), warning: vi.fn() },
}))

import { toast } from 'sonner'
import { createSSEDispatcher } from '@/hooks/room/sse-handlers/dispatch'
import { createProcessingLifecycle } from '@/hooks/room/processing-lifecycle'
import { useMessageStore } from '@/stores/message-store'
import { useStreamingStore } from '@/stores/streaming-store'
import { useTurnStore } from '@/stores/turn-store'
import type { AnySSEFrame } from '@/lib/types/sse'

const frame = (type: string, data: Record<string, unknown>): AnySSEFrame => ({
  type, conversation_id: 'room-1', timestamp: '2030-01-01T00:00:00.000Z', data,
})
const snapshot = (roomSeq: number) => frame('snapshot', {
  room_seq: roomSeq, messages: [], tasks: [], streaming: {},
  hitl: { requests: [], resolved: [] }, turn_lifecycle_schema: 1, turns: [],
})
const status = (roomSeq: number, value: string) => frame('processing_status', {
  room_seq: roomSeq, message_id: 'user-1', client_request_id: 'request-1', status: value, details: null,
})

/** A room with a sent message whose stream has its snapshot at `room_seq` 0. */
async function openStream() {
  const setProcessing = vi.fn()
  const requestSnapshot = vi.fn()
  const lifecycle = createProcessingLifecycle(setProcessing)
  const dispatch = createSSEDispatcher({
    conversationId: 'room-1',
    lifecycle,
    getAgentName: vi.fn().mockResolvedValue('Weather Agent'),
    getAgentSource: vi.fn(),
    hitlRequestIndex: { current: new Map<string, string>() },
    setCancelling: vi.fn(),
    requestSnapshotRef: { current: requestSnapshot },
  })
  useMessageStore.getState().upsertMessage({
    id: 'user-1', conversationId: 'room-1', messageType: 'user', content: 'Hello', senderName: 'You',
    timestamp: '2030-01-01T00:00:00.000Z', clientRequestId: 'request-1',
  }, 'optimistic')
  await dispatch(frame('connected', { connection_id: 'connection-1', room_seq: 0 }))
  await dispatch(snapshot(0))
  return { dispatch, requestSnapshot, setProcessing }
}

const stores = () => ({
  messages: useMessageStore.getState().entities,
  buffers: useStreamingStore.getState().buffers,
  turns: useTurnStore.getState().rooms['room-1'],
})

describe('a live frame the frontend does not know', () => {
  beforeEach(() => {
    vi.useFakeTimers()
    vi.clearAllMocks()
    useMessageStore.getState().setRoom('room-1')
    useStreamingStore.setState({ buffers: {} })
    useTurnStore.getState().clear()
  })

  afterEach(() => {
    vi.useRealTimers()
  })

  // The six types older backends sent, and one that does not exist yet.
  it.each([
    'task_submitted', 'task_update', 'artifact_update', 'agent_response_partial', 'error', 'cancellation', 'future_frame',
  ])('%s changes nothing', async (type) => {
    const { dispatch, setProcessing } = await openStream()
    const before = stores()

    await dispatch(frame(type, {
      room_seq: 1, message_id: 'agent-1', agent_id: 'a1', agent_name: 'Weather Agent', task_id: 'task-1',
      client_request_id: 'request-1', related_message_id: 'user-1', status: 'working',
      content_delta: 'text', error: 'boom', last_chunk: true,
      artifact: { artifact_id: 'artifact-1', parts: [{ kind: 'text', text: 'text' }] },
    }))

    expect(stores()).toEqual(before)
    expect(setProcessing).not.toHaveBeenCalled()
    expect(toast.error).not.toHaveBeenCalled()
  })

  it('leaves a gap that a new snapshot closes, so the stream goes on', async () => {
    const { dispatch, requestSnapshot } = await openStream()

    await dispatch(frame('future_frame', { room_seq: 1 }))
    await dispatch(status(2, 'completed'))
    await vi.advanceTimersByTimeAsync(1_000)
    expect(requestSnapshot).toHaveBeenCalledTimes(1)

    await dispatch(frame('connected', { connection_id: 'connection-2', room_seq: 2 }))
    await dispatch(snapshot(2))
    await dispatch(status(3, 'completed'))
    expect(useMessageStore.getState().entities['user-1'].turnTerminalStatus).toBe('completed')
    await vi.advanceTimersByTimeAsync(1_000)
    expect(requestSnapshot).toHaveBeenCalledTimes(1)
  })
})
