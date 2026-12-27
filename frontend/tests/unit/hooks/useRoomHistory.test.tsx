import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, renderHook, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import type { ReactNode } from 'react'

const listRoomHistory = vi.fn()
vi.mock('@/lib/api/room', () => ({ listRoomHistory: (...args: unknown[]) => listRoomHistory(...args) }))

import { useRoomHistory } from '@/hooks/useRoomHistory'
import { roomHistoryQueryKey } from '@/lib/room-history-query'

afterEach(cleanup)

describe('useRoomHistory', () => {
  it('shares the chat-history cache key', async () => {
    listRoomHistory.mockResolvedValue({ items: [{ conversation_id: 'r', title: 'T', last_activity_at: '2026-10-10T00:00:00Z', is_pinned: false, pin_order: null, status: 'awaiting_input' }] })
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const wrapper = ({ children }: { children: ReactNode }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>
    const { result } = renderHook(() => useRoomHistory({ userId: 'u', enabled: true }), { wrapper })
    await waitFor(() => expect(result.current.isSuccess).toBe(true))
    expect(client.getQueryData(roomHistoryQueryKey('u'))).toEqual(result.current.data)
  })

  it.each([
    ['every 10 s while a chat is active', 'processing', 10_000],
    ['every 30 s else, for a chat that another window starts', 'idle', 30_000],
  ])('reads %s', async (_name, status, every) => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    try {
      listRoomHistory.mockReset().mockResolvedValue({ items: [{ conversation_id: 'r', status }] })
      const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
      const wrapper = ({ children }: { children: ReactNode }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>
      const { result } = renderHook(() => useRoomHistory({ userId: 'u', enabled: true }), { wrapper })
      await waitFor(() => expect(result.current.isSuccess).toBe(true))
      await vi.advanceTimersByTimeAsync(every - 1_000)
      expect(listRoomHistory).toHaveBeenCalledTimes(1)
      await vi.advanceTimersByTimeAsync(2_000)
      expect(listRoomHistory).toHaveBeenCalledTimes(2)
    } finally {
      vi.useRealTimers()
    }
  })
})
