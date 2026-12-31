import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { AnySSEFrame, RoomSnapshotTurn, SnapshotData } from '@/lib/types/sse'
import { createProcessingLifecycle } from '@/hooks/room/processing-lifecycle'
import { createSSEDispatcher } from '@/hooks/room/sse-handlers/dispatch'
import { useRoomUiStore } from '@/stores/room-ui-store'
import {
  BOOTSTRAP_SNAPSHOT_MS,
  REORDER_WINDOW_MS,
  RoomReducer,
  applySnapshotToStores,
} from '../room-reducer'
import { useMessageStore } from '@/stores/message-store'
import { useStreamingStore } from '@/stores/streaming-store'
import { selectCanonicalComposerAuthority, useTurnStore } from '@/stores/turn-store'
import { useTurnPresentationStore } from '@/stores/turn-presentation-store'
import {
  hitlQuestionEntityId,
  hitlRequestKey,
} from '@/lib/hitl/hitl-message-projection'
import { selectComposerState } from '@/lib/selectors/select-composer-state'
import { validateCanonicalSnapshotTurns } from '@/lib/turn-lifecycle/contract'
import { validateProjectionClosure } from '@/lib/turn-lifecycle/fold'

function frame(type: string, data: Record<string, unknown>, roomSeq?: number): AnySSEFrame {
  return {
    type,
    timestamp: '2026-07-02T00:00:00.000Z',
    conversation_id: 'room-1',
    data: roomSeq === undefined ? data : { ...data, room_seq: roomSeq },
  } as AnySSEFrame
}

function makeReducer(onDelta?: (f: AnySSEFrame) => Promise<void>, requestSnapshot?: () => void) {
  const reducer = new RoomReducer({
    conversationId: 'room-1',
    onDelta: onDelta ?? (async () => {}),
    requestSnapshot: requestSnapshot ?? (() => {}),
  })
  return reducer
}

function emptySnapshot(roomSeq: number) {
  return {
    room_seq: roomSeq,
    messages: [],
    tasks: [],
    hitl: { requests: [], resolved: [] },
    streaming: {},
    turn_lifecycle_schema: 1,
    turns: [],
  }
}

function snapshotTurn(state: RoomSnapshotTurn['state']): RoomSnapshotTurn {
  const terminal = state !== 'active'
  return {
    hybro_turn_id: 'run-1', run_id: 'run-1', user_message_id: 'user-1', client_request_id: 'client-1', state,
    started_at: '2030-01-01T00:00:00.000Z',
    settled_at: terminal ? '2030-01-01T00:00:01.000Z' : null,
    duration_ms: terminal ? 1000 : null,
    terminal_code: state === 'canceled' ? 'user_requested' : state === 'failed' ? 'internal_error' : null,
    terminal_summary: state === 'failed' ? 'The run failed.' : null,
    internal_turns: state === 'completed' ? [{
      internal_turn_id: 'turn-1', attempt: 1, message_ids: ['assistant-1'],
      tool_call_ids: [], status: 'completed',
    }] : [],
    activity: [], current_assistant: null,
    final_answer: state === 'completed' ? {
      message_id: 'assistant-1', internal_turn_id: 'turn-1', text: 'Done',
      status: 'completed', order: 1,
    } : null,
    final_committed: state === 'completed', hitl_interactions: [],
    active_interaction_id: null, agent_call_message_ids: [],
  }
}

function cancellingHitlReducer() {
  const lifecycle = createProcessingLifecycle((active) => {
    useRoomUiStore.getState().setProcessing('room-1', active)
  })
  lifecycle.startProcessing('user-1', 'client-1')
  // The real HITL handler retains correlation while clearing the send guard.
  lifecycle.stopProcessing({ clearMessageId: false })
  useRoomUiStore.getState().setCancelling('room-1', true)
  expect(lifecycle.isSendGuardActive()).toBe(false)
  expect(useRoomUiStore.getState().getRoomFlags('room-1')).toMatchObject({
    processing: false, cancelling: true,
  })
  const timeout = vi.fn()
  lifecycle.armCancelTimeout(timeout)
  const placeholderId = lifecycle.placeholderId('room-1')
  useMessageStore.getState().upsertMessage({
    id: placeholderId, conversationId: 'room-1', messageType: 'agent', content: '',
    senderName: 'Assistant', timestamp: '2030-01-01T00:00:00.000Z',
  }, 'sse')
  const reducer = new RoomReducer({
    conversationId: 'room-1', onDelta: async () => {}, requestSnapshot: vi.fn(),
    processingLifecycle: lifecycle,
  })
  return { reducer, lifecycle, timeout, placeholderId }
}

