import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { renderHook, act, cleanup } from '@testing-library/react'

let mockConnectFn: ReturnType<typeof vi.fn>
let mockDisconnectFn: ReturnType<typeof vi.fn>
let mockIsConnectedFn: ReturnType<typeof vi.fn>
let capturedOptions: Record<string, unknown>

vi.mock('@/lib/api/sse', () => {
  return {
    SSEConnection: vi.fn().mockImplementation((options: Record<string, unknown>) => {
      capturedOptions = options
      return {
        connect: mockConnectFn,
        disconnect: mockDisconnectFn,
        isConnected: mockIsConnectedFn,
      }
    }),
  }
})

import { HIDDEN_PAUSE_MS, useRoomSSE } from '@/hooks/useRoomSSE'
import { recentLogs } from '@/lib/log'
import { setTabHidden } from '../../utils/tab-visibility'

describe('useRoomSSE', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    capturedOptions = {}
    mockConnectFn = vi.fn().mockResolvedValue(undefined)
    mockDisconnectFn = vi.fn()
    mockIsConnectedFn = vi.fn().mockReturnValue(false)
  })

  afterEach(() => {
    cleanup()
  })

  it('should start disconnected', () => {
    const { result } = renderHook(() =>
      useRoomSSE({ conversationId: 'room-1' })
    )
    expect(result.current.connected).toBe(false)
  })

  it('should connect when conversationId is set', async () => {
    renderHook(() =>
      useRoomSSE({ conversationId: 'room-1' })
    )
    await vi.waitFor(() => {
      expect(mockConnectFn).toHaveBeenCalled()
    })
  })

  it('should not connect when conversationId is empty', () => {
    renderHook(() =>
      useRoomSSE({ conversationId: '' })
    )
    expect(mockConnectFn).not.toHaveBeenCalled()
  })

  it('should pass conversationId to SSEConnection options', async () => {
    renderHook(() =>
      useRoomSSE({ conversationId: 'room-42' })
    )
    await vi.waitFor(() => {
      expect(capturedOptions.conversationId).toBe('room-42')
    })
  })

  it('should set connected=true when onOpen fires', async () => {
    const { result } = renderHook(() =>
      useRoomSSE({ conversationId: 'room-1' })
    )
    await vi.waitFor(() => {
      expect(capturedOptions.onOpen).toBeDefined()
    })

    act(() => {
      ;(capturedOptions.onOpen as () => void)()
    })

    expect(result.current.connected).toBe(true)
  })

  it('should set connected=false when onError fires', async () => {
    const { result } = renderHook(() =>
      useRoomSSE({ conversationId: 'room-1' })
    )
    await vi.waitFor(() => {
      expect(capturedOptions.onError).toBeDefined()
    })

    act(() => (capturedOptions.onOpen as () => void)())
    expect(result.current.connected).toBe(true)
    act(() => {
      ;(capturedOptions.onError as (e: Event) => void)(new Event('error'))
    })

    expect(result.current.connected).toBe(false)
  })

  it('should set connected=false when onClose fires', async () => {
    const { result } = renderHook(() =>
      useRoomSSE({ conversationId: 'room-1' })
    )
    await vi.waitFor(() => {
      expect(capturedOptions.onOpen).toBeDefined()
    })

    act(() => {
      ;(capturedOptions.onOpen as () => void)()
    })
    expect(result.current.connected).toBe(true)

    act(() => {
      ;(capturedOptions.onClose as () => void)()
    })
    expect(result.current.connected).toBe(false)
  })

  it('should return the async onMessage result so the production SSE reader preserves order', async () => {
    let release: (() => void) | undefined
    const pending = new Promise<void>((resolve) => { release = resolve })
    const onMessage = vi.fn().mockReturnValue(pending)
    renderHook(() =>
      useRoomSSE({ conversationId: 'room-1', onMessage })
    )
    await vi.waitFor(() => {
      expect(capturedOptions.onMessage).toBeDefined()
    })

    const msg = { type: 'heartbeat', conversation_id: 'room-1', timestamp: new Date().toISOString() }
    const result = (capturedOptions.onMessage as (m: unknown) => Promise<void>)(msg)

    expect(onMessage).toHaveBeenCalledWith(msg)
    expect(result).toBe(pending)
    release?.()
    await result
  })

  it('should disconnect on unmount', async () => {
    const { unmount } = renderHook(() =>
      useRoomSSE({ conversationId: 'room-1' })
    )
    await vi.waitFor(() => {
      expect(mockConnectFn).toHaveBeenCalled()
    })

    unmount()
    expect(mockDisconnectFn).toHaveBeenCalled()
  })

  it('should reconnect when conversationId changes', async () => {
    const { rerender } = renderHook(
      (props: { conversationId: string }) =>
        useRoomSSE({ conversationId: props.conversationId }),
      { initialProps: { conversationId: 'room-1' } }
    )
    await vi.waitFor(() => {
      expect(mockConnectFn).toHaveBeenCalledTimes(1)
    })

    rerender({ conversationId: 'room-2' })
    await vi.waitFor(() => {
      expect(mockConnectFn).toHaveBeenCalledTimes(2)
    })
  })

  it('logs its own event when connect() rejects, apart from the connection event', async () => {
    mockConnectFn.mockRejectedValueOnce(new Error('Network down'))

    const { result } = renderHook(() =>
      useRoomSSE({ conversationId: 'hook-log-room' })
    )

    const hookLogs = () => recentLogs().filter((entry) => entry.fields.conversation_id === 'hook-log-room')
    await vi.waitFor(() => {
      expect(hookLogs()).not.toEqual([])
    })
    expect(result.current.connected).toBe(false)
    const events = hookLogs()
    expect(events.map((entry) => [entry.event, entry.level])).toEqual([
      ['room_sse_connect_failed', 'error'],
    ])
    expect(events[0].fields.error).toMatchObject({ name: 'Error' })
    expect(JSON.stringify(events[0])).not.toContain('Network down')
  })

  describe('while the tab is hidden', () => {
    beforeEach(() => {
      vi.useFakeTimers()
    })

    afterEach(() => {
      cleanup()
      setTabHidden(false)
      vi.useRealTimers()
    })

    const setHidden = (hidden: boolean) => act(() => setTabHidden(hidden))
    const wait = (ms: number) => act(() => { vi.advanceTimersByTime(ms) })
    const open = (props = { conversationId: 'room-1' }) => {
      const view = renderHook((current: typeof props) => useRoomSSE(current), { initialProps: props })
      if (!document.hidden) act(() => (capturedOptions.onOpen as () => void)())
      return view
    }

    it('keeps the connection on a quick switch away and back', () => {
      const { result } = open()
      setHidden(true)
      wait(HIDDEN_PAUSE_MS - 1)
      setHidden(false)
      wait(60_000)
      expect(mockDisconnectFn).not.toHaveBeenCalled()
      expect(mockConnectFn).toHaveBeenCalledTimes(1)
      expect(result.current.connected).toBe(true)
    })

    it('gives the connection up after the delay, without an error or a retry, and connects again when shown', () => {
      const { result } = open()
      act(() => (capturedOptions.onError as (e: Event) => void)(new Event('error')))
      setHidden(true)
      wait(HIDDEN_PAUSE_MS)
      expect(mockDisconnectFn).toHaveBeenCalled()
      expect(result.current).toMatchObject({ connected: false, paused: true })
      expect(vi.getTimerCount()).toBe(0)

      setHidden(false)
      expect(mockConnectFn).toHaveBeenCalledTimes(2)
      expect(result.current.paused).toBe(false)
    })

    it('stops waiting to retry a connection that failed for good', () => {
      open()
      act(() => (capturedOptions.onClose as (reason: string) => void)('permanent-failure'))
      setHidden(true)
      wait(HIDDEN_PAUSE_MS)
      expect(vi.getTimerCount()).toBe(0)
      wait(60_000)
      expect(mockConnectFn).toHaveBeenCalledTimes(1)
    })

    it('does not connect for a gap recovery that comes late, but takes the fresh snapshot when shown', () => {
      const { result } = open()
      setHidden(true)
      wait(HIDDEN_PAUSE_MS)
      act(() => result.current.reconnectWithSnapshot())
      expect(mockConnectFn).toHaveBeenCalledTimes(1)

      setHidden(false)
      expect(mockConnectFn).toHaveBeenCalledTimes(2)
      expect(capturedOptions.snapshot).toBe(true)
    })

    it('does not connect a tab opened in the background until it is shown', () => {
      setTabHidden(true)
      open()
      wait(60_000)
      expect(mockConnectFn).not.toHaveBeenCalled()
      setHidden(false)
      expect(mockConnectFn).toHaveBeenCalledTimes(1)
    })

    it.each([
      ['before the pause', 1],
      ['during the pause', HIDDEN_PAUSE_MS],
    ])('leaves nothing behind when the chat is left %s', (_when, ms) => {
      const { unmount } = open()
      setHidden(true)
      wait(ms)
      unmount()
      expect(mockDisconnectFn).toHaveBeenCalled()
      expect(vi.getTimerCount()).toBe(0)

      setTabHidden(false)
      setTabHidden(true)
      expect(vi.getTimerCount()).toBe(0)
      expect(mockConnectFn).toHaveBeenCalledTimes(1)
    })
  })
})
