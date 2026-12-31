import { beforeEach, describe, expect, it } from 'vitest'
import { validateCanonicalRunEventData, validateCanonicalSnapshotTurns } from './contract'
import { foldCanonicalEvent, snapshotTurnToProjection, validateProjectionClosure, type TurnProjectionMap } from './fold'
import type {
  CanonicalRunEventData,
  RoomSnapshotActivityItem,
  RoomSnapshotTurn,
} from './types'
import { useTurnPresentationStore } from '@/stores/turn-presentation-store'
import { selectCanonicalComposerAuthority, useTurnStore } from '@/stores/turn-store'

const TS = '2030-01-01T00:00:00.000Z'

function runEvent(
  roomSeq: number,
  type: CanonicalRunEventData['type'],
  payload: Record<string, unknown>,
): CanonicalRunEventData {
  return {
    room_seq: roomSeq,
    event_id: `event-${roomSeq}`,
    run_id: 'run-1',
    seq: roomSeq,
    type,
    payload,
    correlation_id: 'client-1',
  } as CanonicalRunEventData
}

function apply(turns: TurnProjectionMap, data: CanonicalRunEventData): TurnProjectionMap {
  const result = foldCanonicalEvent(turns, 'room-1', { kind: 'run_event', data })
  expect(result.ok).toBe(true)
  return result.ok ? result.turns : turns
}

function finalReadyProjection(): TurnProjectionMap {
  let turns: TurnProjectionMap = {}
  turns = apply(turns, runEvent(1, 'run_started', {
    hybro_turn_id: 'run-1', user_message_id: 'user-1', started_at: TS, mode: 'fast',
  }))
  turns = apply(turns, runEvent(2, 'turn_start', { internal_turn_id: 'turn-1', attempt: 1 }))
  turns = apply(turns, runEvent(3, 'message_start', {
    internal_turn_id: 'turn-1', message_id: 'assistant-1', role: 'assistant',
  }))
  turns = apply(turns, runEvent(4, 'message_update', {
    internal_turn_id: 'turn-1',
    message_id: 'assistant-1',
    assistant_message_event: {
      type: 'text_delta', content_index: 0, delta_index: 0,
      start_offset: 0, end_offset: 4, delta: 'done',
    },
  }))
  turns = apply(turns, runEvent(5, 'message_end', {
    internal_turn_id: 'turn-1', message_id: 'assistant-1',
    stop_reason: 'stop', disposition: 'final', text: 'done',
  }))
  turns = apply(turns, runEvent(6, 'turn_end', {
    internal_turn_id: 'turn-1', message_id: 'assistant-1', tool_call_ids: [], status: 'completed',
  }))
  return turns
}

