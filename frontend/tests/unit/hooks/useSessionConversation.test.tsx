import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, renderHook, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import type { ReactNode } from 'react'
import { ApiError } from '@/lib/api-client'

type StepsQuery = { limit?: number; since?: string }

const api = vi.hoisted(() => ({ getSessionRecord: vi.fn(), getSessionSteps: vi.fn() }))
vi.mock('@/lib/api/session', () => api)
vi.mock('@/lib/auth', () => {
  const getToken = async () => null
  return { useAuth: () => ({ getToken }) }
})
vi.mock('sonner', () => ({ toast: { error: vi.fn() } }))

import { toast } from 'sonner'
import { useSessionConversation } from '@/hooks/useSessionConversation'

const id = (index: number) => `cr-${index}`
const message = (index: number) => ({ step_id: id(index), state: 'completed', questions: [] })

let messages: { step_id: string }[] = []
let waiting: string | null = null

/** The backend's read: the newest `limit`, or from the message `since`. */
function read(query?: StepsQuery) {
  const from = query?.since === undefined ? Math.max(0, messages.length - (query?.limit ?? messages.length))
    : messages.findIndex(item => item.step_id === query.since)
  if (from < 0) throw new ApiError(404, 'Step not found', { detail: { code: 'step_not_found' } })
  return { session_id: 'sess-1', steps: messages.slice(from), total_steps: messages.length }
}

const asked = () => api.getSessionSteps.mock.calls.map(call => call[3] ?? 'all')

function open(options: { all?: boolean; message?: string | null; removing?: boolean } = {}) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const wrapper = ({ children }: { children: ReactNode }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>
  const initialProps = { removing: false, all: false, message: null as string | null, ...options }
  const view = renderHook(props => useSessionConversation('sess-1', props), { wrapper, initialProps })
  const loaded = () => view.result.current.sessionSteps.map(step => step.step_id)
  const set = (props: Partial<typeof initialProps>) => view.rerender({ ...initialProps, ...props })
  return { ...view, loaded, set }
}

const poll = () => act(async () => { await vi.advanceTimersByTimeAsync(4_100) })

beforeEach(() => {
  vi.useFakeTimers({ shouldAdvanceTime: true })
  messages = Array.from({ length: 120 }, (_, index) => message(index))
  waiting = null
  api.getSessionRecord.mockImplementation(async () => ({
    session_id: 'sess-1', state: 'working', status: 'open', waiting_question: waiting && { question_id: 'q', step_id: waiting },
  }))
  api.getSessionSteps.mockImplementation(async (_id: string, _token: unknown, _signal: unknown, query?: StepsQuery) => read(query))
})
afterEach(() => {
  vi.useRealTimers()
  vi.clearAllMocks()
})

