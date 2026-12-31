import { beforeEach, describe, expect, it, vi } from 'vitest'
import { createProcessingLifecycle } from '@/hooks/room/processing-lifecycle'
import { createSSEDispatcher } from '@/hooks/room/sse-handlers/dispatch'
import { applySnapshotToStores } from '@/lib/room-sync/room-reducer'
import type { AnySSEFrame } from '@/lib/types/sse'
import { useMessageStore } from '@/stores/message-store'
import { useRoomUiStore } from '@/stores/room-ui-store'
import { selectCanonicalComposerAuthority, useTurnStore } from '@/stores/turn-store'

const TS = '2030-01-01T00:00:00.000Z'
const GAVE_UP_AT = '2030-01-01T00:12:00.000Z'

function room() {
  const requestSnapshot = vi.fn()
  const setProcessing = vi.fn()
  const setCancelling = vi.fn()
  const lifecycle = createProcessingLifecycle(setProcessing)
  const dispatch = createSSEDispatcher({
    conversationId: 'room-1', lifecycle,
    hitlRequestIndex: { current: new Map<string, string>() }, setCancelling,
    getAgentName: async () => 'Agent', getAgentSource: () => 'local',
    requestSnapshotRef: { current: requestSnapshot },
  })
  let roomSeq = 0
  const send = (type: string, data: Record<string, unknown>, timestamp = TS) => {
    roomSeq += 1
    return dispatch({
      type, conversation_id: 'room-1', timestamp, data: { ...data, room_seq: roomSeq },
    } as AnySSEFrame)
  }
  const run = (type: string, payload: Record<string, unknown>, number = 1) => send('run_event', {
    event_id: `event-${number}-${type}`, run_id: `run-${number}`, seq: roomSeq + 1, type, payload,
    correlation_id: `client-${number}`,
  })
  return {
    requestSnapshot,
    setCancelling,
    setProcessing,
    lifecycle,
    started: (number = 1) => run('run_started', {
      hybro_turn_id: `run-${number}`, user_message_id: `user-${number}`, started_at: TS, mode: 'fast',
    }, number),
    step: async () => {
      await run('turn_start', { internal_turn_id: 'turn-1', attempt: 1 })
      await run('tool_execution_start', {
        internal_turn_id: 'turn-1', tool_call_id: 'inv_agent_0001', tool_name: 'Travel Agent', input: {},
        execution_kind: 'agent', target: { name: 'Travel Agent' }, request_summary: '',
      })
    },
    failedStatus: () => send('processing_status', {
      message_id: 'user-1', client_request_id: 'client-1', status: 'failed', details: null,
    }, GAVE_UP_AT),
  }
}

const composer = () => selectCanonicalComposerAuthority(useTurnStore.getState().rooms['room-1'])

describe('a page that loads after recovery gave up on a Turn', () => {
  it('shows the Turn as failed and lets the user send', () => {
    useTurnStore.getState().clear()
    // The snapshot the backend folds from run_started, turn_start,
    // tool_execution_start and the failed status.
    const snapshot = {
      room_seq: 4, messages: [], tasks: [], streaming: {}, hitl: { requests: [], resolved: [] },
      turn_lifecycle_schema: 1 as const,
      turns: [{
        hybro_turn_id: 'run-1', run_id: 'run-1', user_message_id: 'user-1', client_request_id: 'client-1',
        state: 'failed' as const, started_at: '2030-01-01T00:00:00Z', settled_at: '2030-01-01T00:12:00+00:00',
        duration_ms: 720000, terminal_code: 'internal_error', terminal_summary: 'The run could not be completed.',
        internal_turns: [{
          internal_turn_id: 'turn-1', attempt: 1, message_ids: [], tool_call_ids: ['inv_agent_0001'],
          status: 'aborted' as const,
        }],
        activity: [{
          kind: 'tool' as const, id: 'inv_agent_0001', internal_turn_id: 'turn-1', tool_call_id: 'inv_agent_0001',
          label: 'Travel Agent', input: {}, partial_result: '', result: '', is_error: false, duration_ms: 0,
          status: 'canceled' as const, update_index: 0, execution_kind: 'agent' as const,
          target_name: 'Travel Agent', request_summary: '', detail_available: false, order: 3,
        }],
        current_assistant: null, final_answer: null, final_committed: false, hitl_interactions: [],
        active_interaction_id: null, agent_call_message_ids: [],
      }],
    }

    expect(applySnapshotToStores('room-1', snapshot, new Map())).toBe(true)

    expect(useTurnStore.getState().rooms['room-1'].turns['run-1'].state).toBe('failed')
    expect(composer()).toEqual({ normalComposerBlocked: false, awaitingInput: false, processing: false })
  })
})

describe('an open page when recovery gives up on a Turn', () => {
  beforeEach(() => {
    useMessageStore.getState().clearRoom()
    useMessageStore.getState().setRoom('room-1')
    useRoomUiStore.getState().resetAll()
    useTurnStore.getState().clear()
  })

  it('shows the Turn as failed and lets the user send again', async () => {
    const live = room()
    live.lifecycle.startProcessing('user-1', 'client-1')
    await live.started()
    await live.step()
    expect(composer()).toMatchObject({ normalComposerBlocked: true, processing: true })

    await live.failedStatus()

    expect(useTurnStore.getState().rooms['room-1'].turns['run-1'].state).toBe('failed')
    expect(composer()).toEqual({ normalComposerBlocked: false, awaitingInput: false, processing: false })
    expect(live.lifecycle.isSendGuardActive()).toBe(false)
    expect(live.lifecycle.getMessageId()).toBeNull()
    expect(live.setProcessing).toHaveBeenLastCalledWith(false)
    expect(live.setCancelling).toHaveBeenLastCalledWith(false)
    expect(live.requestSnapshot).not.toHaveBeenCalled()

    await live.started(2)
    expect(composer()).toMatchObject({ normalComposerBlocked: true, processing: true })
  })

  it('leaves the send of another message alone', async () => {
    const live = room()
    await live.started()
    live.lifecycle.startProcessing('user-2', 'client-2')

    await live.failedStatus()

    expect(useTurnStore.getState().rooms['room-1'].turns['run-1'].state).toBe('failed')
    expect(live.lifecycle.isSendGuardActive()).toBe(true)
    expect(live.lifecycle.getMessageId()).toBe('user-2')
  })
})