describe('canonical Turn contract and fold', () => {
  it('runtime-validates closed known subtypes and rejects unknown nested/private fields', () => {
    const valid = runEvent(1, 'message_update', {
      internal_turn_id: 'turn-1',
      message_id: 'assistant-1',
      assistant_message_event: {
        type: 'text_delta', content_index: 0, delta_index: 0,
        start_offset: 0, end_offset: 1, delta: '好',
      },
    })
    expect(validateCanonicalRunEventData({
      ...valid,
      delivery_id: 'delivery-1',
      trace_id: 'trace-1',
    })).toMatchObject({ canonical: true, valid: true })

    expect(validateCanonicalRunEventData({
      ...valid,
      payload: {
        ...valid.payload,
        assistant_message_event: {
          ...((valid.payload as unknown) as { assistant_message_event: Record<string, unknown> }).assistant_message_event,
          thinking: 'private',
        },
      },
    })).toMatchObject({ canonical: true, valid: false })
    expect(validateCanonicalRunEventData({ ...valid, room_seq: undefined })).toMatchObject({ canonical: true, valid: false })
  })

  it('assembles offsets once and atomically moves commentary into Trace', () => {
    let turns: TurnProjectionMap = {}
    turns = apply(turns, runEvent(1, 'run_started', {
      hybro_turn_id: 'run-1', user_message_id: 'user-1', started_at: TS, mode: 'supervisor',
    }))
    turns = apply(turns, runEvent(2, 'turn_start', { internal_turn_id: 'turn-1', attempt: 1 }))
    turns = apply(turns, runEvent(3, 'message_start', {
      internal_turn_id: 'turn-1', message_id: 'assistant-1', role: 'assistant',
    }))
    const delta = runEvent(4, 'message_update', {
      internal_turn_id: 'turn-1', message_id: 'assistant-1',
      assistant_message_event: {
        type: 'text_delta', content_index: 0, delta_index: 0,
        start_offset: 0, end_offset: 13, delta: 'Checking now.',
      },
    })
    turns = apply(turns, delta)
    turns = apply(turns, delta)
    expect(turns['run-1'].currentAssistant?.text).toBe('Checking now.')

    turns = apply(turns, runEvent(5, 'message_end', {
      internal_turn_id: 'turn-1', message_id: 'assistant-1',
      stop_reason: 'tool_use', disposition: 'commentary', text: 'Checking now.',
    }))
    expect(turns['run-1'].currentAssistant).toBeUndefined()
    expect(turns['run-1'].finalAnswer).toBeUndefined()
    expect(turns['run-1'].activity[0]).toMatchObject({ kind: 'assistant', text: 'Checking now.', order: 5 })
  })

  it('rejects message_end text that contradicts already assembled durable deltas', () => {
    let turns: TurnProjectionMap = {}
    turns = apply(turns, runEvent(1, 'run_started', {
      hybro_turn_id: 'run-1', user_message_id: 'user-1', started_at: TS, mode: 'fast',
    }))
    turns = apply(turns, runEvent(2, 'turn_start', { internal_turn_id: 'turn-1', attempt: 1 }))
    turns = apply(turns, runEvent(3, 'message_start', {
      internal_turn_id: 'turn-1', message_id: 'assistant-1', role: 'assistant',
    }))
    turns = apply(turns, runEvent(4, 'message_update', {
      internal_turn_id: 'turn-1', message_id: 'assistant-1',
      assistant_message_event: {
        type: 'text_delta', content_index: 0, delta_index: 0,
        start_offset: 0, end_offset: 12, delta: 'durable text',
      },
    }))

    const result = foldCanonicalEvent(turns, 'room-1', {
      kind: 'run_event',
      data: runEvent(5, 'message_end', {
        internal_turn_id: 'turn-1', message_id: 'assistant-1',
        stop_reason: 'stop', disposition: 'final', text: 'short',
      }),
    })
    expect(result.ok).toBe(false)
    expect(result.turns['run-1'].currentAssistant?.text).toBe('durable text')
  })

  it('keeps repeated same-Agent Tool calls distinct and updates each opaque identity in place', () => {
    let turns: TurnProjectionMap = {}
    turns = apply(turns, runEvent(1, 'run_started', {
      hybro_turn_id: 'run-1', user_message_id: 'user-1', started_at: TS, mode: 'direct',
    }))
    turns = apply(turns, runEvent(2, 'turn_start', { internal_turn_id: 'turn-1', attempt: 1 }))
    for (const [index, id] of ['inv_weather_0001', 'inv_weather_0002'].entries()) {
      turns = apply(turns, runEvent(3 + index, 'tool_execution_start', {
        internal_turn_id: 'turn-1', tool_call_id: id, tool_name: 'Weather Agent', input: {},
      }))
    }
    turns = apply(turns, runEvent(5, 'tool_execution_update', {
      internal_turn_id: 'turn-1', tool_call_id: 'inv_weather_0001', tool_name: 'Weather Agent',
      update_index: 2, status: 'running', partial_result: 'halfway',
    }))
    turns = apply(turns, runEvent(6, 'tool_execution_update', {
      internal_turn_id: 'turn-1', tool_call_id: 'inv_weather_0001', tool_name: 'Weather Agent',
      update_index: 1, status: 'running', partial_result: 'old',
    }))
    const tools = turns['run-1'].activity.filter((item) => item.kind === 'tool')
    expect(tools).toHaveLength(2)
    expect(tools[0]).toMatchObject({ toolCallId: 'inv_weather_0001', partialResult: 'halfway', updateIndex: 2 })
    expect(tools[1]).toMatchObject({ toolCallId: 'inv_weather_0002' })
  })

  it('accepts a turn_end naming exactly the turn tools in any order', () => {
    const toolTurn = (turnEndIds: string[]) => {
      let turns: TurnProjectionMap = {}
      turns = apply(turns, runEvent(1, 'run_started', {
        hybro_turn_id: 'run-1', user_message_id: 'user-1', started_at: TS, mode: 'fast',
      }))
      turns = apply(turns, runEvent(2, 'turn_start', { internal_turn_id: 'turn-1', attempt: 1 }))
      turns = apply(turns, runEvent(3, 'message_start', {
        internal_turn_id: 'turn-1', message_id: 'assistant-1', role: 'assistant',
      }))
      turns = apply(turns, runEvent(4, 'message_end', {
        internal_turn_id: 'turn-1', message_id: 'assistant-1',
        stop_reason: 'tool_use', disposition: 'commentary', text: '',
      }))
      // A call asked about in a later pass starts after a later sibling.
      const startOrder = ['inv_tool_b_0001', 'inv_tool_a_0001']
      for (const [index, id] of startOrder.entries()) {
        turns = apply(turns, runEvent(5 + index, 'tool_execution_start', {
          internal_turn_id: 'turn-1', tool_call_id: id, tool_name: 'Weather Agent', input: {},
        }))
      }
      for (const [index, id] of startOrder.entries()) {
        turns = apply(turns, runEvent(7 + index, 'tool_execution_end', {
          internal_turn_id: 'turn-1', tool_call_id: id, tool_name: 'Weather Agent',
          outcome: 'completed', result: 'ok', is_error: false, duration_ms: 1,
        }))
      }
      return foldCanonicalEvent(turns, 'room-1', {
        kind: 'run_event',
        data: runEvent(9, 'turn_end', {
          internal_turn_id: 'turn-1', message_id: 'assistant-1',
          tool_call_ids: turnEndIds, status: 'completed',
        }),
      })
    }

    const inCallOrder = toolTurn(['inv_tool_a_0001', 'inv_tool_b_0001'])
    expect(inCallOrder.ok).toBe(true)
    const tools = inCallOrder.turns['run-1'].activity.filter((item) => item.kind === 'tool')
    expect(tools.map((tool) => tool.toolCallId)).toEqual(['inv_tool_b_0001', 'inv_tool_a_0001'])
    expect(toolTurn(['inv_tool_a_0001']).ok).toBe(false)
    expect(toolTurn(['inv_tool_a_0001', 'inv_tool_c_0001']).ok).toBe(false)
    expect(toolTurn(['inv_tool_a_0001', 'inv_tool_b_0001', 'inv_tool_c_0001']).ok).toBe(false)
  })

  it('owns HITL only by the exact Turn root and complete request set', () => {
    let turns: TurnProjectionMap = {}
    turns = apply(turns, runEvent(1, 'run_started', {
      hybro_turn_id: 'run-1', user_message_id: 'user-1', started_at: TS, mode: 'fast',
    }))
    let result = foldCanonicalEvent(turns, 'room-1', {
      kind: 'hitl_request',
      data: {
        room_seq: 2, run_id: 'run-1', request_id: 'request-1', message_id: 'hitl-message-1',
        interaction_id: 'interaction-1', related_user_message_id: 'other-user',
        client_request_id: 'client-1', question_index: 0, question_count: 1,
        prompt: 'Continue?', prompt_type: 'confirmation', source: 'supervisor',
      },
    })
    expect(result.ok).toBe(false)
    expect(result.turns['run-1'].hitlInteractions).toEqual([])

    result = foldCanonicalEvent(turns, 'room-1', {
      kind: 'hitl_request',
      data: {
        room_seq: 3, run_id: 'run-1', request_id: 'request-1', message_id: 'hitl-message-1',
        interaction_id: 'interaction-1', related_user_message_id: 'user-1',
        client_request_id: 'client-1', question_index: 0, question_count: 1,
        prompt: 'Continue?', prompt_type: 'confirmation', source: 'supervisor',
      },
    })
    expect(result.ok).toBe(true)
    if (result.ok) turns = result.turns
    turns = apply(turns, runEvent(4, 'run_waiting_input', {
      interaction_id: 'interaction-1', request_ids: ['request-1'], requested_at: TS,
    }))
    expect(turns['run-1']).toMatchObject({ state: 'awaiting_input', activeInteractionId: 'interaction-1' })
  })

  it('commits only the exact final identity and rejects premature settlement without terminalizing children', () => {
    let turns = finalReadyProjection()
    let result = foldCanonicalEvent(turns, 'room-1', {
      kind: 'agent_response',
      data: {
        message_id: 'assistant-1', agent_id: 'specialist', content: 'wrong',
        client_request_id: 'different', related_message_id: 'user-1',
      },
    })
    expect(result.ok).toBe(true)
    if (result.ok) turns = result.turns
    expect(turns['run-1'].finalCommitted).toBe(false)

    result = foldCanonicalEvent(turns, 'room-1', {
      kind: 'run_event',
      data: runEvent(7, 'run_settled', {
        status: 'completed', started_at: TS, settled_at: '2030-01-01T00:00:01.000Z',
        duration_ms: 1000, final_message_id: 'assistant-1',
      }),
    })
    expect(result.ok).toBe(false)
    expect(result.turns['run-1'].state).toBe('active')

    result = foldCanonicalEvent(turns, 'room-1', {
      kind: 'agent_response',
      data: {
        message_id: 'assistant-1', agent_id: 'system:hybro', content: 'durable done',
        client_request_id: 'client-1', related_message_id: 'user-1',
      },
    })
    expect(result.ok).toBe(true)
    if (result.ok) turns = result.turns
    turns = apply(turns, runEvent(8, 'run_settled', {
      status: 'completed', started_at: TS, settled_at: '2030-01-01T00:00:01.000Z',
      duration_ms: 1000, final_message_id: 'assistant-1',
    }))
    expect(turns['run-1']).toMatchObject({ state: 'completed', finalCommitted: true, durationMs: 1000 })
    expect(turns['run-1'].finalAnswer?.text).toBe('durable done')

    const contradictory = foldCanonicalEvent(turns, 'room-1', {
      kind: 'agent_response',
      data: {
        message_id: 'assistant-1', agent_id: 'system:hybro', content: 'replaced',
        client_request_id: 'client-1', related_message_id: 'user-1',
      },
    })
    expect(contradictory.ok).toBe(false)
    expect(contradictory.turns['run-1'].finalAnswer?.text).toBe('durable done')
  })

  it('seals a final Assistant against successor turns and requires final ownership at settlement', () => {
    let turns = finalReadyProjection()
    let result = foldCanonicalEvent(turns, 'room-1', {
      kind: 'run_event',
      data: runEvent(7, 'turn_start', { internal_turn_id: 'turn-2', attempt: 1 }),
    })
    expect(result.ok).toBe(false)

    result = foldCanonicalEvent(turns, 'room-1', {
      kind: 'agent_response',
      data: {
        message_id: 'assistant-1', agent_id: 'system:hybro', content: 'done',
        client_request_id: 'client-1', related_message_id: 'user-1',
      },
    })
    expect(result.ok).toBe(true)
    if (result.ok) turns = result.turns
    const adversarial = {
      ...turns['run-1'],
      internalTurns: [
        ...turns['run-1'].internalTurns,
        {
          internalTurnId: 'turn-2', attempt: 2, messageIds: ['assistant-2'],
          toolCallIds: [], status: 'completed' as const,
        },
      ],
    }
    result = foldCanonicalEvent({ 'run-1': adversarial }, 'room-1', {
      kind: 'run_event',
      data: runEvent(8, 'run_settled', {
        status: 'completed', started_at: TS, settled_at: '2030-01-01T00:00:01.000Z',
        duration_ms: 1000, final_message_id: 'assistant-1',
      }),
    })
    expect(result.ok).toBe(false)
  })

  it('rejects state-contradictory snapshot terminal metadata', () => {
    const base: RoomSnapshotTurn = {
      hybro_turn_id: 'run-1', run_id: 'run-1', user_message_id: 'user-1', client_request_id: 'client-1',
      state: 'active', started_at: TS, settled_at: null, duration_ms: null,
      terminal_code: null, terminal_summary: null, internal_turns: [], activity: [],
      current_assistant: null, final_answer: null, final_committed: false,
      hitl_interactions: [], active_interaction_id: null, agent_call_message_ids: [],
    }
    const validates = (turn: RoomSnapshotTurn) => validateCanonicalSnapshotTurns({
      turn_lifecycle_schema: 1, turns: [turn],
    })
    expect(validates(base)).not.toBeNull()
    expect(validates({ ...base, settled_at: TS })).toBeNull()
    expect(validates({ ...base, state: 'awaiting_input', terminal_code: 'policy' })).toBeNull()
    expect(validates({
      ...base, state: 'failed', settled_at: TS, duration_ms: 0,
      terminal_code: 'not-allowlisted', terminal_summary: 'Failed.',
    })).toBeNull()
    expect(validates({
      ...base, state: 'canceled', settled_at: TS, duration_ms: 0,
      terminal_code: 'user_requested', terminal_summary: 'raw reason',
    })).toBeNull()
    expect(validates({
      ...base, state: 'completed', settled_at: TS, duration_ms: 0,
      final_committed: false,
    })).toBeNull()
    expect(validates({
      ...base, state: 'canceled', settled_at: TS, duration_ms: 0,
      terminal_code: 'owner_refused', terminal_summary: null,
    })).not.toBeNull()
    expect(validates({
      ...base, state: 'failed', settled_at: '2029-12-31T23:59:59.000Z', duration_ms: 0,
      terminal_code: 'internal_error', terminal_summary: 'Failed.',
    })).toBeNull()
  })

  it('rejects orphan snapshot activity and invalid Assistant aggregate ownership', () => {
    const base: RoomSnapshotTurn = {
      hybro_turn_id: 'run-1', run_id: 'run-1', user_message_id: 'user-1', client_request_id: 'client-1',
      state: 'active', started_at: TS, settled_at: null, duration_ms: null,
      terminal_code: null, terminal_summary: null,
      internal_turns: [{
        internal_turn_id: 'turn-1', attempt: 1, message_ids: ['assistant-1'],
        tool_call_ids: ['inv_weather_0001'], status: 'active',
      }],
      activity: [], current_assistant: null, final_answer: null, final_committed: false,
      hitl_interactions: [], active_interaction_id: null, agent_call_message_ids: [],
    }
    const validates = (turn: RoomSnapshotTurn) => validateCanonicalSnapshotTurns({
      turn_lifecycle_schema: 1, turns: [turn],
    })
    expect(validates({
      ...base,
      current_assistant: {
        message_id: 'assistant-1', internal_turn_id: 'turn-1', text: 'live', status: 'streaming', order: 1,
      },
    })).not.toBeNull()
    expect(validates({
      ...base,
      current_assistant: {
        message_id: 'assistant-1', internal_turn_id: 'turn-1', text: 'done', status: 'completed', order: 1,
      },
    })).toBeNull()
    expect(validates({
      ...base,
      final_answer: {
        message_id: 'assistant-1', internal_turn_id: 'turn-1', text: 'live', status: 'streaming', order: 1,
      },
    })).toBeNull()
    expect(validates({
      ...base,
      final_answer: {
        message_id: 'assistant-1', internal_turn_id: 'turn-1', text: 'done', status: 'completed', order: 1,
      },
    })).not.toBeNull()

    const orphanActivity: RoomSnapshotActivityItem[] = [
      {
        kind: 'assistant', message_id: 'assistant-1', internal_turn_id: 'missing-turn',
        text: 'commentary', status: 'completed', order: 2,
      },
      {
        kind: 'retry', id: 'retry-1', internal_turn_id: 'missing-turn',
        attempt: 2, delay_ms: 0, error_class: 'context_overflow', order: 3,
      },
      {
        kind: 'tool', id: 'inv_weather_0001', internal_turn_id: 'missing-turn',
        tool_call_id: 'inv_weather_0001', label: 'Weather Agent', input: {},
        partial_result: '', result: null, is_error: null, duration_ms: null,
        status: 'running', update_index: 0, order: 4,
      },
    ]
    for (const activity of orphanActivity) {
      expect(validates({ ...base, activity: [activity] })).toBeNull()
    }
    expect(validates({
      ...base,
      current_assistant: {
        message_id: 'assistant-1', internal_turn_id: 'missing-turn', text: 'live', status: 'streaming', order: 1,
      },
    })).toBeNull()
    expect(validates({
      ...base,
      final_answer: {
        message_id: 'missing-message', internal_turn_id: 'turn-1', text: 'done', status: 'completed', order: 1,
      },
    })).toBeNull()
  })

  it('rejects snapshot Tool rows that contradict the live terminal contract', () => {
    const base: RoomSnapshotTurn = {
      hybro_turn_id: 'run-1', run_id: 'run-1', user_message_id: 'user-1', client_request_id: 'client-1',
      state: 'active', started_at: TS, settled_at: null, duration_ms: null,
      terminal_code: null, terminal_summary: null,
      internal_turns: [{
        internal_turn_id: 'turn-1', attempt: 1, message_ids: [],
        tool_call_ids: ['inv_weather_0001'], status: 'active',
      }],
      activity: [{
        kind: 'tool', id: 'inv_weather_0001', internal_turn_id: 'turn-1',
        tool_call_id: 'inv_weather_0001', label: 'Weather Agent', input: {},
        partial_result: '', result: 'Sunny', is_error: false, duration_ms: 10,
        status: 'completed', update_index: 0, order: 1,
      }],
      current_assistant: null, final_answer: null, final_committed: false,
      hitl_interactions: [], active_interaction_id: null, agent_call_message_ids: [],
    }
    const validates = (turn: RoomSnapshotTurn) => validateCanonicalSnapshotTurns({
      turn_lifecycle_schema: 1, turns: [turn],
    })
    expect(validates(base)).not.toBeNull()
    const tool = base.activity[0] as Extract<RoomSnapshotActivityItem, { kind: 'tool' }>
    expect(validates({ ...base, activity: [{ ...tool, is_error: true }] })).toBeNull()
    expect(validates({ ...base, activity: [{ ...tool, status: 'failed', is_error: false }] })).toBeNull()
    expect(validates({ ...base, activity: [{ ...tool, status: 'canceled', result: 'not empty' }] })).toBeNull()
    expect(validates({
      ...base,
      activity: [{ ...tool, failure_reason: 'private_exception' } as never],
    })).toBeNull()
    expect(validates({ ...base, activity: [{ ...tool, duration_ms: -1 }] })).toBeNull()
    expect(validates({ ...base, activity: [{ ...tool, label: 'x'.repeat(161) }] })).toBeNull()
    expect(validates({
      ...base,
      activity: [{ ...tool, status: 'running', result: null, is_error: null, duration_ms: 1 }],
    })).toBeNull()
  })

  it('maps canonical snapshots to the same visible projection and preserves presentation state on replacement', () => {
    const live = finalReadyProjection()['run-1']
    const snapshot: RoomSnapshotTurn = {
      hybro_turn_id: 'run-1', run_id: 'run-1', user_message_id: 'user-1', client_request_id: 'client-1',
      state: 'active', started_at: TS, settled_at: null, duration_ms: null,
      terminal_code: null, terminal_summary: null,
      internal_turns: [{
        internal_turn_id: 'turn-1', attempt: 1, message_ids: ['assistant-1'], tool_call_ids: [], status: 'completed',
      }],
      activity: [], current_assistant: null,
      final_answer: {
        message_id: 'assistant-1', internal_turn_id: 'turn-1', text: 'done', status: 'completed', order: 5,
      },
      final_committed: false, hitl_interactions: [], active_interaction_id: null, agent_call_message_ids: [],
    }
    const restored = snapshotTurnToProjection('room-1', snapshot)
    expect(restored.finalAnswer).toMatchObject({ messageId: live.finalAnswer?.messageId, text: live.finalAnswer?.text })
    expect(restored.internalTurns).toEqual(live.internalTurns)

    useTurnStore.getState().replaceSnapshot('room-1', [snapshot])
    useTurnPresentationStore.getState().setExpanded('run-1', false)
    useTurnStore.getState().replaceSnapshot('room-1', [{ ...snapshot, final_committed: false }])
    expect(useTurnPresentationStore.getState().turns['run-1']).toMatchObject({
      expanded: false, manualAction: 'collapsed',
    })
  })

  it('derives the canonical composer gate only from valid unsettled Turn state', () => {
    const active = finalReadyProjection()['run-1']
    expect(selectCanonicalComposerAuthority({ turns: { 'run-1': active }, order: ['run-1'] }))
      .toMatchObject({ normalComposerBlocked: true, processing: true })
    const completed = { ...active, state: 'completed' as const, finalCommitted: true }
    expect(selectCanonicalComposerAuthority({ turns: { 'run-1': completed }, order: ['run-1'] }))
      .toMatchObject({ normalComposerBlocked: false, processing: false })
  })
})

