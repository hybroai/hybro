import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { renderHook, act, cleanup } from '@testing-library/react'
import { QueryClient } from '@tanstack/react-query'

const mockPush = vi.fn()
vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: mockPush }),
}))

let activeQueryClient: QueryClient
vi.mock('@/components/providers/query-provider', () => ({
  getActiveQueryClient: () => activeQueryClient,
}))

vi.mock('@/lib/api/room', () => ({
  createNewRoom: vi.fn(),
}))

import type { RoomHistoryResponse } from '@/lib/api/room'
import { roomHistoryQueryKey } from '@/lib/room-history-query'

vi.mock('sonner', () => ({
  toast: { info: vi.fn(), error: vi.fn(), success: vi.fn(), warning: vi.fn() },
}))

import { createNewRoom } from '@/lib/api/room'
import { toast } from 'sonner'
import { useChatRoomCreation } from '@/hooks/useChatRoomCreation'
import { useRoomUiStore } from '@/stores/room-ui-store'
import type { Agent } from '@/lib/types/agent'
import { createAgent } from '../../fixtures'

const mockCreateNewRoom = createNewRoom as ReturnType<typeof vi.fn>

const mockAgent: Agent = createAgent({ agent_id: 'agent-1', name: 'Test Agent' })

const ALL_AGENTS = { dispatch: { message_target_mode: 'all_agents' } } as const
const savedGroup = (id: string) => ({ dispatch: { message_target_mode: 'saved_group', target_group_id: id } }) as const

const defaultProps = {
  userId: 'user-1',
  userName: 'Test User',
  getToken: vi.fn().mockResolvedValue('mock-token'),
}

