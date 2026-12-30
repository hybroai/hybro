/**
 * One chat turn over the room stream: in a tab that stays open, and in a tab
 * that gives up its stream while it is hidden and catches up when it is shown.
 * The whole room hook runs here, over a stand-in for the backend's room
 * stream. The frames and snapshots in question-turn.json were written by the
 * backend's own FrameWriter and SnapshotService: the rows of `write_turn` in
 * backend/tests/test_chat_orchestrator_frames.py, folded at the listed
 * `room_seq`s, and a turn settled as canceled.
 */
import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, renderHook } from '@testing-library/react'
import React from 'react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { toast } from 'sonner'
import { useRoomWebhook } from '@/hooks/useRoomWebhook'
import { HIDDEN_PAUSE_MS } from '@/hooks/useRoomSSE'
import { inquiryRoomMessagesByConversationId, SendMessage } from '@/lib/api/room'
import { selectPendingHitls } from '@/lib/selectors/select-hitl'
import { useMessageStore } from '@/stores/message-store'
import { useRoomUiStore } from '@/stores/room-ui-store'
import { useTurnStore } from '@/stores/turn-store'
import turn from '../../../fixtures/question-turn.json'
import { server } from '../../../setup/msw-server'
import { setTabHidden } from '../../../utils/tab-visibility'

const USER_MESSAGE = {
  conversation_id: 'room-1', message_id: 'user-1', client_request_id: 'request-1', message_type: 'user', user_id: 'u1',
  message_created_at: '2030-01-01T11:59:30Z', message_content: { message_text: 'Ask two agents' },
}

vi.mock('@/lib/api/room', () => ({
  inquiryRoomSetting: vi.fn(async (id: string) => ({ success: true, room: { conversation_id: id, room_name: 'Test', room_agent_set: {} } })),
  SendMessage: vi.fn(async () => ({ success: true, message_id: 'user-1' })),
  inquiryRoomMessagesByConversationId: vi.fn(),
  inquiryActiveRuns: vi.fn(async () => ({ success: true, active_runs: [] })),
}))
vi.mock('@/lib/api/agent', () => ({ getAllAgents: vi.fn(async () => ({ success: true, agents: [] })) }))
vi.mock('@/lib/api/hitl', () => ({ fetchPendingHitlRequests: vi.fn(async () => ({ requests: [] })) }))
vi.mock('sonner', () => ({ toast: { info: vi.fn(), error: vi.fn(), success: vi.fn(), warning: vi.fn() } }))

/** The backend's side of the room stream: a log of frames and a snapshot per connect. */
const room = {
  seq: 0,
  snapshot: undefined as unknown,
  open: [] as Array<{ url: string; send: (type: string, data: unknown) => void; fail: () => void }>,
  opened: 0,
}
const canceledMessages: string[] = []
/** What a tab that stays visible shows: the message, the question and the answer. */
const WHOLE_TURN = ['Ask two agents', 'Which city?', 'final answer']
const EMPTY = { messages: [], tasks: [], hitl: { requests: [], resolved: [] }, streaming: {}, turn_lifecycle_schema: 1, turns: [] }

const streamFetch = vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
  const url = String(input)
  if (url.endsWith('/cancel')) {
    canceledMessages.push(url)
    return Response.json({ success: true, message_id: 'user-1', message: '', status: 'canceled', outcome: 'canceled' })
  }
  room.opened += 1
  // A rejected snapshot is asked for again at once; do not hang the test.
  if (room.opened > 20) return new Promise<Response>(() => {})
  let controller!: ReadableStreamDefaultController<Uint8Array>
  const body = new ReadableStream<Uint8Array>({ start: (c) => { controller = c } })
  const connection = {
    url,
    send: (type: string, data: unknown) => controller.enqueue(new TextEncoder().encode(
      `data: ${JSON.stringify({ type, conversation_id: 'room-1', timestamp: '2030-01-01T12:00:00Z', data })}\n\n`,
    )),
    fail: () => end(new TypeError('network error')),
  }
  const end = (reason: Error) => {
    if (!room.open.includes(connection)) return
    room.open.splice(room.open.indexOf(connection), 1)
    controller.error(reason)
  }
  room.open.push(connection)
  init?.signal?.addEventListener('abort', () => end(new DOMException('Aborted', 'AbortError')))
  connection.send('connected', { connection_id: `c${room.opened}`, room_seq: room.seq })
  connection.send('snapshot', room.snapshot ?? { ...EMPTY, room_seq: 0 })
  return new Response(body, { status: 200 })
})