beforeEach(() => {
  useTurnStore.getState().clear()
  useTurnPresentationStore.getState().clear()
})

describe('canonical model_decision activity', () => {
  function decisionTurn(): TurnProjectionMap {
    let turns: TurnProjectionMap = {}
    turns = apply(turns, runEvent(1, 'run_started', {
      hybro_turn_id: 'run-1', user_message_id: 'user-1', started_at: TS, mode: 'fast',
    }))
    turns = apply(turns, runEvent(2, 'turn_start', { internal_turn_id: 'turn-1', attempt: 1 }))
    turns = apply(turns, runEvent(3, 'message_start', {
      internal_turn_id: 'turn-1', message_id: 'assistant-1', role: 'assistant',
    }))
    return turns
  }

  it('folds all five decision kinds into the active turn', () => {
    let turns = decisionTurn()
    turns = apply(turns, runEvent(4, 'model_decision', {
      internal_turn_id: 'turn-1', decision: 'interaction_received',
      agent_label: 'Agent A', question_summary: 'Which?',
    }))
    turns = apply(turns, runEvent(5, 'model_decision', {
      internal_turn_id: 'turn-1', decision: 'answered_from_context',
      agent_label: 'Agent A', question_summary: 'Which?',
      source_summary: 'from earlier messages and attachments',
    }))
    turns = apply(turns, runEvent(6, 'model_decision', {
      internal_turn_id: 'turn-1', decision: 'forwarded_to_user',
      agent_label: 'Agent A', question_summary: 'Which?',
    }))
    turns = apply(turns, runEvent(7, 'model_decision', {
      internal_turn_id: 'turn-1', decision: 'no_progress',
      agent_label: 'Agent A', question_summary: 'Which?',
      reason: 'auto_reply_limit_reached',
    }))
    turns = apply(turns, runEvent(8, 'model_decision', {
      internal_turn_id: 'turn-1', decision: 'degraded_to_user',
      agent_label: 'Agent A', question_summary: 'Which?',
      reason: 'decision_turn_inconclusive',
    }))
    const decisions = turns['run-1'].activity.filter((item) => item.kind === 'decision')
    expect(decisions.map((d) => d.decision)).toEqual([
      'interaction_received', 'answered_from_context', 'forwarded_to_user',
      'no_progress', 'degraded_to_user',
    ])
    expect(decisions[1]).toMatchObject({
      kind: 'decision', decision: 'answered_from_context', agentLabel: 'Agent A',
      sourceSummary: 'from earlier messages and attachments',
    })
    expect(decisions[2]).toMatchObject({ decision: 'forwarded_to_user', agentLabel: 'Agent A' })
    expect(decisions[3].reason).toBe('auto_reply_limit_reached')
  })

  it('deduplicates a decision by event id', () => {
    let turns = decisionTurn()
    const event = runEvent(4, 'model_decision', {
      internal_turn_id: 'turn-1', decision: 'interaction_received',
      agent_label: 'Agent A', question_summary: 'Which?',
    })
    turns = apply(turns, event)
    turns = apply(turns, event)
    expect(turns['run-1'].activity.filter((item) => item.kind === 'decision')).toHaveLength(1)
  })

  it('rejects a decision that does not belong to an active turn', () => {
    const turns = decisionTurn()
    const result = foldCanonicalEvent(turns, 'room-1', {
      kind: 'run_event',
      data: runEvent(4, 'model_decision', {
        internal_turn_id: 'missing-turn', decision: 'interaction_received', agent_label: 'Agent A',
      }),
    })
    expect(result.ok).toBe(false)
  })
})