describe('RoomReducer', () => {
  beforeEach(() => {
    vi.useFakeTimers()
    useRoomUiStore.getState().resetAll()
    useMessageStore.getState().clearRoom()
    useStreamingStore.getState().clearRoom('room-1')
    useTurnStore.getState().clear()
    useTurnPresentationStore.getState().clear()
  })

  afterEach(() => {
    vi.useRealTimers()
  })

  it.each(['canceled', 'failed', 'completed'] as const)(
    'unlocks a matching %s snapshot after HITL cleared the send guard',
    async (state) => {
      const { reducer, lifecycle, timeout, placeholderId } = cancellingHitlReducer()
      await reducer.handle(frame('connected', { room_seq: 5 }))
      await reducer.handle(frame('snapshot', {
        ...emptySnapshot(5), turns: [snapshotTurn(state)],
      }))

      expect(useTurnStore.getState().rooms['room-1'].turns['run-1'].state).toBe(state)
      expect(selectCanonicalComposerAuthority(useTurnStore.getState().rooms['room-1']).normalComposerBlocked).toBe(false)
      expect(useRoomUiStore.getState().getRoomFlags('room-1').cancelling).toBe(false)
      expect(lifecycle.isProcessingResolved()).toBe(true)
      expect(lifecycle.isSendGuardActive()).toBe(false)
      expect(lifecycle.getMessageId()).toBeNull()
      expect(lifecycle.getClientRequestId()).toBeNull()
      expect(lifecycle.isPlaceholderDismissed()).toBe(true)
      expect(useMessageStore.getState().entities[placeholderId]).toBeUndefined()
      vi.advanceTimersByTime(15001)
      expect(timeout).not.toHaveBeenCalled()
      lifecycle.dispose()
    },
  )

  it.each(['wrong user', 'wrong request', 'nonterminal', 'invalid', 'stale'])(
    'does not clean up the current HITL cancellation for a %s snapshot',
    async (scenario) => {
      const { reducer, lifecycle, timeout, placeholderId } = cancellingHitlReducer()
      await reducer.handle(frame('connected', { room_seq: 5 }))
      await reducer.handle(frame('snapshot', emptySnapshot(5)))
      const turn = snapshotTurn(scenario === 'nonterminal' ? 'active' : 'canceled')
      if (scenario === 'wrong user') turn.user_message_id = 'other-user'
      if (scenario === 'wrong request') turn.client_request_id = 'other-request'
      if (scenario === 'invalid') turn.active_interaction_id = 'missing-interaction'
      await reducer.handle(frame('snapshot', {
        ...emptySnapshot(scenario === 'stale' ? 4 : 6), turns: [turn],
      }))

      if (['wrong user', 'wrong request', 'nonterminal'].includes(scenario)) {
        expect(useTurnStore.getState().rooms['room-1'].turns['run-1'].state).toBe(turn.state)
      } else {
        expect(useTurnStore.getState().rooms['room-1'].order).toEqual([])
      }
      expect(useRoomUiStore.getState().getRoomFlags('room-1').cancelling).toBe(true)
      expect(lifecycle.getMessageId()).toBe('user-1')
      expect(lifecycle.getClientRequestId()).toBe('client-1')
      expect(lifecycle.isSendGuardActive()).toBe(false)
      expect(lifecycle.isProcessingResolved()).toBe(false)
      expect(lifecycle.isPlaceholderDismissed()).toBe(false)
      expect(useMessageStore.getState().entities[placeholderId]).toBeDefined()
      vi.advanceTimersByTime(15001)
      expect(timeout).toHaveBeenCalledOnce()
      lifecycle.dispose()
    },
  )

  it('preserves the unsequenced legacy fold when the handshake has no room_seq', async () => {
    const deltas: string[] = []
    const requests: string[] = []
    const reducer = makeReducer(async (f) => {
      deltas.push(f.type)
    }, () => requests.push('snapshot'))
    await reducer.handle(frame('connected', { connection_id: 'conn-1' }))
    await reducer.handle(frame('agent_response', { message_id: 'm1' }))
    expect(reducer.enabled).toBe(false)
    expect(deltas).toEqual(['agent_response'])
    expect(requests).toEqual([])
  })

  it('buffers deltas before the first snapshot and replays them in order', async () => {
    const deltas: string[] = []
    const reducer = makeReducer(async (f) => {
      deltas.push(f.type)
    })
    await reducer.handle(frame('connected', { connection_id: 'c', room_seq: 5 }))
    await reducer.handle(frame('agent_response', { message_id: 'm1' }, 6))
    await reducer.handle(frame('agent_response', { message_id: 'm2' }, 7))
    expect(deltas).toEqual([])

    await reducer.handle(frame('snapshot', emptySnapshot(5)))
    expect(deltas).toEqual(['agent_response', 'agent_response'])
  })

  it('discards deltas at or below the snapshot watermark', async () => {
    const deltas: string[] = []
    const reducer = makeReducer(async (f) => {
      deltas.push(f.type)
    })
    await reducer.handle(frame('connected', { connection_id: 'c', room_seq: 5 }))
    await reducer.handle(frame('agent_response', { message_id: 'stale' }, 4))
    await reducer.handle(frame('snapshot', emptySnapshot(5)))
    expect(deltas).toEqual([])

    await reducer.handle(frame('agent_response', { message_id: 'm1' }, 6))
    expect(deltas).toEqual(['agent_response'])
  })

  it('buffers out-of-order deltas in the reorder window and drains in order', async () => {
    const deltas: string[] = []
    const reducer = makeReducer(async (f) => {
      deltas.push(`${f.type}:${(f.data as { room_seq?: number }).room_seq}`)
    })
    await reducer.handle(frame('connected', { connection_id: 'c', room_seq: 0 }))
    await reducer.handle(frame('snapshot', emptySnapshot(0)))

    await reducer.handle(frame('agent_response', { message_id: 'm2' }, 2))
    expect(deltas).toEqual([]) // gap: seq 1 missing → buffered
    await reducer.handle(frame('agent_response', { message_id: 'm1' }, 1))
    expect(deltas).toEqual(['agent_response:1', 'agent_response:2'])
  })

  it('requests a forced snapshot when a gap outlasts the reorder window', async () => {
    const requests: string[] = []
    const reducer = makeReducer(async () => {}, () => requests.push('force'))
    await reducer.handle(frame('connected', { connection_id: 'c', room_seq: 0 }))
    await reducer.handle(frame('snapshot', emptySnapshot(0)))

    await reducer.handle(frame('agent_response', { message_id: 'm2' }, 3))
    expect(requests).toEqual([])
    vi.advanceTimersByTime(REORDER_WINDOW_MS + 1)
    expect(requests).toEqual(['force'])
  })

  it('requests a snapshot when the bootstrap window passes without one', async () => {
    const requests: string[] = []
    const reducer = makeReducer(async () => {}, () => requests.push('force'))
    await reducer.handle(frame('connected', { connection_id: 'c', room_seq: 0 }))
    expect(requests).toEqual([])
    vi.advanceTimersByTime(BOOTSTRAP_SNAPSHOT_MS + 1)
    expect(requests).toEqual(['force'])
  })

  it('requests a snapshot on the first delta before any snapshot', async () => {
    const requests: string[] = []
    const reducer = makeReducer(async () => {}, () => requests.push('force'))
    await reducer.handle(frame('connected', { connection_id: 'c', room_seq: 0 }))
    await reducer.handle(frame('agent_response', { message_id: 'm1' }, 1))
    expect(requests).toEqual(['force'])
  })

  it('requests a snapshot when a heartbeat reveals one lost tail event', async () => {
    const requests: string[] = []
    const reducer = makeReducer(async () => {}, () => requests.push('force'))
    await reducer.handle(frame('connected', { connection_id: 'c', room_seq: 3 }))
    await reducer.handle(frame('snapshot', emptySnapshot(3)))

    await reducer.handle(frame('heartbeat', { room_seq: 4 }))
    vi.advanceTimersByTime(400)
    expect(requests).toEqual(['force'])
  })

  it('rejects a stale replacement snapshot before it can regress stores', async () => {
    const requests: string[] = []
    const reducer = makeReducer(async (delta) => {
      const data = delta.data as { message_id?: string }
      if (data.message_id === 'm6') {
        useMessageStore.getState().upsertMessage({
          id: 'm6', conversationId: 'room-1', messageType: 'agent', content: 'newer live value',
          senderName: 'Weather Agent', timestamp: '2030-01-01T00:00:06.000Z',
        }, 'sse')
      }
    }, () => requests.push('force'))
    await reducer.handle(frame('connected', { connection_id: 'c', room_seq: 5 }))
    await reducer.handle(frame('snapshot', emptySnapshot(5)))
    await reducer.handle(frame('agent_response', { message_id: 'm6' }, 6))
    expect(useMessageStore.getState().entities.m6?.content).toBe('newer live value')

    await reducer.handle(frame('snapshot', emptySnapshot(4)))

    expect(requests).toEqual(['force'])
    expect(useMessageStore.getState().entities.m6?.content).toBe('newer live value')
    await reducer.handle(frame('agent_response', { message_id: 'm7' }, 7))
    expect(requests).toEqual(['force'])
  })

  it('preserves the applied watermark across reconnects and rejects an older bootstrap snapshot', async () => {
    const requests: string[] = []
    const applied: string[] = []
    const reducer = makeReducer(async (delta) => {
      const data = delta.data as { message_id?: string }
      if (data.message_id) applied.push(data.message_id)
      if (data.message_id === 'm6') {
        useMessageStore.getState().upsertMessage({
          id: 'm6', conversationId: 'room-1', messageType: 'agent', content: 'newer live value',
          senderName: 'Weather Agent', timestamp: '2030-01-01T00:00:06.000Z',
        }, 'sse')
      }
    }, () => requests.push('force'))
    await reducer.handle(frame('connected', { connection_id: 'c1', room_seq: 5 }))
    await reducer.handle(frame('snapshot', emptySnapshot(5)))
    await reducer.handle(frame('agent_response', { message_id: 'm6' }, 6))

    await reducer.handle(frame('connected', { connection_id: 'c2', room_seq: 6 }))
    await reducer.handle(frame('snapshot', emptySnapshot(5)))

    expect(requests).toEqual(['force'])
    expect(useMessageStore.getState().entities.m6?.content).toBe('newer live value')
    await reducer.handle(frame('snapshot', emptySnapshot(6)))
    await reducer.handle(frame('agent_response', { message_id: 'm7' }, 7))
    expect(applied).toEqual(['m6', 'm7'])
  })

  it('requests a snapshot when a heartbeat reveals a gap while idle', async () => {
    const requests: string[] = []
    const reducer = makeReducer(async () => {}, () => requests.push('force'))
    await reducer.handle(frame('connected', { connection_id: 'c', room_seq: 3 }))
    await reducer.handle(frame('snapshot', emptySnapshot(3)))

    await reducer.handle(frame('heartbeat', { room_seq: 6 }))
    expect(requests).toEqual([])
    vi.advanceTimersByTime(400)
    expect(requests).toEqual(['force'])
  })
})

