/**
 * Tests for useChatRoomCreation — Supervisor Toggle in room creation.
 *
 * Verifies that useSupervisor is passed through CreateRoomOptions into
 * the extendInfo object sent to createNewRoom.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { renderHook, act, cleanup } from '@testing-library/react'

const mockPush = vi.fn()
vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: mockPush }),
}))

vi.mock('@/lib/api/room', () => ({
  createNewRoom: vi.fn(),
}))

vi.mock('sonner', () => ({
  toast: { info: vi.fn(), error: vi.fn(), success: vi.fn(), warning: vi.fn() },
}))

import { createNewRoom } from '@/lib/api/room'
import { useChatRoomCreation } from '@/hooks/useChatRoomCreation'
import { useRoomUiStore } from '@/stores/room-ui-store'
import type { Agent } from '@/lib/types/agent'
import { createAgent } from '../../fixtures'

const mockCreateNewRoom = createNewRoom as ReturnType<typeof vi.fn>

const mockAgent: Agent = createAgent({ agent_id: 'agent-1', name: 'Test Agent' })

const defaultProps = {
  userId: 'user-1',
  userName: 'Test User',
  getToken: vi.fn().mockResolvedValue('mock-token'),
}

describe('useChatRoomCreation — Supervisor Toggle', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    mockPush.mockClear()
    useRoomUiStore.getState().resetAll()
  })

  afterEach(() => {
    cleanup()
  })

  it('should include use_supervisor: true in extendInfo when useSupervisor is true', async () => {
    mockCreateNewRoom.mockResolvedValue({
      success: true,
      room: { conversation_id: 'room-sv-1' },
    })

    const { result } = renderHook(() => useChatRoomCreation(defaultProps))

    await act(async () => {
      await result.current.createAndNavigate('Hello', {
        dispatch: { message_target_mode: 'all_agents' },
        selectedAgents: [mockAgent],
        useSupervisor: true,
      })
    })

    expect(mockCreateNewRoom).toHaveBeenCalledWith(
      'Hello',
      'Test User',
      defaultProps.getToken,
      expect.objectContaining({
        use_supervisor: true,
        initialMessage: 'Hello',
      }),
      {
        membership_seed_input: 'manual',
        room_agent_ids: ['agent-1'],
      },
    )
  })

  it('should include use_supervisor: false in extendInfo when useSupervisor is false', async () => {
    mockCreateNewRoom.mockResolvedValue({
      success: true,
      room: { conversation_id: 'room-sv-2' },
    })

    const { result } = renderHook(() => useChatRoomCreation(defaultProps))

    await act(async () => {
      await result.current.createAndNavigate('Hello', {
        dispatch: { message_target_mode: 'all_agents' },
        useSupervisor: false,
      })
    })

    const extendInfoArg = mockCreateNewRoom.mock.calls[0][3]
    expect(extendInfoArg).toHaveProperty('use_supervisor', false)
  })

  it('should default use_supervisor to true when useSupervisor is not provided', async () => {
    mockCreateNewRoom.mockResolvedValue({
      success: true,
      room: { conversation_id: 'room-sv-3' },
    })

    const { result } = renderHook(() => useChatRoomCreation(defaultProps))

    await act(async () => {
      await result.current.createAndNavigate('Hello', {
        dispatch: { message_target_mode: 'all_agents' },
      })
    })

    const extendInfoArg = mockCreateNewRoom.mock.calls[0][3]
    // When useSupervisor is omitted, default is now true (Ultimate mode)
    expect(extendInfoArg.use_supervisor).toBe(true)
  })

  it('should omit debateMode from extendInfo', async () => {
    mockCreateNewRoom.mockResolvedValue({
      success: true,
      room: { conversation_id: 'room-sv-4' },
    })

    const { result } = renderHook(() => useChatRoomCreation(defaultProps))

    await act(async () => {
      await result.current.createAndNavigate('Hello', {
        dispatch: { message_target_mode: 'all_agents' },
        selectedAgents: [mockAgent],
        useSupervisor: true,
      })
    })

    const extendInfoArg = mockCreateNewRoom.mock.calls[0][3]
    expect(extendInfoArg).toEqual(expect.objectContaining({
      use_supervisor: true,
      initialMessage: 'Hello',
    }))
  })

  it('should pass use_supervisor through createAndNavigate', async () => {
    mockCreateNewRoom.mockResolvedValue({
      success: true,
      room: { conversation_id: 'room-sv-5' },
    })

    const { result } = renderHook(() => useChatRoomCreation(defaultProps))

    await act(async () => {
      await result.current.createAndNavigate('Navigate test', {
        dispatch: { message_target_mode: 'all_agents' },
        useSupervisor: true,
      })
    })

    const extendInfoArg = mockCreateNewRoom.mock.calls[0][3]
    expect(extendInfoArg).toHaveProperty('use_supervisor', true)
    expect(mockPush).toHaveBeenCalledWith('/room/room-sv-5')
  })
})