describe('canonical model_decision contract validation', () => {
  it('accepts valid decision payloads and enforces context fields', () => {
    const base = {
      type: 'model_decision',
      payload: { internal_turn_id: 'turn-1', decision: 'interaction_received' },
    } as const
    expect(validateCanonicalRunEventData(runEvent(1, 'model_decision', base.payload))).toMatchObject({
      canonical: true, valid: true,
    })

    const answered = runEvent(1, 'model_decision', {
      internal_turn_id: 'turn-1', decision: 'answered_from_context',
      agent_label: 'Agent A', question_summary: 'Which?',
    })
    expect(validateCanonicalRunEventData(answered)).toMatchObject({ canonical: true, valid: true })

    // answered_from_context requires agent_label
    const missingLabel = runEvent(1, 'model_decision', {
      internal_turn_id: 'turn-1', decision: 'answered_from_context', question_summary: 'Which?',
    })
    expect(validateCanonicalRunEventData(missingLabel)).toMatchObject({ canonical: true, valid: false })

    // no_progress / degraded_to_user require a reason
    const missingReason = runEvent(1, 'model_decision', {
      internal_turn_id: 'turn-1', decision: 'no_progress', agent_label: 'Agent A',
    })
    expect(validateCanonicalRunEventData(missingReason)).toMatchObject({ canonical: true, valid: false })

    const noProgress = runEvent(1, 'model_decision', {
      internal_turn_id: 'turn-1', decision: 'no_progress', reason: 'auto_reply_limit_reached',
    })
    expect(validateCanonicalRunEventData(noProgress)).toMatchObject({ canonical: true, valid: true })
  })

  it('rejects unknown decision values', () => {
    const event = runEvent(1, 'model_decision', {
      internal_turn_id: 'turn-1', decision: 'not_a_real_decision',
    })
    expect(validateCanonicalRunEventData(event)).toMatchObject({ canonical: true, valid: false })
  })
})

describe('Agent error codes on failed tool executions', () => {
  function startedTool(): TurnProjectionMap {
    let turns: TurnProjectionMap = {}
    turns = apply(turns, runEvent(1, 'run_started', {
      hybro_turn_id: 'run-1', user_message_id: 'user-1', started_at: TS, mode: 'direct',
    }))
    turns = apply(turns, runEvent(2, 'turn_start', { internal_turn_id: 'turn-1', attempt: 1 }))
    return apply(turns, runEvent(3, 'tool_execution_start', {
      internal_turn_id: 'turn-1', tool_call_id: 'inv_weather_0001', tool_name: 'Weather Agent', input: {},
    }))
  }

  const failedEnd = (extra: Record<string, unknown>) => runEvent(4, 'tool_execution_end', {
    internal_turn_id: 'turn-1', tool_call_id: 'inv_weather_0001', tool_name: 'Weather Agent',
    outcome: 'failed', result: '', is_error: true, duration_ms: 3, failure_reason: 'execution', ...extra,
  })

  it('folds the code and message onto the failed tool item', () => {
    const turns = apply(startedTool(), failedEnd({
      error_code: 'llm_quota_exceeded', error_message: 'Quota exceeded',
    }))
    expect(turns['run-1'].activity.find((item) => item.kind === 'tool')).toMatchObject({
      status: 'failed', errorCode: 'llm_quota_exceeded', errorMessage: 'Quota exceeded',
    })
  })

  it('accepts null as absent and rejects error details outside a failure', () => {
    expect(validateCanonicalRunEventData(failedEnd({ error_code: null, error_message: null })))
      .toMatchObject({ valid: true })
    expect(validateCanonicalRunEventData(failedEnd({ error_code: 'bad code' })))
      .toMatchObject({ valid: false })
    expect(validateCanonicalRunEventData(runEvent(4, 'tool_execution_end', {
      internal_turn_id: 'turn-1', tool_call_id: 'inv_weather_0001', tool_name: 'Weather Agent',
      outcome: 'completed', result: 'ok', is_error: false, duration_ms: 3, error_code: 'x',
    }))).toMatchObject({ valid: false })
  })

  it('restores the code from a snapshot tool row', () => {
    const snapshot: RoomSnapshotTurn = {
      hybro_turn_id: 'run-1', run_id: 'run-1', user_message_id: 'user-1', client_request_id: 'client-1',
      state: 'active', started_at: TS, settled_at: null, duration_ms: null,
      terminal_code: null, terminal_summary: null,
      internal_turns: [{
        internal_turn_id: 'turn-1', attempt: 1, message_ids: [],
        tool_call_ids: ['inv_weather_0001'], status: 'active',
      }],
      activity: [{
        kind: 'tool', id: 'inv_weather_0001', internal_turn_id: 'turn-1',
        tool_call_id: 'inv_weather_0001', label: 'Weather Agent', input: {},
        partial_result: '', result: '', is_error: true, duration_ms: 10,
        status: 'failed', update_index: 0, order: 1, failure_reason: 'execution',
        error_code: 'llm_quota_exceeded', error_message: 'Quota exceeded',
      }],
      current_assistant: null, final_answer: null, final_committed: false,
      hitl_interactions: [], active_interaction_id: null, agent_call_message_ids: [],
    }
    expect(validateCanonicalSnapshotTurns({ turn_lifecycle_schema: 1, turns: [snapshot] })).not.toBeNull()
    expect(snapshotTurnToProjection('room-1', snapshot).activity[0]).toMatchObject({
      errorCode: 'llm_quota_exceeded', errorMessage: 'Quota exceeded',
    })
  })
})

describe('settlement of a call a check rule denied', () => {
  const canceled = (extra: Record<string, unknown>) => runEvent(9, 'run_settled', {
    status: 'canceled', started_at: TS, settled_at: TS, duration_ms: 0, ...extra,
  })

  it('accepts the rule id on a policy cancel only', () => {
    expect(validateCanonicalRunEventData(canceled({ cancellation_code: 'policy', rule_id: 'rule_1' })))
      .toMatchObject({ valid: true })
    expect(validateCanonicalRunEventData(canceled({ cancellation_code: 'policy' })))
      .toMatchObject({ valid: true })
    expect(validateCanonicalRunEventData(canceled({ cancellation_code: 'user_requested', rule_id: 'rule_1' })))
      .toMatchObject({ valid: false })
    expect(validateCanonicalRunEventData(canceled({ cancellation_code: 'policy', rule_id: '' })))
      .toMatchObject({ valid: false })
  })

  it('accepts a cancel the owner refused, without a rule id', () => {
    expect(validateCanonicalRunEventData(canceled({ cancellation_code: 'owner_refused' })))
      .toMatchObject({ valid: true })
    expect(validateCanonicalRunEventData(canceled({ cancellation_code: 'owner_refused', rule_id: 'rule_1' })))
      .toMatchObject({ valid: false })
  })
})