describe('messages the page must show', () => {
  it('keeps every loaded message when the record names one that the messages do not have yet', async () => {
    const newest = read({ limit: 50 })
    messages = [...messages, message(120)]
    waiting = id(120)
    api.getSessionSteps.mockImplementationOnce(async () => newest)
    const { result, loaded } = open()

    await waitFor(() => expect(asked()).toEqual([{ limit: 50 }, { since: id(120) }]))
    await waitFor(() => expect(result.current.steps.isSuccess).toBe(true))
    expect(loaded()).toEqual(newest.steps.map(step => step.step_id))

    await poll()
    expect(loaded().at(-1)).toBe(id(120))
    expect(loaded()[0]).toBe(id(70))
  })

  it.each([
    ['the linked one', { message: id(60) }, null],
    ['the held one', {}, id(60)],
  ])('reads back to %s when it is older than the newest 50', async (_name, options, held) => {
    waiting = held
    const { loaded } = open(options)

    await waitFor(() => expect(loaded()[0]).toBe(id(60)))
    expect(loaded()).toHaveLength(60)
    expect(asked()).toEqual([{ limit: 50 }, { since: id(60) }])
    await poll()
    expect(asked().at(-1)).toEqual({ since: id(60) })
    expect(loaded()).toHaveLength(60)
  })

  it.each([
    ['the linked one first', id(10), id(40), [{ since: id(10) }]],
    ['the held one first', id(40), id(10), [{ since: id(40) }, { since: id(10) }]],
  ])('shows both, with %s', async (_name, linked, held, more) => {
    waiting = held
    const { loaded } = open({ message: linked })

    await waitFor(() => expect(loaded()[0]).toBe(id(10)))
    expect(asked()).toEqual([{ limit: 50 }, ...more])
  })

  it('asks once for a message that does not exist, and says nothing', async () => {
    const { result, loaded } = open({ message: 'wrong' })
    await waitFor(() => expect(loaded()).toHaveLength(50))
    await poll()

    expect(asked()).toEqual([{ limit: 50 }, { since: 'wrong' }, { since: id(70) }])
    expect(result.current.steps.isError).toBe(false)
    expect(toast.error).not.toHaveBeenCalled()
  })

  it('asks again for a message that a failed read did not bring', async () => {
    waiting = id(60)
    api.getSessionSteps
      .mockImplementationOnce(async () => read({ limit: 50 }))
      .mockRejectedValueOnce(new ApiError(503, 'unavailable'))
    const { loaded } = open()
    // The messages that did come are kept.
    await waitFor(() => expect(loaded()).toHaveLength(50))
    await poll()

    await waitFor(() => expect(loaded()[0]).toBe(id(60)))
  })
})

describe('all messages, while find or the Files tab needs them', () => {
  it('reads them once, also when asked before the first read ends', async () => {
    const { result, loaded } = open({ all: true })
    expect(result.current.allLoaded).toBe(false)

    await waitFor(() => expect(loaded()).toHaveLength(120))
    expect(asked()).toEqual([{ limit: 50 }, 'all'])
    expect(result.current.allLoaded).toBe(true)
  })

  it('reads nothing more when the first read brought all', async () => {
    messages = messages.slice(0, 30)
    const { result, loaded } = open({ all: true })
    await waitFor(() => expect(loaded()).toHaveLength(30))
    expect(result.current.allLoaded).toBe(true)
    expect(asked()).toEqual([{ limit: 50 }])
  })

  it('waits for a delete that runs', async () => {
    const { loaded, set } = open()
    await waitFor(() => expect(loaded()).toHaveLength(50))
    set({ all: true, removing: true })
    await poll()
    expect(asked()).toEqual([{ limit: 50 }])

    set({ all: true })
    await waitFor(() => expect(loaded()).toHaveLength(120))
  })

  it('says when they cannot load, keeps the loaded ones, and reads again only on Retry', async () => {
    const { result, loaded, set } = open()
    await waitFor(() => expect(loaded()).toHaveLength(50))
    api.getSessionSteps.mockRejectedValueOnce(new ApiError(503, 'unavailable'))
    set({ all: true })

    await waitFor(() => expect(result.current.allFailed).toBe(true))
    expect(toast.error).not.toHaveBeenCalled()
    await poll()
    expect(loaded()).toHaveLength(50)
    expect(asked()).toEqual([{ limit: 50 }, 'all', { since: id(70) }])

    act(() => result.current.retryAll())
    await waitFor(() => expect(loaded()).toHaveLength(120))
    expect(result.current.allFailed).toBe(false)
  })
})

it('reads the messages on opening, however fresh the ones another view left', async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } })
  const wrapper = ({ children }: { children: ReactNode }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>
  const props = { removing: false, all: false, message: null }
  const first = renderHook(() => useSessionConversation('sess-1', props), { wrapper })
  await waitFor(() => expect(first.result.current.sessionSteps).toHaveLength(50))
  const second = renderHook(() => useSessionConversation('sess-1', props), { wrapper })

  await waitFor(() => expect(asked()).toHaveLength(2))
  expect(second.result.current.sessionSteps).toHaveLength(50)
})
