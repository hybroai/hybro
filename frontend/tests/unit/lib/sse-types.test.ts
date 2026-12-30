import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { describe, expect, it } from 'vitest'
import {
  hasSSEFrameEnvelope,
  isRoomSSEType,
  PROCESSING_STATUS,
  ROOM_SSE_TYPES,
} from '@/lib/types/sse'
import type { RoomSSEFrameMap } from '@/lib/types/sse'

/**
 * The frame types the backend can put on a live room stream, read from its
 * source: `to_sse_frame` turns every delivery event into a frame, and the
 * other three files write the frames of the connection itself.
 */
function backendFrameTypes(): string[] {
  const read = (file: string) => readFileSync(resolve(process.cwd(), '../backend', file), 'utf8')
  const translator = read('delivery/translator.py')
  const events = [...translator.matchAll(/return _frame\(\s*[\w.]+,\s*"(\w+)"/g)].map((match) => match[1])
  // A type that is not written out would be missed above.
  expect(events).toHaveLength(translator.match(/return _frame\(/g)!.length)

  const connection = ['delivery/sse/connection.py', 'delivery/sse/manager.py', 'api_gateway/routes/sse_routes.py']
    .flatMap((file) => [...read(file).matchAll(/"type": (?:"(\w+)"|(\w+))/g)])
    // Only `send_message` takes the type from its caller, and it has none.
    .filter((match) => match[2] !== 'message_type')
    .map((match) => match[1] ?? (match[2] === 'SNAPSHOT_FRAME_TYPE' ? 'snapshot' : `unreadable: ${match[2]}`))
  return [...new Set([...events, ...connection])].sort()
}

describe('final room SSE types', () => {
  it('handles exactly the frame types the backend sends', () => {
    expect([...ROOM_SSE_TYPES].sort()).toEqual(backendFrameTypes())
    expect([...ROOM_SSE_TYPES].sort()).toEqual([
      'agent_response', 'connected', 'heartbeat', 'hitl_request', 'hitl_response',
      'processing_status', 'run_event', 'snapshot',
    ])
  })

  it('does not recognize any other type', () => {
    for (const type of [
      'task_submitted', 'task_update', 'artifact_update', 'agent_response_partial', 'error', 'cancellation',
      'hub_agent_event', 'hitl_input_requested', 'hitl_status_update', 'user_message', 'turn_event', 'event_type',
    ]) expect(isRoomSSEType(type)).toBe(false)
  })

  it('requires the final top-level SSE envelope including data', () => {
    expect(hasSSEFrameEnvelope({
      type: 'heartbeat',
      timestamp: '2026-06-04T00:00:00.000Z',
      conversation_id: 'room-1',
      data: {},
    })).toBe(true)

    expect(hasSSEFrameEnvelope({
      type: 'heartbeat',
      timestamp: '2026-06-04T00:00:00.000Z',
      conversation_id: 'room-1',
    })).toBe(false)
  })

  it('rejects legacy outer protocol fields at the top level', () => {
    const legacyEventTypeKey = 'event' + '_type'
    expect(hasSSEFrameEnvelope({
      type: 'heartbeat',
      timestamp: '2026-06-04T00:00:00.000Z',
      conversation_id: 'room-1',
      data: {},
      [legacyEventTypeKey]: 'heartbeat',
    })).toBe(false)

    const legacyPayloadKey = 'pay' + 'load'
    expect(hasSSEFrameEnvelope({
      type: 'run_event',
      timestamp: '2026-06-04T00:00:00.000Z',
      conversation_id: 'room-1',
      data: {},
      [legacyPayloadKey]: {},
    })).toBe(false)

    const legacyRoutingKey = 'target' + '_group'
    expect(hasSSEFrameEnvelope({
      type: 'run_event',
      timestamp: '2026-06-04T00:00:00.000Z',
      conversation_id: 'room-1',
      data: {},
      [legacyRoutingKey]: 'all_agents',
    })).toBe(false)

    expect(hasSSEFrameEnvelope({
      type: 'run_event',
      timestamp: '2026-06-04T00:00:00.000Z',
      conversation_id: 'room-1',
      data: { payload: {} },
    })).toBe(true)
  })

  it('includes queued in processing statuses', () => {
    expect(PROCESSING_STATUS.QUEUED).toBe('queued')
  })

  it('carries the room_seq handshake on connected and heartbeat data', () => {
    const connected = {
      type: 'connected',
      conversation_id: 'room-1',
      timestamp: '2026-07-02T00:00:00.000Z',
      data: { connection_id: 'conn-1', room_seq: 42 },
    } satisfies RoomSSEFrameMap['connected']
    expect(connected.data.room_seq).toBe(42)

    const heartbeat = {
      type: 'heartbeat',
      conversation_id: 'room-1',
      timestamp: '2026-07-02T00:00:00.000Z',
      data: { room_seq: 42 },
    } satisfies RoomSSEFrameMap['heartbeat']
    expect(heartbeat.data.room_seq).toBe(42)
  })

  it('pins the snapshot frame shape', () => {
    const snapshot = {
      type: 'snapshot',
      conversation_id: 'room-1',
      timestamp: '2026-07-02T00:00:00.000Z',
      data: {
        room_seq: 7,
        messages: [],
        tasks: [],
        hitl: { requests: [], resolved: [] },
        streaming: {},
      },
    } satisfies RoomSSEFrameMap['snapshot']
    expect(snapshot.data.room_seq).toBe(7)
  })

  it('allows room_seq / room_event_id / parent_event_id on delta data', () => {
    const delta = {
      type: 'processing_status',
      conversation_id: 'room-1',
      timestamp: '2026-07-02T00:00:00.000Z',
      data: {
        message_id: 'm1',
        status: 'completed',
        client_request_id: 'cr-1',
        details: null,
        room_seq: 8,
        room_event_id: 'evt-8',
        parent_event_id: 'evt-3',
      },
    } satisfies RoomSSEFrameMap['processing_status']
    expect(delta.data.room_seq).toBe(8)
    expect(delta.data.room_event_id).toBe('evt-8')
    expect(delta.data.parent_event_id).toBe('evt-3')
  })
})

describe('RoomSSEFrameMap HITL durable events', () => {
  it('allows hitl_request without client_request_id', () => {
    const frame = {
      type: 'hitl_request',
      conversation_id: 'room-1',
      timestamp: '2026-07-02T00:00:00.000Z',
      data: {
        request_id: 'hitl-1',
        message_id: 'agent-msg-1',
        source: 'agent',
        prompt: 'Need revenue',
        prompt_type: 'text',
        question_count: 1,
        question_index: 0,
      },
    } satisfies RoomSSEFrameMap['hitl_request']

    expect(frame.data.request_id).toBe('hitl-1')
  })

  it('allows hitl_response without client_request_id', () => {
    const frame = {
      type: 'hitl_response',
      conversation_id: 'room-1',
      timestamp: '2026-07-02T00:00:00.000Z',
      data: {
        request_id: 'hitl-1',
        message_id: 'agent-msg-1',
        source: 'agent',
        status: 'responded',
        question_count: 1,
        question_index: 0,
      },
    } satisfies RoomSSEFrameMap['hitl_response']

    expect(frame.data.status).toBe('responded')
  })
})