describe('a late event for a settled Turn', () => {
  const started = (runId = 'run-1') => ({
    ...runEvent(1, 'run_started', {
      hybro_turn_id: runId, user_message_id: 'user-1', started_at: TS, mode: 'fast',
    }),
    run_id: runId,
  }) as CanonicalRunEventData
  const settled = (roomSeq: number, status = 'canceled', runId = 'run-1') => ({
    ...runEvent(roomSeq, 'run_settled', {
      status, started_at: TS, settled_at: TS, duration_ms: 0,
      ...(status === 'canceled'
        ? { cancellation_code: 'user_requested' }
        : { failure_code: 'tool_failure', error_summary: 'failed' }),
    }),
    run_id: runId,
  }) as CanonicalRunEventData
  const turnStart = (roomSeq: number) => runEvent(roomSeq, 'turn_start', {
    internal_turn_id: 'turn-1', attempt: 1,
  })
  const settledTurns = () => apply(apply({}, started()), settled(2))
  const hitl = (roomSeq: number) => ({
    room_seq: roomSeq, run_id: 'run-1', request_id: `request-${roomSeq}`,
    message_id: 'hitl-message-1', interaction_id: 'interaction-1',
    related_user_message_id: 'user-1', client_request_id: 'client-1',
    question_index: 0, question_count: 1,
  })
  const hitlRequest = (roomSeq: number, clientRequestId = 'client-1') => ({
    kind: 'hitl_request' as const,
    data: {
      ...hitl(roomSeq), client_request_id: clientRequestId,
      prompt: 'Continue?', prompt_type: 'confirmation' as const, source: 'supervisor' as const,
    },
  })

  it('ignores a run event of the settled Turn without a violation', () => {
    const turns = settledTurns()
    const result = foldCanonicalEvent(turns, 'room-1', { kind: 'run_event', data: turnStart(3) })
    expect(result).toEqual({ ok: true, turns, changed: false })
  })

  it('ignores a HITL request and response of the settled Turn', () => {
    const turns = settledTurns()
    expect(foldCanonicalEvent(turns, 'room-1', hitlRequest(3)))
      .toEqual({ ok: true, turns, changed: false })
    const response = foldCanonicalEvent(turns, 'room-1', {
      kind: 'hitl_response',
      data: { ...hitl(4), status: 'responded' },
    } as Parameters<typeof foldCanonicalEvent>[2])
    expect(response).toEqual({ ok: true, turns, changed: false })
  })

  it('still closes a request the settled Turn holds', () => {
    let turns = apply({}, started())
    const request = foldCanonicalEvent(turns, 'room-1', hitlRequest(2))
    expect(request.ok).toBe(true)
    if (request.ok) turns = request.turns
    turns = apply(turns, settled(3))
    const response = foldCanonicalEvent(turns, 'room-1', {
      kind: 'hitl_response',
      data: { ...hitl(2), status: 'canceled' },
    } as Parameters<typeof foldCanonicalEvent>[2])
    expect(response.ok).toBe(true)
    if (!response.ok) return
    const interaction = response.turns['run-1'].hitlInteractions[0]
    expect(interaction.state).toBe('canceled')
    expect(interaction.requests[0].status).toBe('canceled')
    expect(response.turns['run-1'].state).toBe('canceled')
  })

  // A questionnaire's rows are appended one at a time, and the Run can settle
  // between two of them.
  const question = (roomSeq: number, index: number, overrides: Record<string, unknown> = {}) => ({
    kind: 'hitl_request' as const,
    data: {
      ...hitl(roomSeq), request_id: `q-${index}`, question_index: index, question_count: 2,
      prompt: 'Which?', prompt_type: 'text' as const, source: 'agent' as const,
      ...overrides,
    },
  }) as Parameters<typeof foldCanonicalEvent>[2]
  const fold = (turns: TurnProjectionMap, event: Parameters<typeof foldCanonicalEvent>[2]) => {
    const result = foldCanonicalEvent(turns, 'room-1', event)
    expect(result.ok).toBe(true)
    return result.ok ? result.turns : turns
  }
  const splitTurns = () => apply(fold(apply({}, started()), question(2, 0)), settled(3))

  it('takes the missing question of a questionnaire the settled Turn holds', () => {
    const turns = fold(splitTurns(), question(4, 1))
    const turn = turns['run-1']
    expect(turn.hitlInteractions[0].requestIds).toEqual(['q-0', 'q-1'])
    expect(validateProjectionClosure(turn)).toBeNull()
  })

  it('closes a split questionnaire when its answers are canceled', () => {
    let turns = fold(splitTurns(), question(4, 1))
    for (const [roomSeq, index] of [[5, 0], [6, 1]]) {
      turns = fold(turns, {
        kind: 'hitl_response',
        data: { ...hitl(roomSeq), request_id: `q-${index}`, question_index: index, question_count: 2, status: 'canceled' },
      } as Parameters<typeof foldCanonicalEvent>[2])
    }
    const interaction = turns['run-1'].hitlInteractions[0]
    expect(interaction.state).toBe('canceled')
    expect(validateProjectionClosure(turns['run-1'])).toBeNull()
  })

  it.each([
    ['a new interaction', { interaction_id: 'interaction-2', request_id: 'q-9', question_index: 0 }],
    ['the same question again', { request_id: 'q-0', question_index: 0 }],
    ['another request for an index already asked', { request_id: 'q-0b', question_index: 0 }],
    ['a question count that does not match', { question_count: 3 }],
    ['a question index outside the questionnaire', { request_id: 'q-7', question_index: 7 }],
  ])('ignores a late question that does not complete the questionnaire: %s', (_name, overrides) => {
    const turns = splitTurns()
    expect(foldCanonicalEvent(turns, 'room-1', question(4, 1, overrides)))
      .toEqual({ ok: true, turns, changed: false })
  })

  it('ignores a late question past the end of a one-question questionnaire', () => {
    const turns = apply(fold(apply({}, started()), question(2, 0, { question_count: 1 })), settled(3))
    expect(foldCanonicalEvent(turns, 'room-1', question(4, 1, { question_count: 1 })))
      .toEqual({ ok: true, turns, changed: false })
  })

  it('ignores a late question of an interaction already closed', () => {
    const turns = fold(splitTurns(), {
      kind: 'hitl_response',
      data: { ...hitl(4), request_id: 'q-0', question_index: 0, question_count: 2, status: 'canceled' },
    } as Parameters<typeof foldCanonicalEvent>[2])
    expect(turns['run-1'].hitlInteractions[0].state).toBe('canceled')
    expect(foldCanonicalEvent(turns, 'room-1', question(5, 1)))
      .toEqual({ ok: true, turns, changed: false })
  })

  it('ignores a settlement of a Run whose run_started never arrived', () => {
    const turns = settledTurns()
    const result = foldCanonicalEvent(turns, 'room-1', {
      kind: 'run_event', data: settled(3, 'canceled', 'run-9'),
    })
    expect(result).toEqual({ ok: true, turns, changed: false })
  })

  it('records no violation in the store, so the page requests no snapshot', () => {
    const store = useTurnStore.getState()
    store.replaceSnapshot('room-late', [])
    for (const data of [started(), settled(2), turnStart(3)]) {
      expect(store.applyEvent('room-late', { kind: 'run_event', data }).ok).toBe(true)
    }
    const room = useTurnStore.getState().rooms['room-late']
    expect(room.turns['run-1'].state).toBe('canceled')
  })

  it('ignores a settlement with another status: the first end wins', () => {
    const turns = settledTurns()
    expect(foldCanonicalEvent(turns, 'room-1', { kind: 'run_event', data: settled(3, 'failed') }))
      .toEqual({ ok: true, turns, changed: false })
  })

  it('still rejects another correlation or an early event', () => {
    const turns = settledTurns()
    expect(foldCanonicalEvent(turns, 'room-1', {
      kind: 'run_event', data: { ...turnStart(3), correlation_id: 'other' },
    }).ok).toBe(false)
    expect(foldCanonicalEvent({}, 'room-1', { kind: 'run_event', data: turnStart(1) }).ok).toBe(false)
    expect(foldCanonicalEvent(turns, 'room-1', hitlRequest(3, 'other')).ok).toBe(false)
  })
})