describe('useChatRoomCreation', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    mockPush.mockClear()
    activeQueryClient = new QueryClient()
    useRoomUiStore.getState().resetAll()
  })

  afterEach(() => {
    cleanup()
    activeQueryClient.clear()
  })

  describe('initial state', () => {
    it('should return default state', () => {
      const { result } = renderHook(() => useChatRoomCreation(defaultProps))

      expect(result.current.creating).toBe(false)
    })
  })

  describe('creating a room', () => {
    it('should fail when userId is missing', async () => {
      const { result } = renderHook(() =>
        useChatRoomCreation({ ...defaultProps, userId: undefined })
      )

      let created: boolean
      await act(async () => {
        created = await result.current.createAndNavigate('Hello', ALL_AGENTS)
      })

      expect(created!).toBe(false)
      expect(toast.error).toHaveBeenCalledWith('User information not available')
    })

    it('should fail when message is empty', async () => {
      const { result } = renderHook(() => useChatRoomCreation(defaultProps))

      let created: boolean
      await act(async () => {
        created = await result.current.createAndNavigate('   ', ALL_AGENTS)
      })

      expect(created!).toBe(false)
      expect(toast.error).toHaveBeenCalledWith('Message cannot be empty')
    })

    it('should create room with correct payload', async () => {
      mockCreateNewRoom.mockResolvedValue({
        success: true,
        room: { conversation_id: 'room-123' },
      })

      const { result } = renderHook(() => useChatRoomCreation(defaultProps))

      let created: boolean
      await act(async () => {
        created = await result.current.createAndNavigate('Hello world', {
          selectedAgents: [mockAgent],
          dispatch: { message_target_mode: 'room_default' },
        })
      })

      expect(created!).toBe(true)
      expect(mockCreateNewRoom).toHaveBeenCalledWith(
        'Hello world',
        'Test User',
        defaultProps.getToken,
        { use_supervisor: true, initialMessage: 'Hello world' },
        {
          membership_seed_input: 'manual',
          room_agent_ids: ['agent-1'],
        },
      )
      const pending = useRoomUiStore.getState().pendingRoomData['room-123']
      expect(pending?.agentScope).toEqual({ source: 'room_default' })
    })

    it('should auto-generate room name from message when not provided', async () => {
      mockCreateNewRoom.mockResolvedValue({
        success: true,
        room: { conversation_id: 'room-456' },
      })

      const { result } = renderHook(() => useChatRoomCreation(defaultProps))

      await act(async () => {
        await result.current.createAndNavigate('Short msg', ALL_AGENTS)
      })

      expect(mockCreateNewRoom.mock.calls[0][0]).toBe('Short msg')
    })

    it('should truncate long auto-generated room names', async () => {
      mockCreateNewRoom.mockResolvedValue({
        success: true,
        room: { conversation_id: 'room-789' },
      })

      const { result } = renderHook(() => useChatRoomCreation(defaultProps))

      const longMessage = 'A'.repeat(50)
      await act(async () => {
        await result.current.createAndNavigate(longMessage, ALL_AGENTS)
      })

      const roomName = mockCreateNewRoom.mock.calls[0][0]
      expect(roomName).toBe('A'.repeat(30) + '...')
    })

    it('should store pending room data in zustand', async () => {
      mockCreateNewRoom.mockResolvedValue({
        success: true,
        room: { conversation_id: 'room-store' },
      })

      const { result } = renderHook(() => useChatRoomCreation(defaultProps))

      await act(async () => {
        await result.current.createAndNavigate('Hello', savedGroup('g-1'))
      })

      const pending = useRoomUiStore.getState().pendingRoomData['room-store']
      expect(pending).toEqual({
        initialMessage: 'Hello',
        mode: 'supervisor',
        agentScope: { source: 'saved_group', group_id: 'g-1' },
        clientRequestId: expect.any(String),
        attachments: undefined,
      })
    })

    it('should show error on API failure', async () => {
      mockCreateNewRoom.mockRejectedValue(new Error('Server down'))

      const { result } = renderHook(() => useChatRoomCreation(defaultProps))

      let created: boolean
      await act(async () => {
        created = await result.current.createAndNavigate('Hello', ALL_AGENTS)
      })

      expect(created!).toBe(false)
      expect(vi.mocked(toast.error).mock.calls).toEqual([['Server down']])
    })

    it('should derive membership_seed_input: saved_group when the dispatch is a saved group', async () => {
      mockCreateNewRoom.mockResolvedValue({
        success: true,
        room: { conversation_id: 'room-seeded' },
      })

      const { result } = renderHook(() => useChatRoomCreation(defaultProps))

      await act(async () => {
        await result.current.createAndNavigate('Hello', savedGroup('group-abc'))
      })

      const membershipArg = mockCreateNewRoom.mock.calls[0][4]
      expect(membershipArg).toEqual({
        membership_seed_input: 'saved_group',
        seed_group_id: 'group-abc',
      })
    })

    it('should NOT derive membership when the dispatch is all agents', async () => {
      mockCreateNewRoom.mockResolvedValue({
        success: true,
        room: { conversation_id: 'room-all' },
      })

      const { result } = renderHook(() => useChatRoomCreation(defaultProps))

      await act(async () => {
        await result.current.createAndNavigate('Hello', ALL_AGENTS)
      })

      const membershipArg = mockCreateNewRoom.mock.calls[0][4]
      expect(membershipArg).toBeUndefined()
    })

    it('should carry the dispatch in the handoff', async () => {
      mockCreateNewRoom.mockResolvedValue({
        success: true,
        room: { conversation_id: 'room-carry' },
      })

      const { result } = renderHook(() => useChatRoomCreation(defaultProps))

      await act(async () => {
        await result.current.createAndNavigate('Hello', ALL_AGENTS)
      })

      const pending = useRoomUiStore.getState().pendingRoomData['room-carry']
      expect(pending?.agentScope).toEqual({ source: 'all_agents' })
      expect(pending?.mode).toBe('supervisor')
      expect(pending?.clientRequestId).toEqual(expect.any(String))
    })

    it('starts a chat without crypto.randomUUID', async () => {
      // A page over plain http from another computer has no `randomUUID`.
      const { crypto } = globalThis
      vi.stubGlobal('crypto', { getRandomValues: crypto.getRandomValues.bind(crypto) })
      mockCreateNewRoom.mockResolvedValue({ success: true, room: { conversation_id: 'room-http' } })
      const { result } = renderHook(() => useChatRoomCreation(defaultProps))
      try {
        await act(async () => {
          await result.current.createAndNavigate('Hello', ALL_AGENTS)
        })
      } finally {
        vi.unstubAllGlobals()
      }
      expect(useRoomUiStore.getState().pendingRoomData['room-http']?.clientRequestId).toMatch(/^[0-9a-f]{32}$/)
    })

    it('should prefer selectedAgents over saved group seed', async () => {
      mockCreateNewRoom.mockResolvedValue({
        success: true,
        room: { conversation_id: 'room-manual' },
      })

      const { result } = renderHook(() => useChatRoomCreation(defaultProps))

      await act(async () => {
        await result.current.createAndNavigate('Hello', {
          selectedAgents: [mockAgent],
          ...savedGroup('group-abc'),
        })
      })

      const membershipArg = mockCreateNewRoom.mock.calls[0][4]
      expect(membershipArg).toEqual({
        membership_seed_input: 'manual',
        room_agent_ids: ['agent-1'],
      })
      const pending = useRoomUiStore.getState().pendingRoomData['room-manual']
      expect(pending?.agentScope).toEqual({ source: 'saved_group', group_id: 'group-abc' })
      expect(pending?.mode).toBe('supervisor')
    })

    it.each([
      ['<@a-1|Echo>, say hi', '@Echo, say hi'],
      ['Send <@a-1|Echo>\'s draft to <@a-2|Atlas>', 'Send @Echo\'s draft to @Atlas'],
      ['<@a-1|Echo>', '@Echo'],
    ])('names the room after %j with each mention as the agent\'s name', async (message, name) => {
      mockCreateNewRoom.mockResolvedValue({ success: true, room: { conversation_id: 'room-name' } })
      const { result } = renderHook(() => useChatRoomCreation(defaultProps))

      await act(async () => { await result.current.createAndNavigate(message, ALL_AGENTS) })

      expect(mockCreateNewRoom.mock.calls[0][0]).toBe(name)
    })

    it('should preserve a mention dispatch when selectedAgents seed the room', async () => {
      mockCreateNewRoom.mockResolvedValue({
        success: true,
        room: { conversation_id: 'room-manual-mention' },
      })

      const { result } = renderHook(() => useChatRoomCreation(defaultProps))

      await act(async () => {
        await result.current.createAndNavigate('Hello <@agent-mentioned|Mentioned>', {
          selectedAgents: [mockAgent],
          dispatch: { mentioned_agent_ids: ['agent-mentioned'] },
        })
      })

      const membershipArg = mockCreateNewRoom.mock.calls[0][4]
      expect(membershipArg).toEqual({
        membership_seed_input: 'manual',
        room_agent_ids: ['agent-1'],
      })
      const pending = useRoomUiStore.getState().pendingRoomData['room-manual-mention']
      expect(pending).toEqual({
        initialMessage: 'Hello <@agent-mentioned|Mentioned>',
        mode: 'supervisor',
        agentScope: { source: 'mention', agent_ids: ['agent-mentioned'] },
        clientRequestId: expect.any(String),
        attachments: undefined,
      })
    })

    it('should not seed the room when the dispatch uses mentions', async () => {
      mockCreateNewRoom.mockResolvedValue({
        success: true,
        room: { conversation_id: 'room-mention' },
      })

      const { result } = renderHook(() => useChatRoomCreation(defaultProps))

      await act(async () => {
        await result.current.createAndNavigate('Hello <@agent-mentioned|Mentioned>', {
          dispatch: { mentioned_agent_ids: ['agent-mentioned'] },
        })
      })

      const membershipArg = mockCreateNewRoom.mock.calls[0][4]
      expect(membershipArg).toBeUndefined()
      const pending = useRoomUiStore.getState().pendingRoomData['room-mention']
      expect(pending).toEqual({
        initialMessage: 'Hello <@agent-mentioned|Mentioned>',
        mode: 'supervisor',
        agentScope: { source: 'mention', agent_ids: ['agent-mentioned'] },
        clientRequestId: expect.any(String),
        attachments: undefined,
      })
    })

    it('should fail when API returns success=false', async () => {
      mockCreateNewRoom.mockResolvedValue({
        success: false,
        error: 'Rate limited',
      })

      const { result } = renderHook(() => useChatRoomCreation(defaultProps))

      let created: boolean
      await act(async () => {
        created = await result.current.createAndNavigate('Hello', ALL_AGENTS)
      })

      expect(created!).toBe(false)
      expect(toast.error).toHaveBeenCalledWith('Rate limited')
    })

    it('should fail when conversation_id is missing', async () => {
      mockCreateNewRoom.mockResolvedValue({
        success: true,
        room: { conversation_id: '' },
      })

      const { result } = renderHook(() => useChatRoomCreation(defaultProps))

      let created: boolean
      await act(async () => {
        created = await result.current.createAndNavigate('Hello', ALL_AGENTS)
      })

      expect(created!).toBe(false)
      expect(toast.error).toHaveBeenCalledWith('Room created but no conversation_id returned')
    })

    it('should fail when room object is null', async () => {
      mockCreateNewRoom.mockResolvedValue({
        success: true,
        room: null,
      })

      const { result } = renderHook(() => useChatRoomCreation(defaultProps))

      let created: boolean
      await act(async () => {
        created = await result.current.createAndNavigate('Hello', ALL_AGENTS)
      })

      expect(created!).toBe(false)
      expect(toast.error).toHaveBeenCalledWith('Failed to create room')
    })

    it('should display generic error for non-Error exceptions', async () => {
      mockCreateNewRoom.mockRejectedValue('string error')

      const { result } = renderHook(() => useChatRoomCreation(defaultProps))

      await act(async () => {
        await result.current.createAndNavigate('Hello', ALL_AGENTS)
      })

      expect(toast.error).toHaveBeenCalledWith('Failed to create room')
    })
  })

  describe('createAndNavigate', () => {
    it('should create room then navigate', async () => {
      mockCreateNewRoom.mockResolvedValue({
        success: true,
        room: { conversation_id: 'room-nav' },
      })

      const dispatchSpy = vi.spyOn(window, 'dispatchEvent')
      const { result } = renderHook(() => useChatRoomCreation(defaultProps))

      let success: boolean
      await act(async () => {
        success = await result.current.createAndNavigate('Go!', ALL_AGENTS)
      })

      expect(success!).toBe(true)
      expect(mockPush).toHaveBeenCalledWith('/room/room-nav')
      expect(dispatchSpy).not.toHaveBeenCalled()
      dispatchSpy.mockRestore()
    })

    it('should place a newly created room first in the cached history', async () => {
      activeQueryClient.setQueryData<RoomHistoryResponse>(roomHistoryQueryKey('user-1'), {
        items: [{
          conversation_id: 'existing-room',
          title: 'Existing room',
          last_activity_at: '2099-08-01T00:00:00.000Z',
          is_pinned: false,
          pin_order: null,
          status: 'idle',
        }],
      })
      mockCreateNewRoom.mockResolvedValue({
        success: true,
        room: { conversation_id: 'room-nav' },
      })
      const cancelSpy = vi.spyOn(activeQueryClient, 'cancelQueries')
      const invalidateSpy = vi.spyOn(activeQueryClient, 'invalidateQueries')
      const { result } = renderHook(() => useChatRoomCreation(defaultProps))

      await act(async () => {
        await result.current.createAndNavigate('Go!', ALL_AGENTS)
      })

      const history = activeQueryClient.getQueryData<RoomHistoryResponse>(
        roomHistoryQueryKey('user-1'),
      )
      expect(history?.items.map(item => item.conversation_id)).toEqual([
        'room-nav',
        'existing-room',
      ])
      expect(history?.items[0]).toMatchObject({
        title: 'Go!',
        is_pinned: false,
        status: 'idle',
      })
      expect(Date.parse(history?.items[0].last_activity_at ?? '')).toBeGreaterThan(
        Date.parse(history?.items[1].last_activity_at ?? ''),
      )
      expect(cancelSpy).toHaveBeenCalledWith({
        queryKey: roomHistoryQueryKey('user-1'),
        exact: true,
      })
      expect(invalidateSpy).not.toHaveBeenCalled()
    })

    it('should return false on room creation failure', async () => {
      mockCreateNewRoom.mockRejectedValue(new Error('fail'))

      const { result } = renderHook(() => useChatRoomCreation(defaultProps))

      let success: boolean
      await act(async () => {
        success = await result.current.createAndNavigate('Go!', ALL_AGENTS)
      })

      expect(success!).toBe(false)
      expect(mockPush).not.toHaveBeenCalled()
    })
  })
})
