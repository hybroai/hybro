import type { ReactNode } from 'react'
import { onlineManager, QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, renderHook, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

const api = vi.hoisted(() => ({ listSessions: vi.fn(), listRoomHistory: vi.fn() }))
vi.mock('@/lib/api/session', () => ({ listSessions: api.listSessions }))
vi.mock('@/lib/api/room', () => ({ listRoomHistory: api.listRoomHistory }))

import { useNotifications } from '@/hooks/useNotifications'

const session = (id: string, state: string, at = '2026-12-26T09:00:00Z') => ({ session_id: id, state, last_activity_at: at })
const room = (id: string, status: string, at = '2026-12-26T09:00:00Z') => ({ conversation_id: id, status, last_activity_at: at })
const setSessions = (...sessions: unknown[]) => api.listSessions.mockImplementation(async () => ({ sessions }))
const setRooms = (...items: unknown[]) => api.listRoomHistory.mockImplementation(async () => ({ items }))

function show(retry: false | number = false) {
  const client = new QueryClient({ defaultOptions: { queries: { retry } } })
  const wrapper = ({ children }: { children: ReactNode }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>
  return { client, ...renderHook(() => useNotifications({ userId: 'u', enabled: true }), { wrapper }) }
}

beforeEach(() => {
  setSessions()
  setRooms()
})

describe('useNotifications', () => {
  it('counts one for each session that a rule holds and each chat that waits for an answer', async () => {
    setSessions(session('a', 'waiting_on_owner'), session('b', 'working'), session('c', 'waiting_on_owner'), session('d', 'completed'))
    setRooms(room('x', 'awaiting_input'), room('y', 'idle'))
    const { result } = show()
    await waitFor(() => expect(result.current.count).toBe(3))
  })

  it('counts a question of Hybro Chat once, as its chat', async () => {
    setSessions(session('of-chat', 'waiting_on_client'))
    setRooms(room('x', 'awaiting_input'))
    const { result } = show()
    await waitFor(() => expect(result.current.approvals).toEqual([]))
    await waitFor(() => expect(result.current.count).toBe(1))
  })

  it('counts a chat whose message a rule holds once, as its session', async () => {
    setSessions(session('of-chat', 'waiting_on_owner'))
    setRooms(room('x', 'processing'))
    const { result } = show()
    await waitFor(() => expect(result.current.count).toBe(1))
    await waitFor(() => expect(result.current.questions).toEqual([]))
    expect(result.current.count).toBe(1)
  })

  it('is 0 before the lists are there', () => {
    expect(show().result.current).toEqual({ approvals: undefined, questions: undefined, count: 0, readAt: 0 })
  })

  it.each([
    ['sessions', () => api.listSessions.mockRejectedValue(new Error('down'))],
    ['chats', () => api.listRoomHistory.mockRejectedValue(new Error('down'))],
  ])('gives the number of the other list when the %s fail', async (_name, fail) => {
    setSessions(session('a', 'waiting_on_owner'))
    setRooms(room('x', 'awaiting_input'))
    fail()
    const { result } = show()
    await waitFor(() => expect(result.current.count).toBe(1))
  })

  it('keeps the number over a read that fails', async () => {
    setSessions(session('a', 'waiting_on_owner'))
    const { client, result } = show()
    await waitFor(() => expect(result.current.count).toBe(1))
    api.listSessions.mockRejectedValue(new Error('down'))
    await act(async () => { await client.refetchQueries() })
    expect(result.current.count).toBe(1)
  })

  it('does not know the lists from the first failure on, while the read is tried again', async () => {
    const { client, result } = show(3)
    await waitFor(() => expect(result.current.readAt).toBeGreaterThan(0))
    api.listSessions.mockRejectedValue(new Error('down'))
    act(() => { void client.refetchQueries() })
    await waitFor(() => expect(result.current.readAt).toBe(0))
  })

  it('does not know the lists while the browser is offline', async () => {
    const { client, result } = show()
    await waitFor(() => expect(result.current.readAt).toBeGreaterThan(0))
    try {
      act(() => {
        onlineManager.setOnline(false)
        void client.refetchQueries()
      })
      await waitFor(() => expect(result.current.readAt).toBe(0))
    } finally {
      onlineManager.setOnline(true)
    }
  })

  it('knows when both lists were last read, and forgets it when a read fails', async () => {
    const before = Date.now()
    const { client, result } = show()
    await waitFor(() => expect(result.current.readAt).toBeGreaterThanOrEqual(before))
    api.listRoomHistory.mockRejectedValue(new Error('down'))
    await act(async () => { await client.refetchQueries() })
    await waitFor(() => expect(result.current.readAt).toBe(0))
    setRooms()
    await act(async () => { await client.refetchQueries() })
    await waitFor(() => expect(result.current.readAt).toBeGreaterThanOrEqual(before))
  })
})