describe('a non-success settlement after a completed internal Turn', () => {
  // A tool turn closes its internal Turn completed. When the Run then ends
  // with no further model turn (the deadline right after the tool batch),
  // the last internal Turn stays completed and run_settled is not.
  function completedToolTurn(): TurnProjectionMap {
    let turns: TurnProjectionMap = {}
    turns = apply(turns, runEvent(1, 'run_started', {
      hybro_turn_id: 'run-1', user_message_id: 'user-1', started_at: TS, mode: 'fast',
    }))
    turns = apply(turns, runEvent(2, 'turn_start', { internal_turn_id: 'turn-1', attempt: 1 }))
    turns = apply(turns, runEvent(3, 'message_start', {
      internal_turn_id: 'turn-1', message_id: 'assistant-1', role: 'assistant',
    }))
    turns = apply(turns, runEvent(4, 'message_end', {
      internal_turn_id: 'turn-1', message_id: 'assistant-1',
      stop_reason: 'tool_use', disposition: 'commentary', text: '',
    }))
    turns = apply(turns, runEvent(5, 'tool_execution_start', {
      internal_turn_id: 'turn-1', tool_call_id: 'inv_weather_0001', tool_name: 'Weather Agent', input: {},
    }))
    turns = apply(turns, runEvent(6, 'tool_execution_end', {
      internal_turn_id: 'turn-1', tool_call_id: 'inv_weather_0001', tool_name: 'Weather Agent',
      outcome: 'completed', result: 'ok', is_error: false, duration_ms: 1,
    }))
    turns = apply(turns, runEvent(7, 'turn_end', {
      internal_turn_id: 'turn-1', message_id: 'assistant-1',
      tool_call_ids: ['inv_weather_0001'], status: 'completed',
    }))
    return turns
  }

  const settlements = [
    {
      status: 'failed' as const,
      payload: { failure_code: 'budget_exhausted', error_summary: 'The run exhausted its execution budget.' },
      code: 'budget_exhausted',
    },
    {
      status: 'failed' as const,
      payload: {
        failure_code: 'provider_error',
        error_summary: 'No model provider is configured; open Settings, Model provider.',
      },
      code: 'provider_error',
    },
    {
      status: 'canceled' as const,
      payload: { cancellation_code: 'user_requested' },
      code: 'user_requested',
    },
  ]

  it.each(settlements)('folds a $status run_settled live', ({ status, payload, code }) => {
    const result = foldCanonicalEvent(completedToolTurn(), 'room-1', {
      kind: 'run_event',
      data: runEvent(8, 'run_settled', {
        status, started_at: TS, settled_at: TS, duration_ms: 0, ...payload,
      }),
    })
    expect(result.ok ? null : result.violation).toBeNull()
    const turn = result.turns['run-1']
    expect(turn.state).toBe(status)
    expect(turn.terminalCode).toBe(code)
    expect(turn.terminalSummary).toBe(
      status === 'failed' ? (payload as { error_summary: string }).error_summary : undefined,
    )
    expect(turn.internalTurns.map((item) => item.status)).toEqual(['completed'])
    expect(validateProjectionClosure(turn)).toBeNull()
  })

  it.each(settlements)('loads a $status snapshot Turn', ({ status, payload, code }) => {
    const snapshot: RoomSnapshotTurn = {
      hybro_turn_id: 'run-1', run_id: 'run-1', user_message_id: 'user-1', client_request_id: 'client-1',
      state: status, started_at: TS, settled_at: TS, duration_ms: 0,
      terminal_code: code,
      terminal_summary: status === 'failed' ? (payload as { error_summary: string }).error_summary : null,
      internal_turns: [{
        internal_turn_id: 'turn-1', attempt: 1, message_ids: ['assistant-1'],
        tool_call_ids: ['inv_weather_0001'], status: 'completed',
      }],
      activity: [{
        kind: 'tool', id: 'inv_weather_0001', internal_turn_id: 'turn-1',
        tool_call_id: 'inv_weather_0001', label: 'Weather Agent', input: {},
        partial_result: '', result: 'ok', is_error: false, duration_ms: 1,
        status: 'completed', update_index: 0, order: 1,
      }],
      current_assistant: null, final_answer: null, final_committed: false,
      hitl_interactions: [], active_interaction_id: null, agent_call_message_ids: [],
    }
    const validated = validateCanonicalSnapshotTurns({ turn_lifecycle_schema: 1, turns: [snapshot] })
    expect(validated).not.toBeNull()
    expect(useTurnStore.getState().replaceSnapshot('room-1', validated ?? [])).toEqual({ ok: true })
    expect(useTurnStore.getState().rooms['room-1'].turns['run-1'].state).toBe(status)
  })

  it('still refuses a non-success settlement while an internal Turn is open', () => {
    let turns = completedToolTurn()
    turns = apply(turns, runEvent(8, 'turn_start', { internal_turn_id: 'turn-2', attempt: 1 }))
    expect(foldCanonicalEvent(turns, 'room-1', {
      kind: 'run_event',
      data: runEvent(9, 'run_settled', {
        status: 'failed', started_at: TS, settled_at: TS, duration_ms: 0,
        failure_code: 'internal_error', error_summary: 'The run could not be completed.',
      }),
    }).ok).toBe(false)
  })
})