describe('applySnapshotToStores', () => {
  beforeEach(() => {
    useMessageStore.getState().clearRoom()
    useStreamingStore.getState().clearRoom('room-1')
    useTurnStore.getState().clear()
    useTurnPresentationStore.getState().clear()
  })

  it('hydrates a pure legacy snapshot without claiming canonical authority', () => {
    const snapshot = {
      room_seq: 2,
      messages: [{
        message_id: 'legacy-agent-1', agent_id: 'agent-1', agent_name: 'Weather Agent',
        content: 'Sunny', parts: null, related_message_id: 'user-1',
        client_request_id: 'client-1', status: null, task_status: 'completed',
        task_content: null, task_error: null, requires_input: false,
        requires_auth: false, step_number: null, total_steps: null,
        created_at: null, ts: '2030-01-01T00:00:01.000Z', artifacts: null,
        status_logs: [],
      }],
      tasks: [], hitl: { requests: [], resolved: [] }, streaming: {},
    }

    expect(applySnapshotToStores('room-1', snapshot, new Map())).toBe(true)
    expect(useMessageStore.getState().entities['legacy-agent-1']?.content).toBe('Sunny')
    expect(useTurnStore.getState().rooms['room-1']).toBeUndefined()
  })

  it.each(['failed', 'canceled'] as const)(
    'hydrates a %s Turn whose last internal Turn completed',
    (state) => {
      // The deadline right after a tool batch: the tool turn closed
      // completed and the Run settled with no further internal Turn.
      const turn: RoomSnapshotTurn = {
        ...snapshotTurn(state),
        internal_turns: [{
          internal_turn_id: 'turn-1', attempt: 1, message_ids: ['assistant-1'],
          tool_call_ids: ['inv_weather_0001'], status: 'completed',
        }],
        activity: [{
          kind: 'tool', id: 'inv_weather_0001', internal_turn_id: 'turn-1',
          tool_call_id: 'inv_weather_0001', label: 'Weather Agent', input: {},
          partial_result: '', result: 'Sunny', is_error: false, duration_ms: 10,
          status: 'completed', update_index: 0, order: 1,
        }],
      }

      expect(applySnapshotToStores('room-1', {
        ...emptySnapshot(9), turn_lifecycle_schema: 1 as const, turns: [turn],
      }, new Map())).toBe(true)
      expect(useTurnStore.getState().rooms['room-1'].turns['run-1']).toMatchObject({
        state,
        internalTurns: [expect.objectContaining({ status: 'completed' })],
      })
    },
  )

  it('atomically replaces canonical Turns while preserving presentation state', () => {
    const canonicalSnapshot = {
      room_seq: 5,
      messages: [{
        message_id: 'orchestrator:run-1:inv_weather_0001',
        agent_id: null,
        content: '',
        parts: null,
        related_message_id: 'user-1',
        client_request_id: 'client-1',
        status: null,
        task_status: 'completed',
        task_content: null,
        task_error: null,
        requires_input: false,
        requires_auth: false,
        step_number: null,
        total_steps: null,
        created_at: null,
        ts: '2030-01-01T00:00:01.000Z',
        artifacts: null,
        status_logs: [],
      }],
      tasks: [],
      hitl: { requests: [], resolved: [] },
      streaming: {},
      turn_lifecycle_schema: 1 as const,
      turns: [{
        hybro_turn_id: 'run-1',
        run_id: 'run-1',
        user_message_id: 'user-1',
        client_request_id: 'client-1',
        state: 'active' as const,
        started_at: '2030-01-01T00:00:00.000Z',
        settled_at: null,
        duration_ms: null,
        terminal_code: null,
        terminal_summary: null,
        internal_turns: [],
        activity: [],
        current_assistant: null,
        final_answer: null,
        final_committed: false,
        hitl_interactions: [],
        active_interaction_id: null,
        agent_call_message_ids: ['orchestrator:run-1:inv_weather_0001'],
      }],
    }

    expect(applySnapshotToStores('room-1', canonicalSnapshot)).toBe(true)
    useTurnPresentationStore.getState().setExpanded('run-1', false)
    expect(applySnapshotToStores('room-1', { ...canonicalSnapshot, room_seq: 6 })).toBe(true)

    expect(useTurnStore.getState().rooms['room-1'].turns['run-1']).toMatchObject({
      id: 'run-1', userMessageId: 'user-1', clientRequestId: 'client-1',
      agentCallMessageIds: ['orchestrator:run-1:inv_weather_0001'],
    })
    expect(useTurnPresentationStore.getState().turns['run-1']).toMatchObject({
      expanded: false, manualAction: 'collapsed',
    })
  })

  it('restores canonical snapshot-only HITL requests before DB hydration', () => {
    const snapshot = {
      ...emptySnapshot(3),
      turn_lifecycle_schema: 1 as const,
      turns: [{
        hybro_turn_id: 'run-1', run_id: 'run-1', user_message_id: 'user-1',
        client_request_id: 'client-1', state: 'awaiting_input' as const,
        started_at: '2030-01-01T00:00:00.000Z', settled_at: null, duration_ms: null,
        terminal_code: null, terminal_summary: null, internal_turns: [], activity: [],
        current_assistant: null, final_answer: null, final_committed: false,
        hitl_interactions: [{
          interaction_id: 'interaction-1', state: 'awaiting_input' as const,
          request_ids: ['request-1', 'request-2'], requested_at: '2030-01-01T00:00:01.000Z', resumed_at: null,
          requests: [{
            request_id: 'request-1', message_id: 'hitl-message-1', question_index: 0,
            question_count: 2, prompt: 'Continue?', prompt_type: 'confirmation', choices: [],
            source: 'supervisor', agent_label: null, status: 'requested' as const, answer_ref: null,
          }, {
            request_id: 'request-2', message_id: 'hitl-message-1', question_index: 1,
            question_count: 2, prompt: 'Add details', prompt_type: 'text', choices: [],
            source: 'supervisor', agent_label: null, status: 'requested' as const, answer_ref: null,
          }],
        }],
        active_interaction_id: 'interaction-1', agent_call_message_ids: [],
      }],
      hitl: {
        requests: [{
          room_seq: 3, run_id: 'run-1', request_id: 'request-1', message_id: 'hitl-message-1',
          interaction_id: 'interaction-1', related_user_message_id: 'user-1',
          client_request_id: 'client-1', question_index: 0, question_count: 2,
          prompt: 'Continue?', prompt_type: 'confirmation', source: 'supervisor',
          ts: '2030-01-01T00:00:01.000Z',
        }, {
          room_seq: 3, run_id: 'run-1', request_id: 'request-2', message_id: 'hitl-message-1',
          interaction_id: 'interaction-1', related_user_message_id: 'user-1',
          client_request_id: 'client-1', question_index: 1, question_count: 2,
          prompt: 'Add details', prompt_type: 'text', source: 'supervisor',
          ts: '2030-01-01T00:00:01.000Z',
        }],
        resolved: [],
      },
    }

    const index = new Map<string, string>()
    expect(applySnapshotToStores('room-1', snapshot, index)).toBe(true)
    const firstKey = hitlRequestKey('interaction-1', 'request-1')
    const secondKey = hitlRequestKey('interaction-1', 'request-2')
    const firstId = hitlQuestionEntityId(
      'hitl-message-1', 'interaction-1', 'request-1', 2,
    )
    const secondId = hitlQuestionEntityId(
      'hitl-message-1', 'interaction-1', 'request-2', 2,
    )
    const entities = useMessageStore.getState().entities
    expect(entities['hitl-message-1'].hitlRequestId).toBeUndefined()
    expect(entities[firstId]).toMatchObject({
      hitlRequestId: 'request-1', hitlMessageId: 'hitl-message-1',
      hitlPrompt: 'Continue?', clientRequestId: 'client-1', relatedMessageId: 'user-1',
    })
    expect(entities[secondId]).toMatchObject({
      hitlRequestId: 'request-2', hitlMessageId: 'hitl-message-1',
      hitlPrompt: 'Add details', clientRequestId: 'client-1', relatedMessageId: 'user-1',
    })
    expect(index).toEqual(new Map([
      [firstKey, firstId],
      [secondKey, secondId],
    ]))

    const incompleteInventory = {
      ...snapshot,
      room_seq: 4,
      turns: [{
        ...snapshot.turns[0],
        hitl_interactions: [{
          ...snapshot.turns[0].hitl_interactions[0],
          requests: [snapshot.turns[0].hitl_interactions[0].requests[0]],
        }],
      }],
      hitl: { ...snapshot.hitl, requests: [snapshot.hitl.requests[0]] },
    }
    expect(applySnapshotToStores('room-1', incompleteInventory, index)).toBe(false)
    expect(index).toEqual(new Map([
      [firstKey, firstId],
      [secondKey, secondId],
    ]))
  })

  it('restores a rolling-deploy legacy HITL request against an exact canonical Turn root', () => {
    const snapshot = {
      ...emptySnapshot(9),
      turn_lifecycle_schema: 1 as const,
      turns: [{
        hybro_turn_id: 'run-1', run_id: 'run-1', user_message_id: 'user-1',
        client_request_id: 'client-1', state: 'active' as const,
        started_at: '2030-01-01T00:00:00.000Z', settled_at: null, duration_ms: null,
        terminal_code: null, terminal_summary: null,
        internal_turns: [{
          internal_turn_id: 'turn-1', attempt: 1, message_ids: [],
          tool_call_ids: ['inv_travel_0001'], status: 'active' as const,
        }],
        activity: [{
          kind: 'tool' as const, id: 'inv_travel_0001', internal_turn_id: 'turn-1',
          tool_call_id: 'inv_travel_0001', label: 'Travel Planner Agent', input: {},
          partial_result: '', result: null, is_error: null, duration_ms: null,
          status: 'suspended' as const, update_index: 1, order: 8,
          execution_kind: 'agent' as const, target_name: 'Travel Planner Agent',
          request_summary: 'Plan a trip', detail_available: false,
        }],
        current_assistant: null, final_answer: null, final_committed: false,
        hitl_interactions: [], active_interaction_id: null, agent_call_message_ids: [],
      }],
      hitl: {
        requests: [{
          request_id: 'request-1', message_id: 'orchestrator:run-1:call_private',
          interaction_id: 'interaction-1', interaction_status: 'pending',
          interaction_version: 1, related_message_id: 'user-1',
          client_request_id: 'client-1', question_index: 0, question_count: 1,
          prompt: 'Which island?', prompt_type: 'text', source: 'agent',
          source_step_id: 'private-call-record', ts: '2030-01-01T00:00:01.000Z',
        }],
        resolved: [],
      },
    }

    expect(applySnapshotToStores('room-1', snapshot, new Map())).toBe(true)
    const requestId = hitlQuestionEntityId(
      'orchestrator:run-1:call_private', 'interaction-1', 'request-1', 1,
    )
    expect(useMessageStore.getState().entities[requestId]).toMatchObject({
      senderName: 'Travel Planner Agent',
      hitlRequestId: 'request-1',
      hitlPrompt: 'Which island?',
      clientRequestId: 'client-1',
      relatedMessageId: 'user-1',
    })
    expect(useTurnStore.getState().rooms['room-1'].turns['run-1'].state).toBe('active')
  })

  it('accepts legacy snapshot HITL rows missing new correlation fields', () => {
    const snapshot = {
      ...emptySnapshot(3),
      turn_lifecycle_schema: 1 as const,
      turns: [{
        hybro_turn_id: 'run-1', run_id: 'run-1', user_message_id: 'user-1',
        client_request_id: 'client-1', state: 'active' as const,
        started_at: '2030-01-01T00:00:00.000Z', settled_at: null, duration_ms: null,
        terminal_code: null, terminal_summary: null, internal_turns: [], activity: [],
        current_assistant: null, final_answer: null, final_committed: false,
        hitl_interactions: [], active_interaction_id: null, agent_call_message_ids: [],
      }],
      hitl: {
        requests: [{
          request_id: 'legacy-request',
          message_id: 'orchestrator:run-1:legacy_private',
          interaction_id: 'legacy-interaction', question_index: 0, question_count: 1,
          prompt: 'Legacy prompt?', prompt_type: 'text', source: 'agent',
          ts: '2030-01-01T00:00:01.000Z',
        }],
        resolved: [],
      },
    }

    expect(applySnapshotToStores('room-1', snapshot, new Map())).toBe(true)
    expect(useTurnStore.getState().rooms['room-1'].turns['run-1']).toBeDefined()
  })

  it('rejects canonical snapshot HITL rows missing correlation fields', () => {
    const snapshot = {
      ...emptySnapshot(3),
      turn_lifecycle_schema: 1 as const,
      turns: [{
        hybro_turn_id: 'run-1', run_id: 'run-1', user_message_id: 'user-1',
        client_request_id: 'client-1', state: 'active' as const,
        started_at: '2030-01-01T00:00:00.000Z', settled_at: null, duration_ms: null,
        terminal_code: null, terminal_summary: null, internal_turns: [], activity: [],
        current_assistant: null, final_answer: null, final_committed: false,
        hitl_interactions: [], active_interaction_id: null, agent_call_message_ids: [],
      }],
      hitl: {
        requests: [{
          room_seq: 3, run_id: 'run-1', request_id: 'canonical-request',
          message_id: 'orchestrator:run-1:inv_request_0001',
          interaction_id: 'canonical-interaction', question_index: 0, question_count: 1,
          prompt: 'Canonical prompt?', prompt_type: 'text', source: 'agent',
          ts: '2030-01-01T00:00:01.000Z',
        }],
        resolved: [],
      },
    }

    expect(applySnapshotToStores('room-1', snapshot, new Map())).toBe(false)
    expect(useTurnStore.getState().rooms['room-1']).toBeUndefined()
  })

  it('keeps canceled rolling-deploy HITL requests out of the composer projection', () => {
    const snapshot = {
      ...emptySnapshot(9),
      turn_lifecycle_schema: 1 as const,
      turns: [{
        hybro_turn_id: 'run-1', run_id: 'run-1', user_message_id: 'user-1',
        client_request_id: 'client-1', state: 'active' as const,
        started_at: '2030-01-01T00:00:00.000Z', settled_at: null, duration_ms: null,
        terminal_code: null, terminal_summary: null, internal_turns: [], activity: [],
        current_assistant: null, final_answer: null, final_committed: false,
        hitl_interactions: [], active_interaction_id: null, agent_call_message_ids: [],
      }],
      hitl: {
        requests: [{
          request_id: 'request-1', message_id: 'orchestrator:run-1:call_private',
          interaction_id: 'interaction-1', interaction_status: 'canceled',
          related_message_id: 'user-1', client_request_id: 'client-1',
          question_index: 0, question_count: 1, prompt: 'Which island?',
          prompt_type: 'text', source: 'agent', status: 'canceled',
          ts: '2030-01-01T00:00:01.000Z',
        }],
        resolved: [],
      },
    }

    expect(applySnapshotToStores('room-1', snapshot, new Map())).toBe(true)
    const requestId = hitlQuestionEntityId(
      'orchestrator:run-1:call_private', 'interaction-1', 'request-1', 1,
    )
    expect(useMessageStore.getState().entities[requestId]).toMatchObject({
      hitlRequestId: 'request-1', hitlResolved: true,
    })
  })

  it('does not apply a canonical HITL request that contradicts an existing entity root', () => {
    useMessageStore.getState().setRoom('room-1')
    useMessageStore.getState().upsertMessage({
      id: 'orchestrator:run-1:inv_request_0001', conversationId: 'room-1',
      messageType: 'agent', content: '', senderName: 'Agent',
      timestamp: '2030-01-01T00:00:01.000Z', clientRequestId: 'client-1',
      relatedMessageId: 'user-1',
    }, 'sse')
    const snapshot = {
      ...emptySnapshot(3),
      turn_lifecycle_schema: 1 as const,
      turns: [{
        hybro_turn_id: 'run-1', run_id: 'run-1', user_message_id: 'other-user',
        client_request_id: 'other-client', state: 'active' as const,
        started_at: '2030-01-01T00:00:00.000Z', settled_at: null, duration_ms: null,
        terminal_code: null, terminal_summary: null, internal_turns: [], activity: [],
        current_assistant: null, final_answer: null, final_committed: false,
        hitl_interactions: [], active_interaction_id: null, agent_call_message_ids: [],
      }],
      hitl: {
        requests: [{
          room_seq: 3, run_id: 'run-1', request_id: 'request-1',
          message_id: 'orchestrator:run-1:inv_request_0001',
          interaction_id: 'interaction-1', related_user_message_id: 'other-user',
          client_request_id: 'other-client', question_index: 0, question_count: 1,
          prompt: 'Wrong root?', prompt_type: 'text', source: 'agent',
          ts: '2030-01-01T00:00:01.000Z',
        }],
        resolved: [],
      },
    }
    const index = new Map<string, string>()

    expect(applySnapshotToStores('room-1', snapshot, index)).toBe(false)
    expect(useMessageStore.getState().entities['orchestrator:run-1:inv_request_0001']?.hitlRequestId).toBeUndefined()
    expect(useTurnStore.getState().rooms['room-1']).toBeUndefined()
    expect(index.size).toBe(0)
  })

  it('rejects a canonical top-level HITL prompt absent from the Turn inventory', () => {
    const snapshot = {
      ...emptySnapshot(4),
      turn_lifecycle_schema: 1 as const,
      turns: [{
        hybro_turn_id: 'run-1', run_id: 'run-1', user_message_id: 'user-1',
        client_request_id: 'client-1', state: 'active' as const,
        started_at: '2030-01-01T00:00:00.000Z', settled_at: null, duration_ms: null,
        terminal_code: null, terminal_summary: null, internal_turns: [], activity: [],
        current_assistant: null, final_answer: null, final_committed: false,
        hitl_interactions: [], active_interaction_id: null, agent_call_message_ids: [],
      }],
      hitl: {
        requests: [{
          room_seq: 4, run_id: 'run-1', request_id: 'phantom-request',
          message_id: 'orchestrator:run-1:inv_agent', interaction_id: 'phantom-interaction',
          related_user_message_id: 'user-1', client_request_id: 'client-1',
          question_index: 0, question_count: 1, prompt: 'Phantom?',
          prompt_type: 'text', source: 'agent', status: 'requested',
          ts: '2030-01-01T00:00:01.000Z',
        }],
        resolved: [],
      },
    }

    expect(applySnapshotToStores('room-1', snapshot, new Map())).toBe(false)
    expect(useTurnStore.getState().rooms['room-1']).toBeUndefined()
    expect(useMessageStore.getState().entities['orchestrator:run-1:inv_agent']).toBeUndefined()
  })

  it('rejects malformed canonical snapshot capability without mutating the Turn projection', () => {
    expect(applySnapshotToStores('room-1', {
      ...emptySnapshot(2),
      turns: undefined,
    } as never)).toBe(false)
    expect(useTurnStore.getState().rooms['room-1']).toBeUndefined()
  })

  it('folds snapshot messages and streams into the stores', () => {
    applySnapshotToStores('room-1', {
      room_seq: 3,
      turn_lifecycle_schema: 1,
      turns: [],
      messages: [
        {
          message_id: 'm1',
          agent_id: 'a1',
          agent_name: 'Weather Agent',
          content: 'Hello',
          parts: null,
          related_message_id: null,
          client_request_id: 'cr-1',
          status: null,
          task_status: 'completed',
          task_content: null,
          task_error: null,
          requires_input: false,
          requires_auth: false,
          step_number: null,
          total_steps: null,
          created_at: null,
          ts: '2026-07-02T00:00:00.000Z',
          artifacts: null,
          status_logs: [],
        },
      ],
      tasks: [],
      hitl: { requests: [], resolved: [] },
      streaming: {
        m2: {
          message_id: 'm2',
          agent_id: 'a2',
          text: 'Par',
          artifacts: [],
          is_complete: false,
          client_request_id: 'cr-2',
          last_chunk: false,
        },
      },
    })

    const messages = useMessageStore.getState().entities
    expect(messages['m1']).toMatchObject({
      messageType: 'agent',
      content: 'Hello',
      agentId: 'a1',
      senderName: 'Weather Agent',
      taskStatus: 'completed',
      clientRequestId: 'cr-1',
    })
    const buffers = useStreamingStore.getState().buffers
    expect(buffers['m2']?.text).toBe('Par')
  })

  it('retains the turn terminal status when snapshot arrives before DB hydration', () => {
    applySnapshotToStores('room-1', {
      room_seq: 2,
      turn_lifecycle_schema: 1,
      turns: [],
      messages: [
        {
          message_id: 'user-1',
          agent_id: null,
          content: null,
          parts: null,
          related_message_id: null,
          client_request_id: 'cr-1',
          status: 'completed',
          task_status: null,
          task_content: null,
          task_error: null,
          requires_input: false,
          requires_auth: false,
          step_number: null,
          total_steps: null,
          created_at: null,
          ts: null,
          artifacts: null,
          status_logs: [
            {
              message: 'Planning the next actions',
              timestamp: '2026-07-02T00:00:01.000Z',
              turn_phase: 'collecting',
            },
          ],
        },
      ],
      tasks: [],
      hitl: { requests: [], resolved: [] },
      streaming: {},
    })

    expect(useMessageStore.getState().entities['user-1']).toMatchObject({
      messageType: 'user',
      clientRequestId: 'cr-1',
      turnTerminalStatus: 'completed',
    })

    useMessageStore.getState().upsertMessage({
      id: 'user-1',
      conversationId: 'room-1',
      messageType: 'user',
      content: 'Actual persisted prompt',
      senderName: 'Developer Local',
      timestamp: '2026-07-02T00:00:00.000Z',
    }, 'db')

    expect(useMessageStore.getState().entities['user-1']).toMatchObject({
      content: 'Actual persisted prompt',
      turnTerminalStatus: 'completed',
    })
  })
})