/** The room moves on to `seq`: open tabs get the frames, a later connect gets the snapshot. */
async function roomReaches(seq: number) {
  for (const row of turn.rows.slice(room.seq, seq)) {
    for (const connection of room.open) connection.send(row.kind, row.data)
  }
  room.seq = seq
  room.snapshot = (turn.snapshots as Record<string, unknown>)[seq]
  await wait(0)
}

const wait = (ms: number) => act(async () => { await vi.advanceTimersByTimeAsync(ms) })

/** Hides the tab long enough to pause it. */
async function hide() {
  await act(async () => setTabHidden(true))
  await wait(HIDDEN_PAUSE_MS)
  expect(room.open).toHaveLength(0)
}

async function show() {
  await act(async () => setTabHidden(false))
  await wait(0)
}

async function openRoom(conversationId = 'room-1') {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } })
  const view = renderHook(
    (props: { conversationId: string }) => useRoomWebhook({ ...props, userId: 'u1', userName: 'Test', getToken: async () => null }),
    {
      initialProps: { conversationId },
      wrapper: ({ children }: { children: React.ReactNode }) => React.createElement(QueryClientProvider, { client }, children),
    },
  )
  await wait(3_000)
  return view
}

function send(view: Awaited<ReturnType<typeof openRoom>>) {
  return act(async () => {
    const sent = view.result.current.sendUserMessage({
      userInput: 'Ask two agents', mode: 'supervisor', agentScope: { source: 'all_agents' }, clientRequestId: 'request-1',
    } as unknown as Parameters<typeof view.result.current.sendUserMessage>[0])
    await vi.advanceTimersByTimeAsync(0)
    expect(await sent).toBe(true)
  })
}

const turns = () => Object.values(useTurnStore.getState().rooms['room-1']?.turns ?? {})
const shownTexts = () => {
  const { orderedIds, entities } = useMessageStore.getState()
  return orderedIds.map(id => entities[id].content).filter(Boolean)
}
const openQuestions = () => {
  const { orderedIds, entities } = useMessageStore.getState()
  return selectPendingHitls('room-1', entities, orderedIds).filter(question => !question.isAnswered)
}

