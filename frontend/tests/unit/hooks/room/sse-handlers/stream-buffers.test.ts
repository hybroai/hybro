import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { createSSEDispatcher } from '@/hooks/room/sse-handlers/dispatch'
import { createProcessingLifecycle } from '@/hooks/room/processing-lifecycle'
import { useMessageStore } from '@/stores/message-store'
import { useStreamingStore } from '@/stores/streaming-store'
import { useTurnStore } from '@/stores/turn-store'
import type { AnySSEFrame } from '@/lib/types/sse'

const frame = (type: string, data: Record<string, unknown>): AnySSEFrame => ({
  type, conversation_id: 'room-1', timestamp: '2030-01-01T00:00:00.000Z', data,
})
const partial = (messageId: string, clientRequestId: string) => ({
  message_id: messageId, agent_id: 'a1', text: 'Par', artifacts: [], is_complete: false,
  client_request_id: clientRequestId, last_chunk: false,
})

// A chat that 0.4.x stored can hold unfinished output, which a snapshot brings.
describe('the buffers a snapshot filled', () => {
  beforeEach(() => {
    useMessageStore.getState().setRoom('room-1')
    useStreamingStore.setState({ buffers: {} })
    useTurnStore.getState().clear()
  })

  afterEach(() => {
    useMessageStore.getState().clearRoom()
    useStreamingStore.setState({ buffers: {} })
  })

  it('go away with the final answer of their message, and with the end of their turn', async () => {
    const dispatch = createSSEDispatcher({
      conversationId: 'room-1',
      lifecycle: createProcessingLifecycle(() => {}),
      getAgentName: vi.fn().mockResolvedValue('Weather Agent'),
      getAgentSource: vi.fn(),
      hitlRequestIndex: { current: new Map<string, string>() },
      setCancelling: vi.fn(),
      requestSnapshotRef: { current: vi.fn() },
    })
    const buffered = () => Object.keys(useStreamingStore.getState().buffers).sort()

    await dispatch(frame('connected', { connection_id: 'connection-1', room_seq: 0 }))
    await dispatch(frame('snapshot', {
      room_seq: 0, messages: [], tasks: [], hitl: { requests: [], resolved: [] },
      turn_lifecycle_schema: 1, turns: [],
      streaming: {
        'agent-1': partial('agent-1', 'request-1'),
        'agent-2': partial('agent-2', 'request-1'),
        'agent-3': partial('agent-3', 'request-2'),
      },
    }))
    expect(buffered()).toEqual(['agent-1', 'agent-2', 'agent-3'])

    await dispatch(frame('agent_response', {
      room_seq: 1, message_id: 'agent-1', agent_id: 'a1', content: 'Partly cloudy', client_request_id: 'request-1',
    }))
    expect(buffered()).toEqual(['agent-2', 'agent-3'])

    await dispatch(frame('processing_status', {
      room_seq: 2, message_id: 'user-1', client_request_id: 'request-1', status: 'completed', details: null,
    }))
    expect(buffered()).toEqual(['agent-3'])
  })
})
