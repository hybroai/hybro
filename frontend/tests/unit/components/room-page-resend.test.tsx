import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { act, cleanup, render } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import RoomChatPage from '@/app/(portal)/room/[id]/page'
import { SendMessage } from '@/lib/api/room'
import { useRoomUiStore } from '@/stores/room-ui-store'

vi.mock('next/navigation', () => ({ useParams: () => ({ id: 'room-1' }) }))
vi.mock('@/lib/auth', async (importOriginal) => {
  const user = { id: 'user_local_developer' }
  const getToken = async () => null
  return {
    ...(await importOriginal<typeof import('@/lib/auth')>()),
    useUser: () => ({ isLoaded: true, isSignedIn: true, user }),
    useAuth: () => ({ getToken }),
  }
})
vi.mock('@/lib/api/room', () => ({
  inquiryRoomSetting: vi.fn(async (id: string) => ({
    success: true, room: { conversation_id: id, room_name: 'Test Room', room_agent_set: {} },
  })),
  SendMessage: vi.fn(),
  inquiryRoomMessagesByConversationId: vi.fn(async () => ({ success: true, message_list: [] })),
  inquiryActiveRuns: vi.fn(async () => ({ success: true, active_runs: [] })),
}))
vi.mock('@/lib/api/agent', () => ({ getAllAgents: vi.fn(async () => ({ success: true, agents: [] })) }))
vi.mock('@/lib/api/hitl', () => ({ fetchPendingHitlRequests: vi.fn(async () => ({ requests: [] })) }))
vi.mock('sonner', () => ({ toast: { info: vi.fn(), error: vi.fn(), success: vi.fn(), warning: vi.fn() } }))
vi.mock('@/hooks/useGroupManagement', () => ({
  useGroupManagement: () => ({ availableAgents: [], groups: [], selectedGroup: 'all_agents', groupAction: null, handleGroupChange: vi.fn() }),
}))
vi.mock('@/components/room-page-shell', () => ({ RoomPageShell: () => null }))
vi.mock('@/components/groups/group-windows', () => ({ PickedGroupWindow: () => null }))

let backendUp: boolean
let dropStream: () => void
const wait = (ms: number) => act(async () => { await vi.advanceTimersByTimeAsync(ms) })

function openNewChat() {
  useRoomUiStore.getState().setPendingRoomData('room-1', {
    initialMessage: 'Hi', mode: 'direct', agentScope: { source: 'all_agents' }, clientRequestId: 'request-1',
  })
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } })
  render(<QueryClientProvider client={client}><RoomChatPage /></QueryClientProvider>)
}

beforeEach(() => {
  vi.mocked(SendMessage).mockReset()
  backendUp = true
  vi.useFakeTimers()
  vi.stubGlobal('fetch', vi.fn(async (_url: unknown, init?: RequestInit) => {
    if (!backendUp) throw new TypeError('down')
    const body = new ReadableStream<Uint8Array>({
      start(controller) {
        dropStream = () => controller.error(new TypeError('network'))
        init?.signal?.addEventListener('abort', () => {
          try { controller.error(new DOMException('Aborted', 'AbortError')) } catch { /* already closed */ }
        })
        const send = (type: string, data: unknown) => controller.enqueue(new TextEncoder().encode(
          `data: ${JSON.stringify({ type, conversation_id: 'room-1', timestamp: '2030-01-01T12:00:00Z', data })}\n\n`,
        ))
        send('connected', { connection_id: 'connection-1', room_seq: 0 })
        send('snapshot', {
          room_seq: 0, messages: [], tasks: [], hitl: { requests: [], resolved: [] },
          streaming: {}, turn_lifecycle_schema: 1, turns: [],
        })
      },
    })
    return new Response(body, { status: 200 })
  }))
})

afterEach(() => {
  cleanup()
  vi.useRealTimers()
  vi.unstubAllGlobals()
  useRoomUiStore.setState({ pendingRoomData: {} })
})

it('sends the first message of a new chat again when the backend is back', async () => {
  vi.mocked(SendMessage)
    .mockImplementationOnce(async () => {
      backendUp = false
      dropStream()
      throw new Error('down')
    })
    .mockImplementation(async () => {
      if (!backendUp) throw new Error('down')
      return { success: true, message_id: 'user-1' } as Awaited<ReturnType<typeof SendMessage>>
    })
  openNewChat()

  await wait(6_000)
  expect(useRoomUiStore.getState().pendingRoomData['room-1']).toBeDefined()

  backendUp = true
  await wait(60_000)
  expect(useRoomUiStore.getState().pendingRoomData['room-1']).toBeUndefined()
  const sent = vi.mocked(SendMessage).mock.calls.map(([request]) => request.clientRequestId)
  expect(sent.length).toBeGreaterThan(1)
  expect(new Set(sent)).toEqual(new Set(['request-1']))
})

it('does not send a failed first message again while the stream is up or when it drops', async () => {
  vi.mocked(SendMessage)
    .mockRejectedValueOnce(new Error('down'))
    .mockImplementation(async () => {
      if (!backendUp) throw new Error('down')
      return { success: true, message_id: 'user-1' } as Awaited<ReturnType<typeof SendMessage>>
    })
  openNewChat()

  await wait(6_000)
  expect(SendMessage).toHaveBeenCalledTimes(1)

  backendUp = false
  dropStream()
  await wait(6_000)
  expect(SendMessage).toHaveBeenCalledTimes(1)

  backendUp = true
  await wait(60_000)
  const sent = vi.mocked(SendMessage).mock.calls.map(([request]) => request.clientRequestId)
  expect(sent).toEqual(['request-1', 'request-1'])
})