// Snapshots written out by hand from the backend fold of the logs in
// backend/tests/test_snapshot_late_events.py: a Run parked on a shown Agent
// question (q1), then stopped, failed or completed with no response for it.
describe('snapshot hydration of a settled Turn that still shows a question', () => {
  const CALL = 'inv_agent_0001'
  const MESSAGE = `orchestrator:run-1:${CALL}`
  const T0 = '2030-01-01T00:00:00Z'
  const T1 = '2030-01-01T00:00:01Z'
  const ROW_TS = '2030-01-01T00:00:00+00:00'
  const PROMPTS = ['Which island?', 'How many nights?']

  type SnapshotRequest = Record<string, unknown>
  const turnQuestion = (index: number, count: number, status: 'requested' | 'responded' = 'requested') => ({
    request_id: `q${index + 1}`, message_id: MESSAGE, question_index: index, question_count: count,
    prompt: PROMPTS[index], prompt_type: 'text', choices: [], source: 'agent',
    agent_label: 'Travel Agent', status, answer_ref: null,
  })
  const roomRequest = (index: number, count: number, roomSeq: number): SnapshotRequest => ({
    request_id: `q${index + 1}`, message_id: MESSAGE, prompt: PROMPTS[index], prompt_type: 'text',
    source: 'agent', run_id: 'run-1', required: true, allow_other: false,
    agent_label: 'Travel Agent', interaction_id: 'interaction-1', question_count: count,
    question_index: index, related_user_message_id: 'user-1', client_request_id: 'client-1',
    room_seq: roomSeq, ts: ROW_TS,
  })
  const agentTool = (status: 'canceled' | 'suspended' | 'completed', order: number) => ({
    kind: 'tool' as const, id: CALL, internal_turn_id: 'turn-1', tool_call_id: CALL,
    label: 'Travel Agent', input: {}, partial_result: '',
    result: status === 'suspended' ? null : status === 'completed' ? 'Sunny' : '',
    is_error: status === 'suspended' ? null : false,
    duration_ms: status === 'suspended' ? null : 0,
    status, update_index: 1, execution_kind: 'agent' as const,
    target_name: 'Travel Agent', request_summary: '', detail_available: false, order,
  })
  const commentary = {
    kind: 'assistant' as const, message_id: 'assistant-1', internal_turn_id: 'turn-1',
    text: 'Asking the agent.', status: 'completed' as const, order: 4,
  }
  const base = {
    hybro_turn_id: 'run-1', run_id: 'run-1', user_message_id: 'user-1',
    client_request_id: 'client-1', started_at: T0, current_assistant: null,
    agent_call_message_ids: [],
  }

  // B1 (canceled), B2 (failed), and B1 with a two-question questionnaire: L,
  // then a canceled or failed run_settled.
  function stoppedSnapshot(
    state: 'canceled' | 'failed',
    { count = 1, responded = false }: { count?: number, responded?: boolean } = {},
  ) {
    const requests = Array.from({ length: count }, (_, index) => roomRequest(index, count, 5 + index))
    const resolved: SnapshotRequest[] = []
    if (responded) {
      Object.assign(requests[0], {
        status: 'responded', interaction_status: null, interaction_version: null, application_status: null,
      })
      resolved.push({
        request_id: 'q1', message_id: MESSAGE, source: 'agent', status: 'responded',
        interaction_id: 'interaction-1', question_count: 1, question_index: 0, run_id: 'run-1',
        related_user_message_id: 'user-1', client_request_id: 'client-1', room_seq: 7, ts: ROW_TS,
      })
    }
    return {
      ...emptySnapshot(9 + count),
      turn_lifecycle_schema: 1 as const,
      turns: [{
        ...base, state,
        settled_at: T1, duration_ms: 1000,
        terminal_code: state === 'canceled' ? 'user_requested' : 'budget_exhausted',
        terminal_summary: state === 'failed' ? 'The run used its budget.' : null,
        internal_turns: [{
          internal_turn_id: 'turn-1', attempt: 1, message_ids: [],
          tool_call_ids: [CALL], status: 'aborted' as const,
        }],
        activity: [agentTool('canceled', 3)],
        final_answer: null, final_committed: false,
        hitl_interactions: [{
          interaction_id: 'interaction-1', state: 'awaiting_input' as const,
          request_ids: requests.map((request) => request.request_id as string),
          requests: Array.from({ length: count }, (_, index) => (
            turnQuestion(index, count, responded ? 'responded' : 'requested')
          )),
          requested_at: T0, resumed_at: null,
        }],
        active_interaction_id: null,
      }],
      hitl: { requests, resolved },
    }
  }

  // P: the Run still waits on q1.
  function awaitingSnapshot() {
    return {
      ...emptySnapshot(8),
      turn_lifecycle_schema: 1 as const,
      turns: [{
        ...base, state: 'awaiting_input' as const,
        settled_at: null, duration_ms: null, terminal_code: null, terminal_summary: null,
        internal_turns: [{
          internal_turn_id: 'turn-1', attempt: 1, message_ids: ['assistant-1'],
          tool_call_ids: [CALL], status: 'active' as const,
        }],
        activity: [commentary, agentTool('suspended', 5)],
        final_answer: null, final_committed: false,
        hitl_interactions: [{
          interaction_id: 'interaction-1', state: 'awaiting_input' as const,
          request_ids: ['q1'], requests: [turnQuestion(0, 1)],
          requested_at: T0, resumed_at: null,
        }],
        active_interaction_id: 'interaction-1',
      }],
      hitl: { requests: [roomRequest(0, 1, 7)], resolved: [] },
    }
  }

  // P without run_waiting_input, then the tool's result, a final answer in
  // t2, and a completed run_settled.
  function completedSnapshot() {
    return {
      ...emptySnapshot(15),
      turn_lifecycle_schema: 1 as const,
      turns: [{
        ...base, state: 'completed' as const,
        settled_at: T1, duration_ms: 1000, terminal_code: null, terminal_summary: null,
        internal_turns: [{
          internal_turn_id: 'turn-1', attempt: 1, message_ids: ['assistant-1'],
          tool_call_ids: [CALL], status: 'completed' as const,
        }, {
          internal_turn_id: 'turn-2', attempt: 1, message_ids: ['assistant-2'],
          tool_call_ids: [], status: 'completed' as const,
        }],
        activity: [commentary, agentTool('completed', 5)],
        final_answer: {
          message_id: 'assistant-2', internal_turn_id: 'turn-2', text: 'Done',
          status: 'completed' as const, order: 12,
        },
        final_committed: true,
        hitl_interactions: [{
          interaction_id: 'interaction-1', state: 'awaiting_input' as const,
          request_ids: ['q1'], requests: [turnQuestion(0, 1)],
          requested_at: ROW_TS, resumed_at: null,
        }],
        active_interaction_id: null,
      }],
      hitl: { requests: [roomRequest(0, 1, 7)], resolved: [] },
    }
  }

  const cardId = (index = 0, count = 1) => hitlQuestionEntityId(MESSAGE, 'interaction-1', `q${index + 1}`, count)
  const composerMode = () => {
    const { entities, orderedIds } = useMessageStore.getState()
    return selectComposerState('room-1', entities, orderedIds).mode
  }

  beforeEach(() => {
    useMessageStore.getState().clearRoom()
    useStreamingStore.getState().clearRoom('room-1')
    useTurnStore.getState().clear()
    useTurnPresentationStore.getState().clear()
  })

  it('the settled shape passes the snapshot checks', () => {
    const index = new Map<string, string>()

    expect(applySnapshotToStores('room-1', stoppedSnapshot('canceled'), index)).toBe(true)

    const turn = useTurnStore.getState().rooms['room-1'].turns['run-1']
    expect(turn).toMatchObject({ state: 'canceled', activeInteractionId: undefined })
    expect(validateProjectionClosure(turn)).toBeNull()
    expect(useMessageStore.getState().entities[cardId()]).toMatchObject({
      hitlRequestId: 'q1', hitlPrompt: 'Which island?',
      clientRequestId: 'client-1', relatedMessageId: 'user-1',
    })
  })

  it.each([
    ['canceled', () => stoppedSnapshot('canceled'), 1],
    ['failed', () => stoppedSnapshot('failed'), 1],
    ['completed', () => completedSnapshot(), 1],
    ['canceled questionnaire', () => stoppedSnapshot('canceled', { count: 2 }), 2],
  ])('a settled Turn\'s unanswered card hydrates closed: %s', (_name, build, count) => {
    const index = new Map<string, string>()

    expect(applySnapshotToStores('room-1', build(), index)).toBe(true)

    for (let question = 0; question < count; question++) {
      expect(useMessageStore.getState().entities[cardId(question, count)]).toMatchObject({
        hitlRequestId: `q${question + 1}`, hitlResolved: true,
      })
    }
    expect(index.size).toBe(0)
    expect(composerMode()).toBe('normal')
  })

  it.each(['canceled', 'failed'] as const)('a card shown live before a snapshot of the %s Turn hydrates closed', (state) => {
    const index = new Map<string, string>()
    expect(applySnapshotToStores('room-1', awaitingSnapshot(), index)).toBe(true)
    expect(useMessageStore.getState().entities[cardId()]).toMatchObject({ hitlResolved: false })

    expect(applySnapshotToStores('room-1', stoppedSnapshot(state), index)).toBe(true)

    expect(useMessageStore.getState().entities[cardId()]).toMatchObject({
      hitlRequestId: 'q1', hitlResolved: true,
    })
    expect(index.size).toBe(0)
    expect(composerMode()).toBe('normal')
  })

  it('a failed Turn whose card of two questions was only partly logged loads', () => {
    // Recovery gave up on the row of the second question.
    const snapshot = stoppedSnapshot('failed')
    snapshot.turns[0].hitl_interactions[0].requests = [turnQuestion(0, 2)]
    snapshot.hitl.requests = [roomRequest(0, 2, 5)]

    expect(applySnapshotToStores('room-1', snapshot, new Map())).toBe(true)

    expect(useMessageStore.getState().entities[cardId(0, 2)]).toMatchObject({
      hitlRequestId: 'q1', hitlResolved: true,
    })
    expect(composerMode()).toBe('normal')
  })

  // The counts of the logged questions of one card, in order.
  it.each([
    ['active, one question of two', 'awaiting', [2], false],
    ['active, both questions', 'awaiting', [2, 2], true],
    ['not active yet, one question of two', 'active', [2], true],
    ['given up, one question of two', 'failed', [2], true],
    ['given up, more questions than the count', 'failed', [1, 1], false],
    ['given up, two different counts', 'failed', [2, 3], false],
  ] as const)('checks the question count of a card: %s', (_name, kind, counts, loads) => {
    const snapshot = kind === 'failed' ? stoppedSnapshot('failed') : awaitingSnapshot()
    const turn = snapshot.turns[0]
    const built = {
      ...snapshot,
      turns: [{
        ...turn,
        ...(kind === 'active' ? { state: 'active', active_interaction_id: null } : {}),
        hitl_interactions: [{
          ...turn.hitl_interactions[0],
          request_ids: counts.map((_count, index) => `q${index + 1}`),
          requests: counts.map((count, index) => turnQuestion(index, count)),
        }],
      }],
      hitl: { requests: counts.map((count, index) => roomRequest(index, count, 5 + index)), resolved: [] },
    } as unknown as SnapshotData

    expect(applySnapshotToStores('room-1', built, new Map())).toBe(loads)
  })

  it('a Turn whose card of two questions is only partly closed loads', () => {
    // The second response is not written yet, or never: the Turn may be one
    // recovery gave up on, with no run_settled after it.
    const snapshot = awaitingSnapshot()
    const partly = {
      ...snapshot,
      turns: [{
        ...snapshot.turns[0], state: 'active' as const, active_interaction_id: null,
        hitl_interactions: [{
          ...snapshot.turns[0].hitl_interactions[0], state: 'canceled',
          request_ids: ['q1', 'q2'],
          requests: [{ ...turnQuestion(0, 2), status: 'canceled' }, turnQuestion(1, 2)],
        }],
      }],
      hitl: { requests: [{ ...roomRequest(0, 2, 7), status: 'canceled' }, roomRequest(1, 2, 8)], resolved: [] },
    } as unknown as SnapshotData

    expect(applySnapshotToStores('room-1', partly, new Map())).toBe(true)

    const firstId = hitlQuestionEntityId(MESSAGE, 'interaction-1', 'q1', 2)
    expect(useMessageStore.getState().entities[firstId]).toMatchObject({ hitlRequestId: 'q1', hitlResolved: true })
  })

  it('a legacy-root row of a settled Turn keeps today\'s hydration', () => {
    const snapshot = stoppedSnapshot('canceled')
    const legacyMessage = 'orchestrator:run-1:legacy_private'
    snapshot.hitl.requests.push({
      request_id: 'legacy-q', message_id: legacyMessage, interaction_id: 'legacy-interaction',
      related_message_id: 'user-1', client_request_id: 'client-1', question_index: 0,
      question_count: 1, prompt: 'Legacy prompt?', prompt_type: 'text', source: 'agent', ts: ROW_TS,
    })
    const index = new Map<string, string>()

    expect(applySnapshotToStores('room-1', snapshot, index)).toBe(true)

    const legacyId = hitlQuestionEntityId(legacyMessage, 'legacy-interaction', 'legacy-q', 1)
    expect(useMessageStore.getState().entities[legacyId]).toMatchObject({
      hitlRequestId: 'legacy-q', hitlResolved: false,
    })
    expect(useMessageStore.getState().entities[cardId()]).toMatchObject({ hitlResolved: true })
    expect(index.get(hitlRequestKey('legacy-interaction', 'legacy-q'))).toBe(legacyId)
  })

  it('only the settled Turn\'s card closes when another Turn awaits input', () => {
    const snapshot = stoppedSnapshot('canceled')
    const awaiting = awaitingSnapshot()
    const otherCall = 'inv_agent_0002'
    const otherMessage = `orchestrator:run-2:${otherCall}`
    const [turn] = awaiting.turns
    const otherTool = { ...turn.activity[1], id: otherCall, tool_call_id: otherCall }
    const otherQuestion = { ...turn.hitl_interactions[0].requests[0], request_id: 'r2', message_id: otherMessage }
    const otherTurn = {
      ...turn,
      hybro_turn_id: 'run-2', run_id: 'run-2', user_message_id: 'user-2', client_request_id: 'client-2',
      internal_turns: [{ ...turn.internal_turns[0], tool_call_ids: [otherCall] }],
      activity: [turn.activity[0], otherTool],
      hitl_interactions: [{
        ...turn.hitl_interactions[0], interaction_id: 'interaction-2',
        request_ids: ['r2'], requests: [otherQuestion],
      }],
      active_interaction_id: 'interaction-2',
    }
    const twoTurns = {
      ...snapshot,
      room_seq: 20,
      turns: [...snapshot.turns, otherTurn],
      hitl: {
        requests: [...snapshot.hitl.requests, {
          ...roomRequest(0, 1, 18), request_id: 'r2', message_id: otherMessage, run_id: 'run-2',
          interaction_id: 'interaction-2', related_user_message_id: 'user-2', client_request_id: 'client-2',
        }],
        resolved: [],
      },
    } as typeof snapshot
    const index = new Map<string, string>()

    expect(applySnapshotToStores('room-1', twoTurns, index)).toBe(true)

    const otherId = hitlQuestionEntityId(otherMessage, 'interaction-2', 'r2', 1)
    expect(useMessageStore.getState().entities[cardId()]).toMatchObject({ hitlRequestId: 'q1', hitlResolved: true })
    expect(useMessageStore.getState().entities[otherId]).toMatchObject({ hitlRequestId: 'r2', hitlResolved: false })
    expect(index).toEqual(new Map([[hitlRequestKey('interaction-2', 'r2'), otherId]]))
    expect(composerMode()).toBe('hitl_responding')
  })

  it('a card of a Turn awaiting input stays pending', () => {
    const index = new Map<string, string>()

    expect(applySnapshotToStores('room-1', awaitingSnapshot(), index)).toBe(true)

    expect(useMessageStore.getState().entities[cardId()]).toMatchObject({
      hitlRequestId: 'q1', hitlResolved: false,
    })
    expect(index).toEqual(new Map([[hitlRequestKey('interaction-1', 'q1'), cardId()]]))
    expect(composerMode()).toBe('hitl_responding')
  })

  it('an answered card is unchanged', () => {
    const index = new Map<string, string>()

    expect(applySnapshotToStores('room-1', stoppedSnapshot('canceled', { responded: true }), index)).toBe(true)

    // The entity today's hydration builds for this snapshot.
    expect(useMessageStore.getState().entities[cardId()]).toEqual(TODAYS_ANSWERED_CARD)
    expect(index.size).toBe(0)
    expect(composerMode()).toBe('normal')
  })

  it('a snapshot without the canonical capability keeps today\'s hydration', () => {
    const settled = validateCanonicalSnapshotTurns(stoppedSnapshot('canceled'))
    expect(settled).not.toBeNull()
    expect(useTurnStore.getState().replaceSnapshot('room-1', settled ?? [])).toEqual({ ok: true })
    const legacy = {
      room_seq: 10, messages: [], tasks: [], streaming: {},
      hitl: { requests: [roomRequest(0, 1, 5)], resolved: [] },
    }
    const index = new Map<string, string>()

    expect(applySnapshotToStores('room-1', legacy, index)).toBe(true)

    expect(useMessageStore.getState().entities[cardId()]).toMatchObject({
      hitlRequestId: 'q1', hitlResolved: false,
    })
    expect(index.get(hitlRequestKey('interaction-1', 'q1'))).toBe(cardId())
    expect(composerMode()).toBe('hitl_responding')
  })
})