describe('a canceled or failed settlement of a Turn that still shows a question', () => {
  // The same rows as the backend fold tests: a Run parked on a shown Agent
  // question and then stopped writes no hitl_response for it, so the Turn's
  // active question pointer is still set when run_settled arrives.
  const CALL = 'inv_agent_0001'
  const target = { name: 'Travel Agent' }
  type FoldEvent = Parameters<typeof foldCanonicalEvent>[2]
  const run = (roomSeq: number, type: CanonicalRunEventData['type'], payload: Record<string, unknown>): FoldEvent => ({
    kind: 'run_event', data: runEvent(roomSeq, type, payload),
  })
  const runStarted = (roomSeq: number) => run(roomSeq, 'run_started', {
    hybro_turn_id: 'run-1', user_message_id: 'user-1', started_at: TS, mode: 'ultimate',
  })
  const turnStart = (roomSeq: number, internal = 'turn-1') => run(roomSeq, 'turn_start', {
    internal_turn_id: internal, attempt: 1,
  })
  const messageStart = (roomSeq: number, messageId: string, internal = 'turn-1') => run(roomSeq, 'message_start', {
    internal_turn_id: internal, message_id: messageId, role: 'assistant',
  })
  const messageEnd = (roomSeq: number, messageId: string, text: string, final = false, internal = 'turn-1') => run(roomSeq, 'message_end', {
    internal_turn_id: internal, message_id: messageId, text,
    stop_reason: final ? 'stop' : 'tool_use', disposition: final ? 'final' : 'commentary',
  })
  const toolStart = (roomSeq: number) => run(roomSeq, 'tool_execution_start', {
    internal_turn_id: 'turn-1', tool_call_id: CALL, tool_name: 'Travel Agent', input: {},
    execution_kind: 'agent', target, request_summary: '',
  })
  const toolSuspended = (roomSeq: number) => run(roomSeq, 'tool_execution_update', {
    internal_turn_id: 'turn-1', tool_call_id: CALL, tool_name: 'Travel Agent', update_index: 1,
    status: 'suspended', partial_result: '', execution_kind: 'agent', target,
  })
  const toolEnd = (roomSeq: number, outcome: 'canceled' | 'completed' = 'canceled') => run(roomSeq, 'tool_execution_end', {
    internal_turn_id: 'turn-1', tool_call_id: CALL, tool_name: 'Travel Agent', outcome,
    result: outcome === 'completed' ? 'Sunny' : '', is_error: false, duration_ms: 0,
    failure_reason: null, execution_kind: 'agent', target, detail_available: false,
  })
  const turnEnd = (
    roomSeq: number,
    status: 'aborted' | 'completed',
    messageId: string | null = null,
    calls: string[] = [CALL],
    internal = 'turn-1',
  ) => run(roomSeq, 'turn_end', {
    internal_turn_id: internal, message_id: messageId, tool_call_ids: calls, status,
  })
  const question = {
    run_id: 'run-1', request_id: 'q1', message_id: `orchestrator:run-1:${CALL}`,
    interaction_id: 'interaction-1', related_user_message_id: 'user-1',
    client_request_id: 'client-1', question_index: 0, question_count: 1,
    source: 'agent' as const,
  }
  const questionRequest = (roomSeq: number, number = 1, requestId = `q${number}`): FoldEvent => ({
    kind: 'hitl_request',
    data: {
      ...question, request_id: requestId, interaction_id: `interaction-${number}`, room_seq: roomSeq, prompt: 'Which island?', prompt_type: 'text',
      agent_label: 'Travel Agent',
    },
  } as FoldEvent)
  const questionResponse = (roomSeq: number, status = 'responded'): FoldEvent => ({
    kind: 'hitl_response', data: { ...question, room_seq: roomSeq, status },
  } as FoldEvent)
  const waitingInput = (roomSeq: number, number = 1) => run(roomSeq, 'run_waiting_input', {
    interaction_id: `interaction-${number}`, request_ids: [`q${number}`], requested_at: TS,
  })
  const resumed = (roomSeq: number) => run(roomSeq, 'run_resumed', {
    interaction_id: 'interaction-1', resolved_request_ids: ['q1'], resumed_at: TS,
  })
  const finalResponse = (roomSeq: number): FoldEvent => ({
    kind: 'agent_response',
    data: {
      room_seq: roomSeq, message_id: 'assistant-2', agent_id: 'orchestrator', content: 'Done',
      related_message_id: 'user-1', client_request_id: 'client-1',
    },
  } as FoldEvent)
  const settled = (roomSeq: number, status: 'canceled' | 'failed' | 'completed') => run(roomSeq, 'run_settled', {
    status, started_at: TS, settled_at: TS, duration_ms: 1000,
    ...(status === 'canceled' ? { cancellation_code: 'user_requested' } : {}),
    ...(status === 'failed' ? { failure_code: 'budget_exhausted', error_summary: 'The run used its budget.' } : {}),
    ...(status === 'completed' ? { final_message_id: 'assistant-2' } : {}),
  })
  // L: a Run parked on a shown Agent question, then stopped.
  const shownQuestionLog = (): FoldEvent[] => [
    runStarted(1), turnStart(2), toolStart(3), toolSuspended(4),
    questionRequest(5), waitingInput(6), toolEnd(7), turnEnd(8, 'aborted'),
  ]
  // P: L's rows 1-6 with a commentary message in t1.
  const shownQuestionPrefix = (): FoldEvent[] => [
    runStarted(1), turnStart(2), messageStart(3, 'assistant-1'),
    messageEnd(4, 'assistant-1', 'Asking the agent.'), toolStart(5), toolSuspended(6),
    questionRequest(7), waitingInput(8),
  ]
  const completedAfter = (prefix: FoldEvent[], answered: boolean): FoldEvent[] => {
    const rows = [...prefix]
    if (answered) rows.push(questionResponse(rows.length + 1), resumed(rows.length + 2))
    const seq = rows.length
    return [
      ...rows,
      toolEnd(seq + 1, 'completed'),
      turnEnd(seq + 2, 'completed', 'assistant-1'),
      turnStart(seq + 3, 'turn-2'),
      messageStart(seq + 4, 'assistant-2', 'turn-2'),
      messageEnd(seq + 5, 'assistant-2', 'Done', true, 'turn-2'),
      finalResponse(seq + 6),
      turnEnd(seq + 7, 'completed', 'assistant-2', [], 'turn-2'),
      settled(seq + 8, 'completed'),
    ]
  }
  const foldAll = (events: FoldEvent[]): TurnProjectionMap => events.reduce<TurnProjectionMap>((turns, event) => {
    const result = foldCanonicalEvent(turns, 'room-1', event)
    expect(result.ok, JSON.stringify(event)).toBe(true)
    return result.ok ? result.turns : turns
  }, {})

  it.each(['canceled', 'failed'] as const)('a %s settlement clears the active question', (status) => {
    const turns = foldAll([...shownQuestionLog(), settled(9, status)])
    const turn = turns['run-1']
    expect(turn.state).toBe(status)
    expect(turn.activeInteractionId).toBeUndefined()
    expect(turn.hitlInteractions[0].state).toBe('awaiting_input')
    expect(turn.hitlInteractions[0].requests[0].status).toBe('requested')
    expect(validateProjectionClosure(turn)).toBeNull()
  })

  it.each([
    ['answered', true],
    ['still shown', false],
  ])('a completed settlement with an active question is refused: %s', (_name, answered) => {
    const events = completedAfter(shownQuestionPrefix(), answered)
    const turns = foldAll(events.slice(0, -1))
    const result = foldCanonicalEvent(turns, 'room-1', events[events.length - 1])
    expect(result.ok).toBe(answered)
    if (answered) {
      expect(result.ok && result.turns['run-1'].state).toBe('completed')
    } else {
      expect(turns['run-1']).toMatchObject({ state: 'awaiting_input', activeInteractionId: 'interaction-1' })
    }
  })

  it.each([
    ['an open Assistant message', () => [
      ...shownQuestionLog().slice(0, -1),
      messageStart(8, 'assistant-9'),
      turnEnd(9, 'aborted', 'assistant-9'),
    ]],
    ['an active internal Turn', () => [...shownQuestionLog(), turnStart(9, 'turn-2')]],
  ])('another open child still refuses the settlement: %s', (_name, build) => {
    const events = build()
    const turns = foldAll(events)
    const result = foldCanonicalEvent(turns, 'room-1', settled(events.length + 1, 'canceled'))
    expect(result).toMatchObject({ ok: false, violation: 'run_settled arrived with open child lifecycle state' })
    expect(turns['run-1']).toMatchObject({ state: 'awaiting_input', activeInteractionId: 'interaction-1' })
  })
  it('another open child still refuses the settlement: a running Tool', () => {
    // The backend takes a Tool start on the closed t1 after its turn_end; the
    // live fold refuses it, so a running Tool outside an active internal Turn
    // is built on the projection directly to pin the Tool clause by itself.
    const turns = foldAll(shownQuestionLog())
    const lateStart = run(9, 'tool_execution_start', {
      internal_turn_id: 'turn-1', tool_call_id: 'inv_late_tool_0001',
      tool_name: 'surface_agent_questions', input: {}, execution_kind: 'tool', request_summary: '',
    })
    expect(foldCanonicalEvent(turns, 'room-1', lateStart)).toMatchObject({
      ok: false, violation: 'tool_execution_start references a closed internal Turn',
    })
    const turn = structuredClone(turns['run-1'])
    turn.internalTurns[0].toolCallIds.push('inv_late_tool_0001')
    turn.activity.push({
      kind: 'tool', id: 'inv_late_tool_0001', internalTurnId: 'turn-1',
      toolCallId: 'inv_late_tool_0001', label: 'surface_agent_questions', input: {},
      partialResult: '', updateIndex: 0, status: 'running', executionKind: 'tool',
      requestSummary: '', detailAvailable: false, order: 9,
    })
    expect(turn.internalTurns.every((item) => item.status !== 'active')).toBe(true)
    const running = { 'run-1': turn }

    const result = foldCanonicalEvent(running, 'room-1', settled(10, 'canceled'))

    expect(result).toMatchObject({ ok: false, violation: 'run_settled arrived with open child lifecycle state' })
    expect(running['run-1']).toMatchObject({ state: 'awaiting_input', activeInteractionId: 'interaction-1' })
  })

  // The same cases as backend/tests/test_snapshot_late_events.py ("The same
  // events read the same way as in the page's fold").
  describe("reads a question's events as the backend does", () => {
    const NON_ANSWERS = ['canceled', 'expired', 'error'] as const
    const STATUSES = ['responded', ...NON_ANSWERS] as const
    const shown = () => shownQuestionLog().slice(0, 6)

    it.each(NON_ANSWERS)('a question that ends %s makes the Turn active', (status) => {
      const turn = foldAll([...shown(), questionResponse(7, status)])['run-1']
      expect(turn.state).toBe('active')
      expect(turn.activeInteractionId).toBeUndefined()
      expect(turn.hitlInteractions[0].state).toBe(status)
      expect(validateProjectionClosure(turn)).toBeNull()
    })

    it.each(NON_ANSWERS)('a Turn settles after a question that ended %s', (status) => {
      const turn = foldAll([
        ...shown(), questionResponse(7, status), toolEnd(8), turnEnd(9, 'aborted'), settled(10, 'canceled'),
      ])['run-1']
      expect(turn.state).toBe('canceled')
    })

    it('a question after one that ended without an answer is awaited', () => {
      const turn = foldAll([
        ...shown(), questionResponse(7, 'canceled'), questionRequest(8, 2), waitingInput(9, 2),
      ])['run-1']
      expect(turn).toMatchObject({ state: 'awaiting_input', activeInteractionId: 'interaction-2' })
      expect(validateProjectionClosure(turn)).toBeNull()
    })

    it.each(NON_ANSWERS)('a card of two questions ends with the first that ends %s', (status) => {
      const part = (index: number) => ({ request_id: `q-${index}`, question_index: index, question_count: 2 })
      const request = (roomSeq: number, index: number) => ({
        kind: 'hitl_request',
        data: { ...question, ...part(index), room_seq: roomSeq, prompt: 'Which?', prompt_type: 'text' },
      } as FoldEvent)
      const response = (roomSeq: number, index: number) => ({
        kind: 'hitl_response', data: { ...question, ...part(index), room_seq: roomSeq, status },
      } as FoldEvent)
      const rows = [
        ...shown().slice(0, 4), request(5, 0), request(6, 1),
        run(7, 'run_waiting_input', { interaction_id: 'interaction-1', request_ids: ['q-0', 'q-1'], requested_at: TS }),
        response(8, 0),
      ]
      for (const [log, statuses] of [
        [rows, [status, 'requested']],
        [[...rows, response(9, 1)], [status, status]],
      ] as const) {
        const turn = foldAll([...log])['run-1']
        expect(turn.state).toBe('active')
        expect(turn.activeInteractionId).toBeUndefined()
        expect(turn.hitlInteractions[0].state).toBe(status)
        expect(turn.hitlInteractions[0].requests.map((item) => item.status)).toEqual(statuses)
        expect(validateProjectionClosure(turn)).toBeNull()
      }
    })

    it.each(STATUSES.flatMap((closed) => ['q1', 'q1-again'].map((requestId) => [requestId, closed] as const)))(
      'a request %s for a question already %s is ignored',
      (requestId, closed) => {
        const turns = foldAll([
          ...shown(), questionResponse(7, closed), ...(closed === 'responded' ? [resumed(8)] : []),
        ])
        expect(foldCanonicalEvent(turns, 'room-1', questionRequest(9, 1, requestId)))
          .toEqual({ ok: true, turns, changed: false })
      },
    )

    it.each(STATUSES.flatMap((first) => STATUSES.map((second) => [first, second] as const)))(
      'the first final status of a question wins: %s, then %s',
      (first, second) => {
        const turns = foldAll([...shown(), questionResponse(7, first)])
        expect(turns['run-1'].hitlInteractions[0].requests[0].status).toBe(first)
        expect(foldCanonicalEvent(turns, 'room-1', questionResponse(8, second)))
          .toEqual({ ok: true, turns, changed: false })
      },
    )

    it('an answered question resumes after a later other status', () => {
      const turn = foldAll([
        ...shown(), questionResponse(7, 'responded'), questionResponse(8, 'canceled'), resumed(9),
      ])['run-1']
      expect(turn.state).toBe('active')
      expect(turn.hitlInteractions[0].state).toBe('resumed')
    })

    it('a second question while one is active takes its place', () => {
      const turns = foldAll([...shown(), questionRequest(7, 2), waitingInput(8, 2)])
      const turn = turns['run-1']
      expect(turn).toMatchObject({ state: 'awaiting_input', activeInteractionId: 'interaction-2' })
      expect(turn.hitlInteractions.map((item) => item.state)).toEqual(['awaiting_input', 'awaiting_input'])
      expect(validateProjectionClosure(turn)).toBeNull()

      // The first question's end does not touch the one now awaited.
      const next = foldCanonicalEvent(turns, 'room-1', questionResponse(9, 'canceled'))
      expect(next.ok && next.turns['run-1']).toMatchObject({
        state: 'awaiting_input', activeInteractionId: 'interaction-2',
      })
    })
  })

  // The same cases as backend/tests/test_snapshot_late_events.py ("A Turn
  // whose recovery gave up"): the end at the recovery cap writes a failed
  // processing status and no run_settled, whatever is still open in the log.
  describe('a Turn whose recovery gave up', () => {
    const GAVE_UP_AT = '2030-01-01T00:12:00.000Z'
    const status = (
      roomSeq: number, value = 'failed', overrides: Record<string, unknown> = {}, timestamp = GAVE_UP_AT,
    ): FoldEvent => ({
      kind: 'processing_status',
      data: {
        room_seq: roomSeq, message_id: 'user-1', client_request_id: 'client-1',
        status: value, details: null, ...overrides,
      },
      timestamp,
    } as FoldEvent)
    const unstoredAnswer = () => [
      runStarted(1), turnStart(2), messageStart(3, 'assistant-1'), messageEnd(4, 'assistant-1', 'Done', true),
    ]

    it.each([
      ['only started', () => [runStarted(1)]],
      ['a running step', () => shownQuestionLog().slice(0, 3)],
      ['a suspended step', () => shownQuestionLog().slice(0, 4)],
      ['a shown question', () => shownQuestionLog().slice(0, 6)],
      ['one question of two', () => {
        const first = questionRequest(5)
        return [...shownQuestionLog().slice(0, 4), { ...first, data: { ...first.data, question_count: 2 } } as FoldEvent]
      }],
      ['an unfinished message', () => [
        runStarted(1), turnStart(2), messageStart(3, 'assistant-1'),
        run(4, 'message_update', {
          internal_turn_id: 'turn-1', message_id: 'assistant-1',
          assistant_message_event: {
            type: 'text_delta', content_index: 0, delta_index: 0, start_offset: 0, end_offset: 4, delta: 'Half',
          },
        }),
      ]],
      ['an answer that was not stored', unstoredAnswer],
    ] as Array<[string, () => FoldEvent[]]>)('the failed status ends a Turn that is still open: %s', (_name, log) => {
      const rows = log()
      const turn = foldAll([...rows, status(rows.length + 1)])['run-1']

      expect(turn).toMatchObject({
        state: 'failed', settledAt: GAVE_UP_AT, durationMs: 12 * 60 * 1000,
        terminalCode: 'internal_error', terminalSummary: 'The run could not be completed.',
      })
      expect(turn.activeInteractionId).toBeUndefined()
      expect(turn.currentAssistant).toBeUndefined()
      expect(turn.finalAnswer).toBeUndefined()
      expect(turn.internalTurns.map((item) => item.status)).toEqual(rows.length > 1 ? ['aborted'] : [])
      for (const item of turn.activity) {
        expect(item).toMatchObject({ kind: 'tool', status: 'canceled', result: '', isError: false, durationMs: 0 })
      }
      expect(validateProjectionClosure(turn)).toBeNull()
    })

    it.each([
      ['before the start', '2029-12-31T23:59:00.000Z'],
      ['empty', ''],
      ['unreadable', 'not a time'],
    ])('a failed status without a usable time ends the Turn at its start: %s', (_name, timestamp) => {
      const turn = foldAll([runStarted(1), status(2, 'failed', {}, timestamp)])['run-1']
      expect(turn).toMatchObject({ state: 'failed', settledAt: TS, durationMs: 0 })
    })

    it('a card of two questions is active only once both are logged', () => {
      const first = questionRequest(5)
      const turns = foldAll([
        ...shownQuestionLog().slice(0, 4),
        { ...first, data: { ...first.data, question_count: 2 } } as FoldEvent,
      ])
      expect(turns['run-1'].activeInteractionId).toBeUndefined()
      expect(validateProjectionClosure(turns['run-1'])).toBeNull()
      expect(foldCanonicalEvent(turns, 'room-1', waitingInput(6)).ok).toBe(false)
    })

    it('a card that holds more questions than its count is refused', () => {
      const turn = foldAll([...shownQuestionLog().slice(0, 5), status(6)])['run-1']
      const [card] = turn.hitlInteractions
      card.requestIds.push('q2')
      card.requests.push({ ...card.requests[0], requestId: 'q2', questionIndex: 1 })
      expect(validateProjectionClosure(turn)).toBe('snapshot HITL question count does not match its questions')
    })

    it('the failed status keeps a stored answer', () => {
      const answer = {
        kind: 'agent_response',
        data: {
          room_seq: 5, message_id: 'assistant-1', agent_id: 'orchestrator', content: 'Done',
          related_message_id: 'user-1', client_request_id: 'client-1',
        },
      } as FoldEvent
      const turn = foldAll([...unstoredAnswer(), answer, status(6)])['run-1']
      expect(turn.state).toBe('failed')
      expect(turn.finalAnswer?.text).toBe('Done')
      expect(validateProjectionClosure(turn)).toBeNull()
    })

    it('the failed status keeps what already ended', () => {
      const turn = foldAll([
        ...shownQuestionPrefix().slice(0, 5), toolEnd(6, 'completed'), turnEnd(7, 'completed', 'assistant-1'),
        turnStart(8, 'turn-2'), status(9),
      ])['run-1']
      expect(turn.internalTurns.map((item) => item.status)).toEqual(['completed', 'aborted'])
      expect(turn.activity).toMatchObject([
        { kind: 'assistant', status: 'completed', text: 'Asking the agent.' },
        { kind: 'tool', status: 'completed', result: 'Sunny' },
      ])
      expect(validateProjectionClosure(turn)).toBeNull()
    })

    it.each(['completed', 'failed', 'canceled'])('a %s status after run_settled changes nothing', (value) => {
      const turns = foldAll([...shownQuestionLog(), settled(9, 'canceled')])
      expect(foldCanonicalEvent(turns, 'room-1', status(10, value))).toEqual({ ok: true, turns, changed: false })
    })

    it.each([
      ['processing', 'processing', {}],
      ['awaiting_input', 'awaiting_input', {}],
      ['another message', 'failed', { message_id: 'user-2' }],
      ['another request', 'failed', { client_request_id: 'client-2' }],
    ])('another status leaves the Turn open: %s', (_name, value, overrides) => {
      const turns = foldAll(shownQuestionLog().slice(0, 3))
      expect(foldCanonicalEvent(turns, 'room-1', status(4, value, overrides)))
        .toEqual({ ok: true, turns, changed: false })
    })

    it.each(['completed', 'failed', 'canceled'] as const)(
      'events after the failed status are skipped, a %s settlement too',
      (value) => {
        const turns = foldAll([...shownQuestionLog().slice(0, 6), status(7)])
        for (const late of [toolEnd(8), turnEnd(9, 'aborted'), settled(10, value), status(11, value)]) {
          expect(foldCanonicalEvent(turns, 'room-1', late)).toEqual({ ok: true, turns, changed: false })
        }
      },
    )
  })
})