describe('a chat over the room stream', () => {
  beforeAll(() => {
    server.close()
    vi.stubGlobal('fetch', streamFetch)
  })

  afterAll(() => {
    vi.unstubAllGlobals()
    server.listen({ onUnhandledRequest: 'warn' })
  })

  beforeEach(() => {
    vi.useFakeTimers({ now: new Date('2030-01-01T11:59:00Z') })
    vi.clearAllMocks()
    Object.assign(room, { seq: 0, snapshot: undefined, open: [], opened: 0 })
    canceledMessages.length = 0
    vi.mocked(inquiryRoomMessagesByConversationId).mockResolvedValue({ success: true, message_list: [USER_MESSAGE] })
    useMessageStore.getState().clearRoom()
    useTurnStore.getState().clear()
    useRoomUiStore.getState().resetAll()
  })

  afterEach(() => {
    cleanup()
    setTabHidden(false)
    vi.useRealTimers()
  })

  describe('in a tab that stays open', () => {
    it('streams the answer, asks its question and ends the turn', async () => {
      const view = await openRoom()
      await send(view)
      await roomReaches(5)
      expect(turns()).toMatchObject([{ state: 'active', clientRequestId: 'request-1', userMessageId: 'user-1' }])
      expect(turns()[0].currentAssistant?.text).toBeTruthy()
      expect(view.result.current.processing).toBe(true)

      await roomReaches(13)
      expect(turns()).toMatchObject([{ state: 'awaiting_input' }])
      expect(openQuestions()).toMatchObject([{ clientRequestId: 'request-1' }])

      await roomReaches(22)
      expect(openQuestions()).toHaveLength(0)
      expect(turns()).toMatchObject([{ state: 'active' }])
      expect(turns()[0].currentAssistant?.text).toBeTruthy()

      await roomReaches(27)
      expect(turns()).toMatchObject([{ state: 'completed', finalAnswer: { text: 'final answer' } }])
      expect(shownTexts()).toEqual(WHOLE_TURN)
      const { entities, orderedIds } = useMessageStore.getState()
      expect(orderedIds.map((id) => entities[id].clientRequestId)).toEqual(orderedIds.map(() => 'request-1'))
      expect(view.result.current.processing).toBe(false)
      expect(room.opened).toBe(1)
    })

    it('stops a turn', async () => {
      const view = await openRoom()
      await send(view)
      await roomReaches(5)

      Object.assign(room, { seq: turn.canceled.room_seq, snapshot: turn.canceled })
      await act(async () => {
        const stopped = view.result.current.cancelProcessing()
        await vi.advanceTimersByTimeAsync(3_000)
        expect(await stopped).toBe(true)
      })
      expect(canceledMessages).toEqual([expect.stringContaining('/message/user-1/cancel')])
      expect(turns()).toMatchObject([{ state: 'canceled' }])
      expect(view.result.current.processing).toBe(false)
      expect(view.result.current.cancelling).toBe(false)
    })

    it('goes on after the stream breaks and connects again', async () => {
      const view = await openRoom()
      await send(view)
      await roomReaches(5)

      await act(async () => room.open[0].fail())
      expect(room.open).toHaveLength(0)
      await roomReaches(22)
      await wait(5_000)
      expect(room.open).toHaveLength(1)
      expect(turns()).toMatchObject([{ state: 'active' }])

      await roomReaches(27)
      expect(turns()).toMatchObject([{ state: 'completed', finalAnswer: { text: 'final answer' } }])
      expect(shownTexts()).toEqual(WHOLE_TURN)
      expect(view.result.current.processing).toBe(false)
    })
  })

  describe('in a hidden tab', () => {
    it('shows the answer of a turn that ended while it was hidden, once', async () => {
      const view = await openRoom()
      await send(view)
      await roomReaches(5)
      expect(view.result.current.processing).toBe(true)

      await hide()
      await roomReaches(27)
      await wait(120_000)
      expect(room.opened).toBe(1)

      await show()
      expect(room.open).toHaveLength(1)
      expect(turns()).toMatchObject([{ state: 'completed', clientRequestId: 'request-1', finalAnswer: { text: 'final answer' } }])
      expect(shownTexts()).toEqual(WHOLE_TURN)
      expect(view.result.current.processing).toBe(false)
      expect(toast.error).not.toHaveBeenCalled()
    })

    it('goes on streaming a turn that runs through the pause', async () => {
      const view = await openRoom()
      await send(view)
      await roomReaches(5)
      await hide()
      await roomReaches(22)
      await show()
      expect(turns()).toMatchObject([{ state: 'active' }])

      await roomReaches(27)
      expect(turns()).toMatchObject([{ state: 'completed', finalAnswer: { text: 'final answer' } }])
      expect(shownTexts()).toEqual(WHOLE_TURN)
      expect(view.result.current.processing).toBe(false)
      expect(room.opened).toBe(2)
    })

    it('shows a question asked while it was hidden, and drops one answered while it was hidden', async () => {
      const view = await openRoom()
      await send(view)
      await roomReaches(5)
      await hide()
      await roomReaches(13)
      await show()
      expect(openQuestions()).toHaveLength(1)

      await hide()
      await roomReaches(22)
      await show()
      expect(openQuestions()).toHaveLength(0)
    })

    it('shows a turn that was canceled while it was hidden', async () => {
      const view = await openRoom()
      await send(view)
      await roomReaches(5)
      await hide()
      Object.assign(room, { seq: turn.canceled.room_seq, snapshot: turn.canceled })
      await show()
      expect(turns()).toMatchObject([{ state: 'canceled' }])
      expect(view.result.current.processing).toBe(false)
    })

    it('opened in the background, connects when shown and loads what was sent since', async () => {
      setTabHidden(true)
      vi.mocked(inquiryRoomMessagesByConversationId).mockResolvedValue({ success: true, message_list: [] })
      await openRoom()
      await wait(60_000)
      expect(room.opened).toBe(0)

      vi.mocked(inquiryRoomMessagesByConversationId).mockResolvedValue({ success: true, message_list: [USER_MESSAGE] })
      await roomReaches(27)
      await show()
      expect(room.open).toHaveLength(1)
      expect(turns()).toMatchObject([{ state: 'completed' }])
      expect(shownTexts()).toEqual(WHOLE_TURN)
    })

    it('sends a message right after returning, with its client_request_id', async () => {
      const view = await openRoom()
      await hide()
      await act(async () => setTabHidden(false))
      await send(view)
      expect(vi.mocked(SendMessage).mock.calls[0][0]).toMatchObject({ clientRequestId: 'request-1' })

      await roomReaches(5)
      expect(turns()).toMatchObject([{ state: 'active', clientRequestId: 'request-1', userMessageId: 'user-1' }])
      await roomReaches(27)
      expect(shownTexts()).toEqual(WHOLE_TURN)
      expect(view.result.current.processing).toBe(false)
    })

    it('switched to another chat while hidden, connects only that chat when shown', async () => {
      const view = await openRoom()
      await hide()
      view.rerender({ conversationId: 'room-2' })
      await wait(60_000)
      expect(room.opened).toBe(1)

      await show()
      expect(room.open.map(connection => connection.url)).toEqual([expect.stringContaining('/sse/room/room-2/stream')])
    })
  })
})