describe('a snapshot taken between an answer and run_resumed', () => {
  const T0 = '2030-01-01T00:00:00Z'
  const MESSAGE = 'run-1'
  const PROMPTS = ['Which island?', 'How many nights?']

  // The backend's fold of a shown card whose first `answered` questions have
  // their hitl_response.
  function cardSnapshot(count: number, answered: number) {
    const indexes = Array.from({ length: count }, (_, index) => index)
    const identity = (index: number) => ({
      request_id: `q${index + 1}`, message_id: MESSAGE, source: 'supervisor',
      question_index: index, question_count: count,
    })
    const root = {
      run_id: 'run-1', interaction_id: 'interaction-1',
      related_user_message_id: 'user-1', client_request_id: 'client-1',
    }
    return {
      ...emptySnapshot(5 + count + answered),
      turn_lifecycle_schema: 1 as const,
      turns: [{
        ...snapshotTurn('active'),
        state: 'awaiting_input' as const,
        hitl_interactions: [{
          interaction_id: 'interaction-1', state: 'awaiting_input' as const,
          request_ids: indexes.map((index) => `q${index + 1}`),
          requests: indexes.map((index) => ({
            ...identity(index), prompt: PROMPTS[index], prompt_type: 'text', choices: [],
            agent_label: null, answer_ref: null,
            status: index < answered ? 'responded' as const : 'requested' as const,
          })),
          requested_at: T0, resumed_at: null,
        }],
        active_interaction_id: 'interaction-1',
      }],
      hitl: {
        requests: indexes.map((index): Record<string, unknown> => ({
          ...identity(index), ...root, prompt: PROMPTS[index], prompt_type: 'text',
          required: true, allow_other: false, interaction_version: 1,
          room_seq: 3 + index, ts: T0,
          ...(index < answered ? {
            status: 'responded', interaction_status: null,
            interaction_version: null, application_status: null,
          } : {}),
        })),
        resolved: indexes.slice(0, answered).map((index): Record<string, unknown> => ({
          ...identity(index), ...root, status: 'responded', answer_text: 'An answer',
          room_seq: 6 + count + index, ts: T0,
        })),
      },
    }
  }

  const cardId = (index: number, count: number) => (
    hitlQuestionEntityId(MESSAGE, 'interaction-1', `q${index + 1}`, count)
  )
  const requestKey = (index: number) => hitlRequestKey('interaction-1', `q${index + 1}`)
  const composer = () => {
    const { entities, orderedIds } = useMessageStore.getState()
    return selectComposerState('room-1', entities, orderedIds)
  }
  const turn = () => useTurnStore.getState().rooms['room-1']?.turns['run-1']

  beforeEach(() => {
    useMessageStore.getState().clearRoom()
    useStreamingStore.getState().clearRoom('room-1')
    useTurnStore.getState().clear()
    useTurnPresentationStore.getState().clear()
  })

  it.each([
    ['one question, not answered', 1, 0],
    ['one question, answered', 1, 1],
    ['two questions, none answered', 2, 0],
    ['two questions, one answered', 2, 1],
    ['two questions, both answered', 2, 2],
  ])('loads, and offers a card until its answer arrives: %s', (_name, count, answered) => {
    const index = new Map<string, string>()
    const questions = Array.from({ length: count }, (_, question) => question)
    // The answers of a card are taken together and logged one by one.
    const open = answered === 0

    expect(applySnapshotToStores('room-1', cardSnapshot(count, answered), index)).toBe(true)

    expect(turn()).toMatchObject({
      state: 'awaiting_input', activeInteractionId: 'interaction-1', clientRequestId: 'client-1',
    })
    for (const question of questions) {
      expect(useMessageStore.getState().entities[cardId(question, count)]).toMatchObject({
        hitlRequestId: `q${question + 1}`, hitlResolved: !open,
        clientRequestId: 'client-1', relatedMessageId: 'user-1',
      })
    }
    expect(index).toEqual(new Map(open
      ? questions.map((question) => [requestKey(question), cardId(question, count)])
      : []))
    expect(composer().mode).toBe(open ? 'hitl_responding' : 'normal')
    expect(composer().pendingHitls).toHaveLength(open ? count : 0)
    // The Turn still waits, so the normal composer cannot send yet.
    expect(selectCanonicalComposerAuthority(useTurnStore.getState().rooms['room-1']).normalComposerBlocked).toBe(true)
  })

  it.each([1, 2])('closes a card of %i that was open on the page', (count) => {
    const index = new Map<string, string>()
    expect(applySnapshotToStores('room-1', cardSnapshot(count, 0), index)).toBe(true)
    expect(composer().mode).toBe('hitl_responding')

    expect(applySnapshotToStores('room-1', cardSnapshot(count, 1), index)).toBe(true)

    expect(composer().mode).toBe('normal')
    expect(index.size).toBe(0)
  })

  it('leaves a card of a snapshot without the canonical capability open over a stale answered Turn', () => {
    expect(applySnapshotToStores('room-1', cardSnapshot(2, 1), new Map())).toBe(true)
    expect(turn()).toMatchObject({ hitlInteractions: [{ requests: [{ status: 'responded' }, { status: 'requested' }] }] })
    useMessageStore.getState().clearRoom()
    const legacy = {
      room_seq: 20, messages: [], tasks: [], streaming: {},
      hitl: { requests: cardSnapshot(2, 0).hitl.requests, resolved: [] },
    }
    const index = new Map<string, string>()

    expect(applySnapshotToStores('room-1', legacy, index)).toBe(true)

    expect(composer().pendingHitls.map((hitl) => hitl.isAnswered)).toEqual([false, false])
    expect(index.size).toBe(2)
  })

  it.each([
    ['one question', 1, 1],
    ['two questions, the second answered live', 2, 1],
  ])('continues the turn at the next events without a reload: %s', async (_name, count, answered) => {
    const requestSnapshot = vi.fn()
    const snapshot = cardSnapshot(count, answered)
    const dispatch = createSSEDispatcher({
      conversationId: 'room-1',
      lifecycle: createProcessingLifecycle(() => {}),
      getAgentName: vi.fn().mockResolvedValue('Agent'),
      getAgentSource: vi.fn(),
      hitlRequestIndex: { current: new Map<string, string>() },
      setCancelling: vi.fn(),
      requestSnapshotRef: { current: requestSnapshot },
    })
    let seq = snapshot.room_seq
    await dispatch(frame('connected', { connection_id: 'connection-1' }, seq))
    await dispatch(frame('snapshot', snapshot))
    for (let question = answered; question < count; question++) {
      await dispatch(frame('hitl_response', {
        request_id: `q${question + 1}`, message_id: MESSAGE, source: 'supervisor', status: 'responded',
        interaction_id: 'interaction-1', question_count: count, question_index: question,
        run_id: 'run-1', related_user_message_id: 'user-1', client_request_id: 'client-1',
      }, ++seq))
    }
    await dispatch(frame('run_event', {
      event_id: 'public:run-1:run_resumed:interaction-1', run_id: 'run-1', seq: 9, type: 'run_resumed',
      payload: {
        interaction_id: 'interaction-1',
        resolved_request_ids: Array.from({ length: count }, (_, index) => `q${index + 1}`),
        resumed_at: '2030-01-01T00:00:05Z',
      },
      correlation_id: 'client-1',
    }, ++seq))

    expect(requestSnapshot).not.toHaveBeenCalled()
    expect(turn()).toMatchObject({
      state: 'active', activeInteractionId: undefined, clientRequestId: 'client-1',
      hitlInteractions: [{ state: 'resumed' }],
    })
    expect(composer().mode).toBe('normal')
  })

  it.each([
    ['a question missing from the card', (snapshot: ReturnType<typeof cardSnapshot>) => {
      snapshot.turns[0].hitl_interactions[0].requests.pop()
    }],
    ['a missing request', (snapshot: ReturnType<typeof cardSnapshot>) => {
      snapshot.hitl.requests.shift()
    }],
    ['a request of another client_request_id', (snapshot: ReturnType<typeof cardSnapshot>) => {
      snapshot.hitl.requests[0].client_request_id = 'client-2'
    }],
    ['no active card', (snapshot: ReturnType<typeof cardSnapshot>) => {
      snapshot.turns[0].hitl_interactions = []
    }],
  ])('still refuses an answered card with %s', (_name, damage) => {
    for (const answered of [1, 2]) {
      const snapshot = cardSnapshot(2, answered)
      damage(snapshot)
      expect(applySnapshotToStores('room-1', snapshot, new Map())).toBe(false)
    }
    expect(turn()).toBeUndefined()
  })
})

// Captured from hydration before rule H.
const TODAYS_ANSWERED_CARD = {
  id: 'hitl-question:orchestrator%3Arun-1%3Ainv_agent_0001:interaction-1:q1',
  conversationId: 'room-1',
  messageType: 'agent',
  content: 'Which island?',
  senderName: 'Travel Agent',
  timestamp: '2030-01-01T00:00:00.000Z',
  taskStatus: 'input-required',
  taskError: null,
  relatedMessageId: 'user-1',
  hitlRequestId: 'q1',
  hitlMessageId: 'orchestrator:run-1:inv_agent_0001',
  hitlSource: 'agent',
  hitlPrompt: 'Which island?',
  hitlPromptType: 'text',
  hitlChoices: null,
  hitlPresentation: { allowOther: false },
  hitlResolved: true,
  hitlInteractionId: 'interaction-1',
  hitlInteractionStatus: 'open',
  hitlApplicationStatus: 'open',
  hitlGroupId: 'interaction-1',
  hitlGroupTotal: 1,
  hitlGroupIndex: 0,
  hitlUserAnswer: '',
  clientRequestId: 'client-1',
  source: 'sse',
  createdAt: 1893456000000,
  isEphemeral: false,
}
