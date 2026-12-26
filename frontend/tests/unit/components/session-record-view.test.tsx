import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '../../utils/test-utils'
import { render as renderPlain } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { useState } from 'react'
import { toast } from 'sonner'
import { ApiError } from '@/lib/api-client'

const api = vi.hoisted(() => ({
  record: {
    session_id: 'sess-1',
    state: 'waiting_on_owner',
    paused_agent_id: 'agent-1',
    reason: null,
    agents: [{ agent_id: 'agent-1', name: 'Travel Planner Agent' }],
    opened_at: '2026-10-14T09:00:00Z',
    last_activity_at: '2026-10-14T09:05:00Z',
    client_label: 'Buyer agent',
    client: { client_id: 'no_token', name: 'No token', has_token: false },
    title: 'Generate a travel plan',
    status: 'open',
    conversation_id: null,
    closed_at: null,
    waiting_question: {
      question_id: 'int-1',
      step_id: 'cr-1',
      asked_at: '2026-10-14T09:00:00Z',
      text: 'Allow this call to Travel Planner Agent - Trip planning?\n\nGenerate a travel plan',
    },
  } as Record<string, unknown>,
  steps: [] as Record<string, unknown>[],
  getSessionRecord: vi.fn(),
  getSessionSteps: vi.fn(),
  closeSession: vi.fn(async (id: string) => ({ session_id: id, status: 'closed' })),
  deleteSession: vi.fn(async (id: string): Promise<unknown> => ({ session_id: id, status: 'deleted' })),
  answerSessionQuestion: vi.fn(),
  replace: vi.fn(),
}))

vi.mock('@/lib/api/session', () => ({
  getSessionRecord: api.getSessionRecord,
  getSessionSteps: api.getSessionSteps,
  closeSession: api.closeSession,
  deleteSession: api.deleteSession,
  answerSessionQuestion: api.answerSessionQuestion,
}))
const files = vi.hoisted(() => ({ fetchRoomFileBlob: vi.fn() }))
vi.mock('@/lib/api/files', () => files)
vi.mock('next/navigation', () => ({ useRouter: () => ({ replace: api.replace }) }))
vi.mock('@/lib/auth', () => ({ useAuth: () => ({ getToken: async () => null }) }))
vi.mock('sonner', () => ({ toast: { error: vi.fn(), success: vi.fn() } }))
vi.mock('next/link', () => ({
  default: ({ children, href, ...props }: React.ComponentProps<'a'>) => <a href={String(href)} {...props}>{children}</a>,
}))

import { SessionRecordView } from '@/components/sessions/session-record-view'
import { SESSION_LIST_QUERY_STORAGE_KEY } from '@/lib/session-list-state'

// A test that changes the record gets the default back before the next one,
// even when its assertions fail.
const DEFAULT_RECORD = { ...api.record }

function question(overrides: Record<string, unknown> = {}) {
  return {
    question_id: 'int-1',
    asked_by: 'system',
    prompt_type: 'approval',
    asked_at: '2026-10-14T09:00:00Z',
    items: [{ label: null, text: 'Allow this call to Travel Planner Agent - Trip planning?' }],
    outcome: 'pending',
    resolved_at: null,
    answers: [],
    answered_by: null,
    answered_by_client_id: null,
    ...overrides,
  }
}

// What an agent asked, as a recorded Question shows it.
const AGENT_ASKED = { asked_by: 'agent', prompt_type: 'information', items: [{ label: 'Destination', text: 'Which destination?' }] }

function step(overrides: Record<string, unknown> = {}) {
  return {
    step_id: 'cr-1',
    client_id: 'no_token',
    prompt: 'Generate a travel plan',
    files: [],
    agent_id: 'agent-1',
    agent_name: 'Travel Planner Agent',
    skill: 'Trip planning',
    chosen_by: 'named',
    state: 'waiting_on_owner',
    reason: null,
    agent_message: null,
    result: null,
    reply_files: [],
    sent_at: '2026-10-14T09:00:00Z',
    started_at: '2026-10-14T09:00:01Z',
    finished_at: null,
    duration_ms: null,
    questions: [question()],
    ...overrides,
  }
}

const NEXT_QUESTION = {
  question_id: 'int-2',
  step_id: 'cr-2',
  asked_at: '2026-10-14T09:00:01Z',
  text: 'Allow this call to Hotel Agent?\n\nBook a hotel',
}

function settledAt(overrides: Record<string, unknown>) {
  return step({ finished_at: '2026-10-14T09:02:00Z', ...overrides })
}

type StepsQuery = { limit?: number; since?: string }

// The backend's steps read over the in-test list: the newest `limit`, or from
// the step `since`, which is step_not_found when the list has no such step.
function stepsPage(id: string, options?: StepsQuery) {
  const all = api.steps
  let steps = all
  if (options?.limit !== undefined) {
    steps = all.slice(Math.max(0, all.length - options.limit))
  } else if (options?.since !== undefined) {
    const index = all.findIndex(item => item.step_id === options.since)
    if (index < 0) {
      throw new ApiError(404, 'Step not found', { detail: { code: 'step_not_found', message: 'Step not found', step_id: options.since } })
    }
    steps = all.slice(index)
  }
  return { session_id: id, steps, total_steps: all.length }
}

beforeEach(() => {
  api.record = { ...DEFAULT_RECORD }
  api.steps = [step()]
  api.getSessionRecord.mockImplementation(async () => api.record)
  api.getSessionSteps.mockImplementation(async (id: string, _token: unknown, _signal: unknown, options?: StepsQuery) => stepsPage(id, options))
  api.answerSessionQuestion.mockImplementation(async (session_id: string, question_id: string, answer: string) => {
    api.record = { ...api.record, state: 'working', waiting_question: null }
    return { session_id, question_id, answer, status: 'accepted' }
  })
})

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('SessionRecordView', () => {
  it('shows the ticket title, the record in plain words, and the question card at the end', async () => {
    render(<SessionRecordView sessionId="sess-1" />)

    expect(await screen.findByRole('heading', { level: 1, name: 'Generate a travel plan' })).toBeInTheDocument()
    const record = await screen.findByRole('list', { name: 'Session record' })
    expect(within(record).getByText('No token')).toBeInTheDocument()
    expect(within(record).getByText('asked Travel Planner Agent')).toBeInTheDocument()
    expect(within(record).getByText('need your answer below')).toBeInTheDocument()
    // The question itself is only in the card, not repeated in the record.
    expect(within(record).queryByText(/Allow this call/)).toBeNull()
    const card = await screen.findByRole('region', { name: 'Your check rule needs your approval' })
    const asked = within(card).getByText(/^Allow this call to Travel Planner Agent - Trip planning\?/)
    expect(asked.textContent).toBe('Allow this call to Travel Planner Agent - Trip planning?\n\nGenerate a travel plan')
    // A long prompt scrolls inside the card, so both buttons stay in view.
    expect(asked).toHaveClass('overflow-y-auto')
    expect(asked).toHaveAttribute('tabindex', '0')
    expect(screen.queryByRole('textbox', { name: /message/i })).toBeNull()
    expect(document.body.textContent).not.toMatch(/[\u4e00-\u9fff]/)
  })

  it('shows each registered agent\'s own avatar and a generic one for the external client', async () => {
    api.steps = [step({ questions: [question(AGENT_ASKED)] })]
    render(<SessionRecordView sessionId="sess-1" />)
    const record = await screen.findByRole('list', { name: 'Session record' })
    const [clientEntry, agentEntry] = within(record).getAllByRole('listitem').filter(item => item.firstElementChild?.hasAttribute('data-avatar'))

    expect(clientEntry.querySelector('[data-avatar]')).toHaveAttribute('data-avatar', 'external-agent')
    expect(clientEntry.querySelector('img')).toBeNull()
    expect(agentEntry.querySelector('[data-avatar]')).toHaveAttribute('data-avatar', 'agent-1')
    expect(agentEntry.querySelector('img')?.getAttribute('src')).toMatch(/^data:image\/svg\+xml/)
  })

  it('shows session details in the side panel', async () => {
    render(<SessionRecordView sessionId="sess-1" />)
    const panel = await screen.findByRole('complementary', { name: 'Details' })
    expect(within(panel).getByText('Needs approval')).toBeInTheDocument()
    expect(within(panel).getByText('No token')).toBeInTheDocument()
    expect(within(panel).getByText('Client label')).toBeInTheDocument()
    expect(within(panel).getByTitle('Name the client gave; not verified')).toHaveTextContent('Buyer agent')
    expect(within(panel).getByText('Travel Planner Agent')).toBeInTheDocument()
    expect(within(panel).getByText('sess-1')).toBeInTheDocument()
    expect(within(panel).getByRole('button', { name: 'Copy session ID' })).toBeInTheDocument()
    for (const label of ['Status', 'Client', 'Created', 'Updated', 'Requests']) {
      expect(within(panel).getByText(label)).toBeInTheDocument()
    }
  })

  it('names a client without a label by its name', async () => {
    const saved = api.record
    api.record = { ...saved, client_label: null, client: { client_id: 'client_ci', name: 'CI bot', has_token: true } }
    render(<SessionRecordView sessionId="sess-1" />)
    const panel = await screen.findByRole('complementary', { name: 'Details' })
    expect(within(panel).getByText('CI bot')).toBeInTheDocument()
    expect(within(panel).queryByText('Client label')).toBeNull()
    api.record = saved
  })

  it('returns to the list view the owner came from', async () => {
    window.sessionStorage.setItem(SESSION_LIST_QUERY_STORAGE_KEY, 'status=waiting_on_owner')
    render(<SessionRecordView sessionId="sess-1" />)
    await waitFor(() => expect(screen.getByRole('link', { name: 'Inbox' })).toHaveAttribute('href', '/sessions?status=waiting_on_owner'))
    window.sessionStorage.removeItem(SESSION_LIST_QUERY_STORAGE_KEY)
  })

  it.each([
    ['Approve', 'approve'],
    ['Reject', 'refuse'],
  ])('answers a check rule with %s', async (button, answer) => {
    render(<SessionRecordView sessionId="sess-1" />)
    fireEvent.click(await screen.findByRole('button', { name: button }))

    await waitFor(() => expect(api.answerSessionQuestion).toHaveBeenCalledWith('sess-1', 'int-1', answer, expect.any(Function)))
    await waitFor(() => expect(screen.queryByTestId('hitl-response-bar')).toBeNull())
    expect(api.answerSessionQuestion).toHaveBeenCalledTimes(1)
  })

  it('asks the next question once the first is answered', async () => {
    api.answerSessionQuestion.mockImplementationOnce(async () => {
      api.record = { ...api.record, waiting_question: NEXT_QUESTION }
    })
    render(<SessionRecordView sessionId="sess-1" />)
    fireEvent.click(await screen.findByRole('button', { name: 'Approve' }))

    expect(await screen.findByText(/^Allow this call to Hotel Agent\?/)).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Reject' }))
    await waitFor(() => expect(api.answerSessionQuestion).toHaveBeenLastCalledWith('sess-1', 'int-2', 'refuse', expect.any(Function)))
  })

  it('moves the focus to the answered step when no question is left', async () => {
    api.steps = [step(), step({ step_id: 'cr-2' })]
    render(<SessionRecordView sessionId="sess-1" />)
    const approve = await screen.findByRole('button', { name: 'Approve' })
    approve.focus()
    fireEvent.click(approve)

    await waitFor(() => expect(screen.queryByTestId('hitl-response-bar')).toBeNull())
    expect(screen.getByRole('list', { name: 'Session record' }).children[0]).toHaveFocus()
    expect(document.activeElement).toHaveAccessibleName(/^No token asked Travel Planner Agent/)
  })

  it('reads the record and the steps once after an answer, however slow the record is', async () => {
    render(<SessionRecordView sessionId="sess-1" />)
    const approve = await screen.findByRole('button', { name: 'Approve' })
    await screen.findByRole('list', { name: 'Session record' })
    const after = <T,>(ms: number, read: () => T) => new Promise<T>(resolve => { setTimeout(() => resolve(read()), ms) })
    api.getSessionRecord.mockClear().mockImplementation(() => after(40, () => api.record))
    api.getSessionSteps.mockClear().mockImplementation((id: string, _token: unknown, _signal: unknown, options?: StepsQuery) => after(10, () => stepsPage(id, options)))
    fireEvent.click(approve)

    await waitFor(() => expect(screen.queryByTestId('hitl-response-bar')).toBeNull())
    expect(api.getSessionRecord).toHaveBeenCalledTimes(1)
    expect(api.getSessionSteps).toHaveBeenCalledTimes(1)
  })

  it('keeps the second answer in mind when the first one fails late', async () => {
    let fail = () => {}
    api.answerSessionQuestion.mockImplementationOnce(() => new Promise<void>((_, reject) => {
      fail = () => reject(new ApiError(503, 'Service Unavailable'))
    }))
    let save = () => {}
    api.answerSessionQuestion.mockImplementationOnce(() => new Promise<void>(resolve => {
      save = () => {
        api.record = { ...api.record, waiting_question: null }
        resolve()
      }
    }))
    api.steps = [step(), step({ step_id: 'cr-2' })]
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    renderPlain(<QueryClientProvider client={client}><SessionRecordView sessionId="sess-1" /></QueryClientProvider>)
    fireEvent.click(await screen.findByRole('button', { name: 'Approve' }))
    api.record = { ...api.record, waiting_question: NEXT_QUESTION }
    await act(async () => { await client.invalidateQueries() })
    await screen.findByText(/^Allow this call to Hotel Agent\?/)
    const approve = screen.getByRole('button', { name: 'Approve' })
    approve.focus()
    fireEvent.click(approve)
    await act(async () => { fail() })
    await act(async () => { save() })

    await waitFor(() => expect(screen.queryByTestId('hitl-response-bar')).toBeNull())
    expect(screen.getByRole('list', { name: 'Session record' }).children[1]).toHaveFocus()
  })

  it('does not answer the next question with the second click of a double click', async () => {
    api.answerSessionQuestion.mockImplementationOnce(async () => {
      api.record = { ...api.record, waiting_question: NEXT_QUESTION }
    })
    render(<SessionRecordView sessionId="sess-1" />)
    fireEvent.click(await screen.findByRole('button', { name: 'Approve' }), { detail: 1 })
    await screen.findByText(/^Allow this call to Hotel Agent\?/)

    fireEvent.click(screen.getByRole('button', { name: 'Approve' }), { detail: 2 })
    expect(api.answerSessionQuestion).toHaveBeenCalledTimes(1)
    fireEvent.click(screen.getByRole('button', { name: 'Approve' }), { detail: 1 })
    expect(api.answerSessionQuestion).toHaveBeenLastCalledWith('sess-1', 'int-2', 'approve', expect.any(Function))
  })

  it.each(['saved', 'failed'])('keeps the next question open when the last answer turns out %s late', async outcome => {
    let finish = () => {}
    api.answerSessionQuestion.mockImplementationOnce(() => new Promise<void>((resolve, reject) => {
      finish = outcome === 'saved' ? resolve : () => reject(new ApiError(503, 'Service Unavailable'))
    }))
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    renderPlain(<QueryClientProvider client={client}><SessionRecordView sessionId="sess-1" /></QueryClientProvider>)
    fireEvent.click(await screen.findByRole('button', { name: 'Approve' }))

    // A poll shows the next question before the first answer's response.
    api.record = { ...api.record, waiting_question: NEXT_QUESTION }
    await act(async () => { await client.invalidateQueries() })
    await screen.findByText(/^Allow this call to Hotel Agent\?/)
    await act(async () => { finish() })

    expect(screen.queryByRole('alert')).toBeNull()
    expect(screen.getByRole('button', { name: 'Approve' })).toBeEnabled()
  })

  it('opens on the question once the steps above it are there', async () => {
    let load = () => {}
    api.getSessionSteps.mockImplementation((id: string) => new Promise(resolve => { load = () => resolve(stepsPage(id)) }))
    const scroll = vi.fn()
    Element.prototype.scrollIntoView = scroll
    try {
      render(<SessionRecordView sessionId="sess-1" />)
      await screen.findByRole('button', { name: 'Approve' })
      expect(scroll).not.toHaveBeenCalled()
      await act(async () => { load() })
      await screen.findByRole('list', { name: 'Session record' })
      expect(scroll).toHaveBeenCalledTimes(1)
    } finally {
      Reflect.deleteProperty(Element.prototype, 'scrollIntoView')
    }
  })

  it('reads the session again when the question was decided elsewhere', async () => {
    api.answerSessionQuestion.mockImplementationOnce(async () => {
      api.record = { ...api.record, state: 'working', waiting_question: null }
      throw new ApiError(409, 'Conflict', { detail: { code: 'question_not_pending', message: 'The question is no longer pending' } })
    })
    render(<SessionRecordView sessionId="sess-1" />)
    fireEvent.click(await screen.findByRole('button', { name: 'Approve' }))

    await waitFor(() => expect(screen.queryByTestId('hitl-response-bar')).toBeNull())
  })

  it.each([
    ['a 503', new ApiError(503, 'Service Unavailable', { detail: { code: 'step_store_unavailable', message: 'The step store is unavailable' } })],
    ['a 502', new ApiError(502, 'Bad Gateway')],
    ['a 404', new ApiError(404, 'Not Found', { detail: { code: 'session_not_found', message: 'Session not found' } })],
    ['a timeout', Object.assign(new Error('Aborted'), { name: 'AbortError' })],
    ['a network error', new TypeError('Failed to fetch')],
  ])('keeps the question open after %s', async (_name, error) => {
    api.answerSessionQuestion.mockImplementationOnce(async () => { throw error })
    render(<SessionRecordView sessionId="sess-1" />)
    fireEvent.click(await screen.findByRole('button', { name: 'Approve' }))

    expect(await screen.findByRole('alert')).toHaveTextContent("The answer couldn't be saved. Try again.")
    fireEvent.click(screen.getByRole('button', { name: 'Approve' }))
    await waitFor(() => expect(screen.queryByTestId('hitl-response-bar')).toBeNull())
    expect(api.answerSessionQuestion).toHaveBeenCalledTimes(2)
  })

  it.each([
    [503, true],
    [404, false],
  ])('after a later read fails with %i, the record and its question stay: %s', async (status, stays) => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    renderPlain(<QueryClientProvider client={client}><SessionRecordView sessionId="sess-1" /></QueryClientProvider>)
    await screen.findByRole('button', { name: 'Approve' })
    api.getSessionRecord.mockImplementation(async () => { throw new ApiError(status, 'Failed') })
    await act(async () => { await client.invalidateQueries() })

    await waitFor(() => expect(client.getQueryCache().getAll().some(query => query.state.status === 'error')).toBe(true))
    expect(screen.queryByText('This session was not found.') === null).toBe(stays)
    expect(screen.queryByRole('button', { name: 'Approve' }) !== null).toBe(stays)
  })

  it('closes the session from the panel after confirmation', async () => {
    render(<SessionRecordView sessionId="sess-1" />)
    const panel = await screen.findByRole('complementary', { name: 'Details' })
    fireEvent.click(within(panel).getByRole('button', { name: 'Close session' }))
    fireEvent.click(await screen.findByRole('button', { name: 'Close' }))
    await waitFor(() => expect(api.closeSession).toHaveBeenCalledWith('sess-1', expect.any(Function)))
  })

  it('deletes the session after confirmation and goes back to the list', async () => {
    render(<SessionRecordView sessionId="sess-1" />)
    const panel = await screen.findByRole('complementary', { name: 'Details' })
    fireEvent.click(within(panel).getByRole('button', { name: 'Delete session' }))
    const dialog = await screen.findByRole('alertdialog', { name: 'Delete this session?' })
    expect(dialog).toHaveTextContent("The data can't be recovered.")
    fireEvent.click(within(dialog).getByRole('button', { name: 'Delete' }))

    await waitFor(() => expect(api.replace).toHaveBeenCalledWith('/sessions'))
    expect(api.deleteSession).toHaveBeenCalledWith('sess-1', expect.any(Function))
    expect(toast.success).toHaveBeenCalledWith('Session deleted.')
  })

  it('keeps the session when the delete is not confirmed', async () => {
    render(<SessionRecordView sessionId="sess-1" />)
    const panel = await screen.findByRole('complementary', { name: 'Details' })
    fireEvent.click(within(panel).getByRole('button', { name: 'Delete session' }))
    fireEvent.click(await screen.findByRole('button', { name: 'Keep session' }))

    expect(api.deleteSession).not.toHaveBeenCalled()
    expect(api.replace).not.toHaveBeenCalled()
  })

  it('offers the delete on a closed session too', async () => {
    api.record = { ...api.record, status: 'closed', state: 'closed', closed_at: '2026-10-14T09:06:00Z' }
    render(<SessionRecordView sessionId="sess-1" />)
    const panel = await screen.findByRole('complementary', { name: 'Details' })
    expect(within(panel).queryByRole('button', { name: 'Close session' })).toBeNull()
    expect(within(panel).getByRole('button', { name: 'Delete session' })).toBeInTheDocument()
  })

  it.each(['account_unavailable', 'step_store_unavailable'])('stays on the session for a 503 %s, which deleted nothing', async code => {
    api.deleteSession.mockRejectedValueOnce(new ApiError(503, 'refused', {
      detail: { code, message: 'unavailable' },
    }))
    render(<SessionRecordView sessionId="sess-1" />)
    const panel = await screen.findByRole('complementary', { name: 'Details' })
    fireEvent.click(within(panel).getByRole('button', { name: 'Delete session' }))
    fireEvent.click(await screen.findByRole('button', { name: 'Delete' }))

    await waitFor(() => expect(toast.error).toHaveBeenCalledWith("The session couldn't be deleted. Try again."))
    expect(api.replace).not.toHaveBeenCalled()
    expect(toast.success).not.toHaveBeenCalled()
    expect(within(panel).getByRole('button', { name: 'Delete session' })).toBeEnabled()
  })

  it('goes back to the list when another delete already removed the session', async () => {
    api.deleteSession.mockRejectedValueOnce(new ApiError(404, 'refused', {
      detail: { code: 'session_not_found', message: 'Session not found', session_id: 'sess-1' },
    }))
    render(<SessionRecordView sessionId="sess-1" />)
    const panel = await screen.findByRole('complementary', { name: 'Details' })
    fireEvent.click(within(panel).getByRole('button', { name: 'Delete session' }))
    fireEvent.click(await screen.findByRole('button', { name: 'Delete' }))

    await waitFor(() => expect(api.replace).toHaveBeenCalledWith('/sessions'))
    expect(toast.success).toHaveBeenCalledWith('The session was already deleted.')
    // The page is leaving: neither button comes back.
    expect(within(panel).getByRole('button', { name: 'Delete session' })).toBeDisabled()
    expect(within(panel).getByRole('button', { name: 'Close session' })).toBeDisabled()
  })

  it('stops reading the session while its delete runs', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    try {
      const pendingDelete = deferred<unknown>()
      api.deleteSession.mockImplementationOnce(() => pendingDelete.promise)
      render(<SessionRecordView sessionId="sess-1" />)
      const panel = await screen.findByRole('complementary', { name: 'Details' })
      fireEvent.click(within(panel).getByRole('button', { name: 'Delete session' }))
      fireEvent.click(await screen.findByRole('button', { name: 'Delete' }))
      await waitFor(() => expect(api.deleteSession).toHaveBeenCalled())
      const reads = api.getSessionRecord.mock.calls.length
      // Once deleted, the session reads as not found.
      api.getSessionRecord.mockRejectedValue(new ApiError(404, 'Session not found'))

      await act(async () => { await vi.advanceTimersByTimeAsync(30_000) })

      expect(api.getSessionRecord).toHaveBeenCalledTimes(reads)
      expect(screen.queryByText('This session was not found.')).toBeNull()
      await act(async () => { pendingDelete.resolve({ session_id: 'sess-1', status: 'deleted' }) })
      await waitFor(() => expect(api.replace).toHaveBeenCalledWith('/sessions'))
    } finally {
      vi.useRealTimers()
    }
  })

  it('does not run Close and Delete at once', async () => {
    const pendingClose = deferred<unknown>()
    api.closeSession.mockImplementationOnce(() => pendingClose.promise as never)
    render(<SessionRecordView sessionId="sess-1" />)
    const panel = await screen.findByRole('complementary', { name: 'Details' })
    fireEvent.click(within(panel).getByRole('button', { name: 'Close session' }))
    fireEvent.click(await screen.findByRole('button', { name: 'Close' }))

    await waitFor(() => expect(within(panel).getByRole('button', { name: 'Delete session' })).toBeDisabled())
    await act(async () => { pendingClose.resolve({ session_id: 'sess-1', status: 'closed' }) })
    await waitFor(() => expect(within(panel).getByRole('button', { name: 'Delete session' })).toBeEnabled())
  })

  it('stays on the session when the delete fails', async () => {
    api.deleteSession.mockRejectedValueOnce(new ApiError(500, 'failed'))
    render(<SessionRecordView sessionId="sess-1" />)
    const panel = await screen.findByRole('complementary', { name: 'Details' })
    fireEvent.click(within(panel).getByRole('button', { name: 'Delete session' }))
    fireEvent.click(await screen.findByRole('button', { name: 'Delete' }))

    await waitFor(() => expect(toast.error).toHaveBeenCalledWith("The session couldn't be deleted. Try again."))
    expect(api.replace).not.toHaveBeenCalled()
  })

  it('tells the story of an answered request with the client\'s answer, the reply and the skill', async () => {
    api.record = { ...api.record, waiting_question: null }
    api.record = { ...api.record, state: 'completed' }
    api.steps = [settledAt({
      state: 'completed',
      result: 'Day 1: Fushimi Inari',
      duration_ms: 61000,
      questions: [question({ ...AGENT_ASKED, outcome: 'answered', resolved_at: '2026-10-14T09:01:00Z', answers: [{ label: 'Destination', text: 'Kyoto' }], answered_by: 'client', answered_by_client_id: 'no_token' })],
    })]
    render(<SessionRecordView sessionId="sess-1" />)

    const record = await screen.findByRole('list', { name: 'Session record' })
    expect(await within(record).findByText('Day 1: Fushimi Inari')).toBeInTheDocument()
    expect(within(record).getByText('asked the client')).toBeInTheDocument()
    expect(within(record).queryByText('asked you')).toBeNull()
    expect(within(record).getByText('Which destination?')).toBeInTheDocument()
    expect(within(record).getByText('answered')).toBeInTheDocument()
    expect(within(record).getByText('Kyoto')).toBeInTheDocument()
    expect(within(record).getAllByText('Destination')).toHaveLength(2)
    expect(within(record).getByText('replied after 1m 1s')).toBeInTheDocument()
    expect(within(record).getByText('Skill: Trip planning')).toBeInTheDocument()
    expect(screen.queryByRole('region', { name: /needs your input/ })).toBeNull()
    api.record = { ...api.record, state: 'waiting_on_owner' }
  })

  it('leaves out a skill that only repeats the agent\'s name', async () => {
    api.record = { ...api.record, waiting_question: null, state: 'completed' }
    api.steps = [settledAt({ state: 'completed', result: 'Hello', agent_name: 'Pi (hybro)', skill: 'Pi (hybro)', questions: [] })]
    render(<SessionRecordView sessionId="sess-1" />)

    const record = await screen.findByRole('list', { name: 'Session record' })
    expect(await within(record).findByText('asked Pi (hybro)')).toBeInTheDocument()
    expect(within(record).queryByText(/^Skill:/)).toBeNull()
  })

  describe('files', () => {
    const NOTES = { file_id: 'a'.repeat(32), name: 'notes.txt', mime_type: 'text/plain', size_bytes: 5 }
    const OUT = { file_id: 'b'.repeat(32), name: 'out.csv', mime_type: 'text/csv', size_bytes: 2 * 1024 * 1024 }
    const downloads: string[] = []

    beforeEach(() => {
      downloads.length = 0
      files.fetchRoomFileBlob.mockReset().mockResolvedValue(new Blob(['hello']))
      globalThis.URL.createObjectURL = vi.fn(() => 'blob:mock')
      globalThis.URL.revokeObjectURL = vi.fn()
      vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (this: HTMLAnchorElement) {
        downloads.push(this.download)
      })
      api.steps = [settledAt({ state: 'completed', result: 'Here.', questions: [], files: [NOTES], reply_files: [OUT] })]
    })
    afterEach(() => { vi.restoreAllMocks() })

    it('lists the files of the request and of the reply, and fetches none of them', async () => {
      render(<SessionRecordView sessionId="sess-1" />)
      const sent = await screen.findByRole('list', { name: 'Files sent' })
      expect(within(sent).getByRole('button', { name: 'Download notes.txt' })).toHaveTextContent('notes.txt')
      const returned = screen.getByRole('list', { name: 'Files returned' })
      expect(within(returned).getByRole('button', { name: 'Download out.csv' })).toHaveTextContent('out.csv')
      expect(files.fetchRoomFileBlob).not.toHaveBeenCalled()
    })

    it('downloads a file with a click', async () => {
      render(<SessionRecordView sessionId="sess-1" />)
      fireEvent.click(await screen.findByRole('button', { name: 'Download out.csv' }))
      await waitFor(() => expect(downloads).toEqual(['out.csv']))
      expect(files.fetchRoomFileBlob.mock.calls.map(call => call[0])).toEqual([OUT.file_id])
    })

    it('saves a file once however often it is clicked while it downloads', async () => {
      // An id of its own: the blob cache outlives a test.
      const big = { ...OUT, file_id: 'c'.repeat(32) }
      api.steps = [settledAt({ state: 'completed', result: 'Here.', questions: [], files: [], reply_files: [big] })]
      let arrive: (blob: Blob) => void = () => undefined
      files.fetchRoomFileBlob.mockReturnValue(new Promise<Blob>(resolve => { arrive = resolve }))
      render(<SessionRecordView sessionId="sess-1" />)
      const button = await screen.findByRole('button', { name: 'Download out.csv' })
      // A double click: React has drawn the first click before the second comes.
      fireEvent.click(button)
      fireEvent.click(button)
      expect(button).toHaveAttribute('aria-disabled', 'true')
      expect(files.fetchRoomFileBlob).toHaveBeenCalledTimes(1)
      // The native attribute would drop the focus; jsdom does not show that.
      expect(button).toBeEnabled()
      arrive(new Blob(['hello']))
      await waitFor(() => expect(button).toHaveAttribute('aria-disabled', 'false'))
      expect(downloads).toEqual(['out.csv'])
    })

    it('says when a file cannot be downloaded', async () => {
      files.fetchRoomFileBlob.mockRejectedValue(new Error('File not found'))
      render(<SessionRecordView sessionId="sess-1" />)
      const button = await screen.findByRole('button', { name: 'Download notes.txt' })
      fireEvent.click(button)
      await waitFor(() => expect(toast.error).toHaveBeenCalledWith('Could not download notes.txt'))
      expect(downloads).toEqual([])
      await waitFor(() => expect(button).toHaveAttribute('aria-disabled', 'false'))
    })

    it('shows no list for a step without files', async () => {
      api.steps = [settledAt({ state: 'completed', result: 'Done.', questions: [] })]
      render(<SessionRecordView sessionId="sess-1" />)
      await screen.findByText('Done.')
      expect(screen.queryByRole('list', { name: /^Files/ })).toBeNull()
    })
  })

  it.each([
    ['file_not_accepted', 'The agent does not accept the type of a file.'],
    ['file_not_found', 'A file of the request is no longer available.'],
    ['file_store_unavailable', 'Hybro could not read or store a file.'],
    ['agent_file_unusable', 'The agent returned a file that Hybro could not keep.'],
  ])('explains a step that failed for a file: %s', async (reason, text) => {
    api.steps = [settledAt({ state: 'failed', reason, questions: [] })]
    render(<SessionRecordView sessionId="sess-1" />)
    expect(await screen.findByText(text)).toBeInTheDocument()
  })

  it('folds a long reply behind Show full reply', async () => {
    api.record = { ...api.record, waiting_question: null }
    api.steps = [settledAt({ state: 'completed', result: 'Line\n'.repeat(20), questions: [] })]
    render(<SessionRecordView sessionId="sess-1" />)
    fireEvent.click(await screen.findByRole('button', { name: 'Show full reply' }))
    expect(screen.getByRole('button', { name: 'Show less' })).toBeInTheDocument()
  })

  it('shows a call the check rules denied with the rule sentence', async () => {
    api.record = { ...api.record, waiting_question: null }
    api.steps = [settledAt({
      state: 'denied',
      reason: "The owner's check rule rule_abc denied this agent call.",
      questions: [],
    })]
    render(<SessionRecordView sessionId="sess-1" />)

    const record = await screen.findByRole('list', { name: 'Session record' })
    expect(within(record).getByText('denied this agent call')).toBeInTheDocument()
    expect(within(record).getByText("The owner's check rule rule_abc denied this agent call.")).toBeInTheDocument()
  })

  it('shows a refused check rule question as the answer Reject and a rejected request', async () => {
    api.record = { ...api.record, waiting_question: null }
    api.steps = [settledAt({
      state: 'rejected',
      questions: [question({
        asked_by: 'system',
        prompt_type: 'approval',
        items: [{ label: null, text: 'Allow Travel Planner Agent to book?' }],
        outcome: 'answered',
        resolved_at: '2026-10-14T09:01:00Z',
        answers: [{ label: null, text: 'Reject' }],
        answered_by: 'owner',
      })],
    })]
    render(<SessionRecordView sessionId="sess-1" />)

    const record = await screen.findByRole('list', { name: 'Session record' })
    expect(within(record).getByText('Allow Travel Planner Agent to book?')).toBeInTheDocument()
    expect(within(record).getByText('Reject')).toBeInTheDocument()
    const rejected = within(record).getByText('rejected the request').closest('li') as HTMLElement
    expect(within(rejected).getAllByText('You')).not.toHaveLength(0)
    expect(within(record).getAllByText('Your check rules')).toHaveLength(1)
  })

  it.each([
    ['no_token', 'no_token', 'No token'],
    ['other-client', 'no_token', 'A client'],
    ['no_token', null, 'A client'],
  ])('names the client %s (Step client %s) that answered', async (clientId, stepClient, name) => {
    api.record = { ...api.record, waiting_question: null }
    api.steps = [settledAt({
      state: 'completed',
      result: 'Booked',
      client_id: stepClient,
      questions: [question({
        answered_by: 'client',
        outcome: 'answered',
        resolved_at: '2026-10-14T09:01:00Z',
        answers: [{ label: 'Destination', text: 'Kyoto' }],
        answered_by_client_id: clientId,
      })],
    })]
    render(<SessionRecordView sessionId="sess-1" />)

    const record = await screen.findByRole('list', { name: 'Session record' })
    const answered = within(record).getByText('answered').closest('li') as HTMLElement
    expect(within(answered).getByText(name)).toBeInTheDocument()
    expect(within(answered).getByText('Kyoto')).toBeInTheDocument()
  })

  it('says when the record does not say who answered', async () => {
    api.record = { ...api.record, waiting_question: null }
    api.steps = [settledAt({
      state: 'completed',
      result: 'Booked',
      questions: [question({ outcome: 'answered', resolved_at: '2026-10-14T09:01:00Z', answers: [{ label: null, text: 'Kyoto' }] })],
    })]
    render(<SessionRecordView sessionId="sess-1" />)

    const record = await screen.findByRole('list', { name: 'Session record' })
    const answered = within(record).getByText('answered').closest('li') as HTMLElement
    expect(within(answered).getByText('Someone')).toBeInTheDocument()
    expect(within(answered).getByText('Who answered was not recorded.')).toBeInTheDocument()
  })

  it('shows a Step the closed session stopped', async () => {
    api.record = { ...api.record, waiting_question: null }
    api.record = { ...api.record, status: 'closed', state: 'closed' }
    api.steps = [step({ state: 'closed', questions: [] })]
    render(<SessionRecordView sessionId="sess-1" />)

    const record = await screen.findByRole('list', { name: 'Session record' })
    expect(within(record).getByText('stopped; the session was closed')).toBeInTheDocument()
    expect(within(record).queryByText(/is working on it/)).toBeNull()
  })

  it.each([
    ['time_limit_exceeded', 'The step ran over its time limit.'],
    ['interrupted', 'Hybro stopped while the agent was working.'],
    ['record_unreadable', 'Hybro could not read this request.'],
    ['budget_exhausted', 'The run used up its execution budget.'],
    ['internal_error', 'The run could not be completed.'],
    ['agent_card_transport_unavailable', 'The agent’s card could not be fetched.'],
    ['agent_card_invalid', 'The agent’s card is not valid.'],
    ['agent_address_refused', 'The agent’s card points to an address that Hybro does not allow.'],
    ['skill_not_found', 'The agent does not have this skill.'],
    ['agent_failed', 'The agent failed the task.'],
    ['agent_rejected', 'The agent rejected the task.'],
    ['agent_canceled', 'The agent canceled the task.'],
    ['agent_expired', 'The agent’s task expired.'],
    ['agent_task_lost', 'The agent no longer has this task. Send the request again.'],
    ['agent_sign_in_required', 'The agent requires a sign-in, which Hybro does not support yet.'],
    ['agent_task_unfinished', 'Hybro did not get the end of the agent’s task.'],
    ['delivery_uncertain', 'The connection failed during the send. The agent may have received the request.'],
    ['agent_error_response', 'The agent answered with an error.'],
    ['agent_reply_too_large', 'The agent’s reply is too long.'],
    ['agent_call_error', 'The agent call failed.'],
    ['agent_not_found', 'The agent was not found.'],
    ['agent_unavailable', 'The agent is not available.'],
    ['subnet_not_found', 'The network was not found.'],
    ['forbidden', 'Access to the network was refused.'],
    ['agent_timeout', 'The request failed.'],
    ['The agent stopped responding.', 'The agent stopped responding.'],
  ])('shows the failure %s as %s', async (reason, text) => {
    api.record = { ...api.record, waiting_question: null }
    api.steps = [settledAt({ state: 'failed', reason, questions: [] })]
    render(<SessionRecordView sessionId="sess-1" />)

    const record = await screen.findByRole('list', { name: 'Session record' })
    expect(within(record).getByText(text)).toBeInTheDocument()
    if (reason !== text) expect(within(record).queryByText(reason)).toBeNull()
  })

  it('shows the agent\'s own words after the failure, marked as the agent\'s', async () => {
    api.record = { ...api.record, waiting_question: null }
    api.steps = [settledAt({ state: 'failed', reason: 'agent_failed', agent_name: 'Pi (hybro)', agent_message: 'In use by another.', questions: [] })]
    render(<SessionRecordView sessionId="sess-1" />)

    const record = await screen.findByRole('list', { name: 'Session record' })
    const failure = within(record).getByText('The agent failed the task.')
    const said = within(record).getByText('Pi (hybro) said: In use by another.')
    expect(failure.compareDocumentPosition(said) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
  })

  it.each(['canceled', 'canceled:room_closed'])('shows a Step that failed as %s as canceled', async (reason) => {
    api.record = { ...api.record, waiting_question: null }
    api.steps = [settledAt({ state: 'failed', reason, duration_ms: 2000, questions: [] })]
    render(<SessionRecordView sessionId="sess-1" />)

    const record = await screen.findByRole('list', { name: 'Session record' })
    expect(within(record).getByText('stopped after 2s; the request was canceled')).toBeInTheDocument()
  })

  it('points only the step whose question the bar answers to the bar below', async () => {
    api.steps = [
      step(),
      step({
        step_id: 'cr-2',
        prompt: 'Book a hotel',
        questions: [question({ question_id: 'int-2', items: [{ label: null, text: 'Allow this call to Hotel Agent?' }] })],
      }),
    ]
    render(<SessionRecordView sessionId="sess-1" />)

    const record = await screen.findByRole('list', { name: 'Session record' })
    // The bar answers int-1; the second step's question shows its own text.
    expect(within(record).getAllByText('need your answer below')).toHaveLength(1)
    expect(within(record).getByText('Allow this call to Hotel Agent?')).toBeInTheDocument()
    expect(within(record).queryByText('Allow this call to Travel Planner Agent - Trip planning?')).toBeNull()
  })

  it('credits a Step its client canceled to the client', async () => {
    api.record = { ...api.record, waiting_question: null }
    api.steps = [settledAt({ state: 'failed', reason: 'canceled:client_canceled', duration_ms: 2000, questions: [] })]
    render(<SessionRecordView sessionId="sess-1" />)

    const record = await screen.findByRole('list', { name: 'Session record' })
    const canceled = within(record).getByText('canceled the request').closest('li') as HTMLElement
    expect(within(canceled).getByText('No token')).toBeInTheDocument()
    expect(within(record).queryByText('stopped after 2s; the request was canceled')).toBeNull()
  })

  it('shows the spinner for a Step still working after an answered question', async () => {
    api.record = { ...api.record, waiting_question: null }
    api.steps = [step({
      state: 'working',
      questions: [question({ outcome: 'answered', resolved_at: '2026-10-14T09:01:00Z', answers: [{ label: null, text: 'Kyoto' }], answered_by: 'owner' })],
    })]
    render(<SessionRecordView sessionId="sess-1" />)

    const record = await screen.findByRole('list', { name: 'Session record' })
    expect(within(record).getByText('Kyoto')).toBeInTheDocument()
    expect(within(record).getByText('is working on it')).toBeInTheDocument()
  })

  it('shows a pending check rule question as asked by your check rules', async () => {
    api.steps = [step({ questions: [question({ asked_by: 'system', prompt_type: 'approval' })] })]
    render(<SessionRecordView sessionId="sess-1" />)

    const record = await screen.findByRole('list', { name: 'Session record' })
    const asked = within(record).getByText('need your answer below').closest('li') as HTMLElement
    expect(within(asked).getByText('Your check rules')).toBeInTheDocument()
  })

  it.each([
    ['expired', 'The question expired before anyone answered.'],
    ['canceled', 'The question was canceled.'],
  ])('shows a %s question and why the request failed', async (outcome, text) => {
    api.record = { ...api.record, waiting_question: null }
    api.steps = [settledAt({
      state: 'failed',
      reason: 'Human input request expired',
      duration_ms: 3000,
      questions: [question({ outcome })],
    })]
    render(<SessionRecordView sessionId="sess-1" />)

    const record = await screen.findByRole('list', { name: 'Session record' })
    expect(within(record).getByText(text)).toBeInTheDocument()
    expect(within(record).getByText("couldn't finish after 3s")).toBeInTheDocument()
    expect(within(record).getByText('Human input request expired')).toBeInTheDocument()
  })

  it('shows an ask that expired as unanswered, and why the step failed', async () => {
    api.record = { ...api.record, waiting_question: null }
    api.steps = [settledAt({
      state: 'failed',
      reason: 'question_expired',
      questions: [question({ outcome: 'expired', resolved_at: '2026-10-14T09:02:00Z' })],
    })]
    render(<SessionRecordView sessionId="sess-1" />)

    const record = await screen.findByRole('list', { name: 'Session record' })
    const ended = within(record).getByText('got no answer').closest('li') as HTMLElement
    expect(within(ended).getByText('Your check rules')).toBeInTheDocument()
    expect(within(record).getByText('You did not answer in time.')).toBeInTheDocument()
  })

  it('shows a session opened without a step as Open with no requests', async () => {
    api.record = { ...api.record, state: 'open', paused_agent_id: null }
    api.steps = []
    api.record = { ...api.record, waiting_question: null }
    render(<SessionRecordView sessionId="sess-1" />)

    expect(await screen.findByText('No requests yet.')).toBeInTheDocument()
    expect(screen.getByText('Open')).toBeInTheDocument()
  })

  it('loads and shows the Steps of a record with no conversation', async () => {
    api.record = { ...api.record, conversation_id: null, state: 'working', paused_agent_id: null }
    api.record = { ...api.record, waiting_question: null }
    api.steps = [settledAt({ state: 'completed', result: 'Here is your plan', questions: [] })]
    render(<SessionRecordView sessionId="sess-1" />)

    const record = await screen.findByRole('list', { name: 'Session record' })
    expect(within(record).getByText('Here is your plan')).toBeInTheDocument()
    expect(api.getSessionSteps).toHaveBeenCalledWith('sess-1', expect.anything(), expect.anything(), expect.anything())
  })

  it('shows a request that never started', async () => {
    api.record = { ...api.record, waiting_question: null }
    api.steps = [step({ state: 'failed', reason: 'run_not_started', started_at: null, questions: [] })]
    render(<SessionRecordView sessionId="sess-1" />)

    const record = await screen.findByRole('list', { name: 'Session record' })
    expect(within(record).getByText('The request never started.')).toBeInTheDocument()
  })

  it('reports a missing session', async () => {
    api.getSessionRecord.mockRejectedValueOnce(new Error('404'))
    render(<SessionRecordView sessionId="missing" />)
    expect(await screen.findByText('This session was not found.')).toBeInTheDocument()
  })

  it('shows an agent\'s pending question as waiting for the client, with no control', async () => {
    api.record = { ...api.record, state: 'waiting_on_client', paused_agent_id: null, waiting_question: null }
    api.steps = [step({
      state: 'waiting_on_client',
      questions: [question({ ...AGENT_ASKED, items: [{ label: null, text: 'Plan the trip' }, ...AGENT_ASKED.items] })],
    })]
    render(<SessionRecordView sessionId="sess-1" />)

    const record = await screen.findByRole('list', { name: 'Session record' })
    const asked = within(record).getByText('asked the client').closest('li') as HTMLElement
    expect(within(asked).getByText('Travel Planner Agent')).toBeInTheDocument()
    expect(within(asked).getByText('Plan the trip')).toBeInTheDocument()
    expect(within(asked).getByText('Destination')).toBeInTheDocument()
    expect(within(asked).getByText('Which destination?')).toBeInTheDocument()
    expect(within(asked).getByText('Waiting for the client')).toBeInTheDocument()
    expect(within(record).queryByText('asked you')).toBeNull()
    expect(within(record).queryByText('got no answer')).toBeNull()
    expect(within(record).queryByRole('button')).toBeNull()
    expect(within(record).queryByRole('textbox')).toBeNull()
    expect(screen.queryByRole('region', { name: /needs your/ })).toBeNull()
  })

  it('shows the client\'s answer to its agent\'s question', async () => {
    api.record = { ...api.record, waiting_question: null }
    api.steps = [settledAt({
      state: 'completed',
      result: 'Booked',
      questions: [question({
        ...AGENT_ASKED,
        outcome: 'answered',
        resolved_at: '2026-10-14T09:01:00Z',
        answers: [{ label: 'Destination', text: 'Kyoto' }],
        answered_by: 'client',
        answered_by_client_id: 'no_token',
      })],
    })]
    render(<SessionRecordView sessionId="sess-1" />)

    const record = await screen.findByRole('list', { name: 'Session record' })
    const answered = within(record).getByText('answered').closest('li') as HTMLElement
    expect(within(answered).getByText('No token')).toBeInTheDocument()
    expect(within(answered).getByText('Kyoto')).toBeInTheDocument()
    expect(within(record).queryByText('Waiting for the client')).toBeNull()
  })

  it('says that the answer to a sign-in is not stored', async () => {
    api.record = { ...api.record, waiting_question: null }
    api.steps = [settledAt({
      state: 'completed',
      result: 'Booked',
      questions: [question({
        asked_by: 'agent',
        prompt_type: 'sign_in',
        items: [{ label: null, text: 'Open https://login.test/?token=abc' }],
        outcome: 'answered',
        resolved_at: '2026-10-14T09:01:00Z',
        answered_by: 'client',
        answered_by_client_id: 'no_token',
      })],
    })]
    render(<SessionRecordView sessionId="sess-1" />)

    const record = await screen.findByRole('list', { name: 'Session record' })
    const answered = within(record).getByText('answered').closest('li') as HTMLElement
    expect(within(answered).getByText('Not stored')).toBeInTheDocument()
  })

  it.each([
    ['question_expired', 'The client did not answer in time.'],
    ['question_limit_reached', 'The agent asked too many questions.'],
    ['agent_question_unusable', 'The agent asked a question that Hybro could not use.'],
  ])('says why a step ended with %s', async (reason, text) => {
    api.record = { ...api.record, waiting_question: null }
    // A check rule's answered question comes first; the agent's decides the text.
    const approved = question({ outcome: 'answered', answered_by: 'owner', answers: [{ label: null, text: 'Approve' }] })
    api.steps = [settledAt({
      state: 'failed',
      reason,
      questions: [approved, question({ ...AGENT_ASKED, question_id: 'int-2', outcome: 'expired' })],
    })]
    render(<SessionRecordView sessionId="sess-1" />)

    const record = await screen.findByRole('list', { name: 'Session record' })
    expect(within(record).getByText(text)).toBeInTheDocument()
    expect(within(record).queryByText('You did not answer in time.')).toBeNull()
  })
})

// -- The newest Steps first, earlier ones on request -------------------------

function numbered(count: number, from = 0, id: (index: number) => string = index => `cr-${index}`) {
  return Array.from({ length: count }, (_, offset) => settledAt({
    step_id: id(from + offset),
    prompt: `Prompt ${from + offset}`,
    state: 'completed',
    result: null,
    questions: [],
  }))
}

const stepCalls = () => api.getSessionSteps.mock.calls.map(call => call[3] ?? null)
const prompts = () => within(screen.getByRole('list', { name: 'Session record' }))
  .getAllByText(/^Prompt \d+$/)
  .map(element => element.textContent)
const earlierButton = () => screen.queryByRole('button', { name: /Show earlier steps/ })

function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (error: unknown) => void
  const promise = new Promise<T>((done, fail) => { resolve = done; reject = fail })
  return { promise, resolve, reject }
}

async function poll() {
  await act(async () => { await vi.advanceTimersByTimeAsync(4_000) })
}

describe('SessionRecordView steps paging', () => {
  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    api.record = { ...DEFAULT_RECORD, state: 'working', paused_agent_id: null }
    api.record = { ...api.record, waiting_question: null }
  })
  afterEach(() => {
    vi.useRealTimers()
  })

  it('opens on the newest 50, then polls from the oldest loaded step and adds new ones at the end', async () => {
    api.steps = numbered(60)
    render(<SessionRecordView sessionId="sess-1" />)

    expect(await screen.findByText('Prompt 59')).toBeInTheDocument()
    expect(stepCalls()).toEqual([{ limit: 50 }])
    expect(prompts()[0]).toBe('Prompt 10')

    api.steps = [...api.steps, ...numbered(1, 60)]
    await poll()

    expect(await screen.findByText('Prompt 60')).toBeInTheDocument()
    expect(stepCalls()).toEqual([{ limit: 50 }, { since: 'cr-10' }])
    expect(prompts()).toHaveLength(51)
    expect(prompts()[0]).toBe('Prompt 10')
  })

  it('shows earlier steps above on request, then every step past 200 and no button', async () => {
    api.steps = numbered(260)
    render(<SessionRecordView sessionId="sess-1" />)
    await screen.findByText('Prompt 259')

    fireEvent.click(earlierButton()!)
    expect(await screen.findByText('Prompt 160')).toBeInTheDocument()
    expect(stepCalls().at(-1)).toEqual({ limit: 100 })
    expect(prompts()).toEqual(Array.from({ length: 100 }, (_, index) => `Prompt ${160 + index}`))

    await poll()
    expect(stepCalls().at(-1)).toEqual({ since: 'cr-160' })

    fireEvent.click(earlierButton()!)
    await screen.findByText('Prompt 110')
    fireEvent.click(earlierButton()!)
    await screen.findByText('Prompt 60')
    expect(stepCalls().slice(-2)).toEqual([{ limit: 150 }, { limit: 200 }])

    const all = deferred<ReturnType<typeof stepsPage>>()
    api.getSessionSteps.mockImplementationOnce(() => all.promise)
    fireEvent.click(earlierButton()!)
    await waitFor(() => expect(earlierButton()).toBeDisabled())
    expect(earlierButton()!.querySelector('.animate-spin')).not.toBeNull()
    expect(stepCalls().at(-1)).toBeNull()

    await act(async () => { all.resolve(stepsPage('sess-1')) })
    expect(await screen.findByText('Prompt 0')).toBeInTheDocument()
    expect(earlierButton()).toBeNull()
    expect(prompts()).toHaveLength(260)

    await poll()
    // Every read from now on is the whole list.
    expect(stepCalls().at(-1)).toBeNull()
    // It renders up to 260 Steps several times over.
  }, 20_000)

  it('shows no button when every step is loaded', async () => {
    api.steps = numbered(50)
    render(<SessionRecordView sessionId="sess-1" />)
    await screen.findByText('Prompt 49')
    expect(earlierButton()).toBeNull()
  })

  it('keeps the anchor and the loaded steps when the earlier read misses it', async () => {
    api.steps = numbered(60)
    render(<SessionRecordView sessionId="sess-1" />)
    await screen.findByText('Prompt 59')
    // More than 50 steps arrive before the click; the newest 100 miss cr-10.
    api.steps = [...api.steps, ...numbered(120, 60)]

    fireEvent.click(earlierButton()!)

    expect(await screen.findByText('Prompt 179')).toBeInTheDocument()
    expect(stepCalls().slice(-2)).toEqual([{ limit: 100 }, { since: 'cr-10' }])
    expect(prompts()[0]).toBe('Prompt 10')
    expect(prompts()).toHaveLength(170)
    expect(earlierButton()).not.toBeNull()
    await poll()
    expect(stepCalls().at(-1)).toEqual({ since: 'cr-10' })
  })

  it('keeps the loaded steps through a failed poll and says it retries', async () => {
    api.steps = numbered(60)
    render(<SessionRecordView sessionId="sess-1" />)
    await screen.findByText('Prompt 59')
    api.getSessionSteps.mockRejectedValueOnce(new ApiError(503, 'unavailable'))

    await poll()

    expect(await screen.findByText("Couldn't refresh. Retrying.")).toBeInTheDocument()
    expect(prompts()).toHaveLength(50)
    expect(screen.queryByText(/The record couldn.t load/)).toBeNull()
    await poll()
    await waitFor(() => expect(screen.queryByText("Couldn't refresh. Retrying.")).toBeNull())
  })

  it('keeps the steps and the button and says so when an earlier read fails', async () => {
    api.steps = numbered(60)
    render(<SessionRecordView sessionId="sess-1" />)
    await screen.findByText('Prompt 59')
    api.getSessionSteps.mockRejectedValueOnce(new ApiError(503, 'unavailable'))

    fireEvent.click(earlierButton()!)

    await waitFor(() => expect(toast.error).toHaveBeenCalledWith("Earlier steps couldn't load. Try again."))
    expect(screen.getByText("Couldn't refresh. Retrying.")).toBeInTheDocument()
    expect(prompts()).toHaveLength(50)
    expect(earlierButton()).toBeEnabled()
    await poll()
    expect(stepCalls().at(-1)).toEqual({ since: 'cr-10' })
  })

  it('shows the full error only when nothing has loaded', async () => {
    api.steps = numbered(3)
    api.getSessionSteps.mockRejectedValueOnce(new ApiError(503, 'unavailable'))
    render(<SessionRecordView sessionId="sess-1" />)

    expect(await screen.findByText('The record couldn\'t load. It refreshes automatically.')).toBeInTheDocument()
    expect(screen.queryByText("Couldn't refresh. Retrying.")).toBeNull()
  })

  it('reads the newest again when the anchor step is gone', async () => {
    api.steps = numbered(60)
    render(<SessionRecordView sessionId="sess-1" />)
    await screen.findByText('Prompt 59')
    api.steps = api.steps.slice(11)

    await poll()
    await poll()

    expect(stepCalls()).toEqual([{ limit: 50 }, { since: 'cr-10' }, { limit: 50 }])
  })

  it('writes no anchor from a poll the earlier read canceled', async () => {
    api.steps = numbered(60)
    render(<SessionRecordView sessionId="sess-1" />)
    await screen.findByText('Prompt 59')
    // The poll in flight ignores its signal and answers late.
    const held = deferred<ReturnType<typeof stepsPage>>()
    api.getSessionSteps.mockImplementationOnce(() => held.promise)
    await poll()
    expect(stepCalls().at(-1)).toEqual({ since: 'cr-10' })

    fireEvent.click(earlierButton()!)
    expect(await screen.findByText('Prompt 0')).toBeInTheDocument()
    await act(async () => { held.resolve(stepsPage('sess-1', { since: 'cr-10' })) })
    await poll()

    expect(stepCalls().slice(-2)).toEqual([{ limit: 100 }, { since: 'cr-0' }])
  })

  it('reads the newest again when the earlier read\'s anchor is gone', async () => {
    api.steps = numbered(60)
    render(<SessionRecordView sessionId="sess-1" />)
    await screen.findByText('Prompt 59')
    api.steps = numbered(150, 100)

    fireEvent.click(earlierButton()!)
    await waitFor(() => expect(stepCalls().slice(-2)).toEqual([{ limit: 100 }, { since: 'cr-10' }]))
    await waitFor(() => expect(earlierButton()).toBeEnabled())
    await poll()

    expect(stepCalls().at(-1)).toEqual({ limit: 50 })
    // The read already went back to the newest; nothing is left to retry.
    expect(toast.error).not.toHaveBeenCalled()
  })

  it('keeps the reader\'s place when earlier steps load above', async () => {
    const id = (index: number) => `cr-"${index}\\`
    api.steps = numbered(60, 0, id)
    // Each step sits 100 px below the one before it.
    vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function (this: HTMLElement) {
      const list = this.parentElement
      const top = this.tagName === 'LI' && list?.getAttribute('aria-label') === 'Session record'
        ? Array.from(list.children).indexOf(this) * 100
        : 0
      return { top, bottom: top + 100, left: 0, right: 0, width: 0, height: 100, x: 0, y: top, toJSON: () => ({}) } as DOMRect
    })
    const scrollBy = vi.spyOn(window, 'scrollBy').mockImplementation(() => undefined)
    render(<SessionRecordView sessionId="sess-1" />)
    await screen.findByText('Prompt 59')
    expect(scrollBy).not.toHaveBeenCalled()

    fireEvent.click(earlierButton()!)
    await screen.findByText('Prompt 0')

    // Ten steps came in above the one the reader was at.
    expect(scrollBy).toHaveBeenCalledTimes(1)
    expect(scrollBy).toHaveBeenCalledWith(0, 1_000)
    vi.restoreAllMocks()
  })

  it('counts every step of the session under Requests', async () => {
    api.steps = numbered(60)
    render(<SessionRecordView sessionId="sess-1" />)
    await screen.findByText('Prompt 59')
    const panel = screen.getByRole('complementary', { name: 'Details' })
    expect(prompts()).toHaveLength(50)
    expect(within(panel).getByText('Requests').nextElementSibling).toHaveTextContent('60')
  })

  it('shows no requests and no button for a session without a step', async () => {
    api.steps = []
    render(<SessionRecordView sessionId="sess-1" />)
    expect(await screen.findByText('No requests yet.')).toBeInTheDocument()
    expect(earlierButton()).toBeNull()
    await poll()
    expect(stepCalls()).toEqual([{ limit: 50 }, { limit: 50 }])
  })

  it('retries an earlier read as the same read, then says it failed', async () => {
    api.steps = numbered(60)
    const client = new QueryClient({ defaultOptions: { queries: { retry: 1, retryDelay: 0 } } })
    api.getSessionSteps.mockImplementation(async (id: string, _token: unknown, _signal: unknown, options?: StepsQuery) => {
      if (options?.limit === 100) throw new ApiError(503, 'unavailable')
      return stepsPage(id, options)
    })
    renderPlain(<QueryClientProvider client={client}><SessionRecordView sessionId="sess-1" /></QueryClientProvider>)
    await screen.findByText('Prompt 59')

    fireEvent.click(earlierButton()!)

    await waitFor(() => expect(toast.error).toHaveBeenCalledWith("Earlier steps couldn't load. Try again."))
    expect(stepCalls().slice(1)).toEqual([{ limit: 100 }, { limit: 100 }])
    await poll()
    expect(stepCalls().at(-1)).toEqual({ since: 'cr-10' })
  })

  it('opens on the newest again after leaving, with no steps from before', async () => {
    api.steps = numbered(60)
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    function Toggle() {
      const [shown, setShown] = useState(true)
      return (
        <>
          <button type="button" onClick={() => setShown(value => !value)}>Toggle ticket</button>
          {shown ? <SessionRecordView sessionId="sess-1" /> : null}
        </>
      )
    }
    const toggle = () => fireEvent.click(screen.getByRole('button', { name: 'Toggle ticket' }))
    renderPlain(<QueryClientProvider client={client}><Toggle /></QueryClientProvider>)
    await screen.findByText('Prompt 59')
    fireEvent.click(earlierButton()!)
    await screen.findByText('Prompt 0')

    toggle()
    await act(async () => { await vi.advanceTimersByTimeAsync(0) })
    const reopened = deferred<ReturnType<typeof stepsPage>>()
    api.getSessionSteps.mockImplementationOnce(() => reopened.promise)
    toggle()

    await waitFor(() => expect(stepCalls().at(-1)).toEqual({ limit: 50 }))
    expect(screen.queryByText('Prompt 0')).toBeNull()
    await act(async () => { reopened.resolve(stepsPage('sess-1', { limit: 50 })) })
    expect(await screen.findByText('Prompt 59')).toBeInTheDocument()
    expect(screen.queryByText('Prompt 0')).toBeNull()
  })

  it('says nothing about an earlier read the owner left before it ended', async () => {
    api.steps = numbered(60)
    const view = render(<SessionRecordView sessionId="sess-1" />)
    await screen.findByText('Prompt 59')
    api.getSessionSteps.mockRejectedValueOnce(new ApiError(503, 'unavailable'))
    await poll()
    await screen.findByText("Couldn't refresh. Retrying.")
    const held = deferred<ReturnType<typeof stepsPage>>()
    api.getSessionSteps.mockImplementationOnce(() => held.promise)

    fireEvent.click(earlierButton()!)
    await waitFor(() => expect(stepCalls().at(-1)).toEqual({ limit: 100 }))
    view.unmount()
    await act(async () => { await vi.advanceTimersByTimeAsync(0) })
    await act(async () => { held.resolve(stepsPage('sess-1', { limit: 100 })) })

    expect(toast.error).not.toHaveBeenCalled()
  })
})

// -- The record and the steps are two reads; neither may stay behind the other --

describe('SessionRecordView polling', () => {
  const working = (overrides: Record<string, unknown> = {}) => step({ state: 'working', questions: [], ...overrides })
  const replied = (overrides: Record<string, unknown> = {}) => settledAt({ state: 'completed', result: 'Here is the plan', questions: [], ...overrides })
  const session = (state: string) => { api.record = { ...api.record, state, status: state === 'closed' ? 'closed' : 'open' } }
  const open = async () => {
    render(<SessionRecordView sessionId="sess-1" />)
    await screen.findByRole('complementary', { name: 'Details' })
    await waitFor(() => expect(api.getSessionSteps).toHaveBeenCalled())
    await act(async () => { await vi.advanceTimersByTimeAsync(0) })
  }
  // One active poll and the time its reads and their render take.
  const soon = async () => {
    await act(async () => { await vi.advanceTimersByTimeAsync(4_100) })
  }
  const reads = () => [api.getSessionRecord.mock.calls.length, api.getSessionSteps.mock.calls.length]
  const status = (label: string) => within(screen.getByRole('complementary', { name: 'Details' })).queryByText(label)
  // The reads of one minute, after the page had time to settle on a rate.
  const readsPerMinute = async () => {
    await act(async () => { await vi.advanceTimersByTimeAsync(20_000) })
    const before = reads()
    await act(async () => { await vi.advanceTimersByTimeAsync(60_000) })
    return reads().map((count, index) => count - before[index])
  }

  beforeEach(() => {
    vi.useFakeTimers()
    // `waitFor` and `findBy` move the fake clock only when they see jest's.
    vi.stubGlobal('jest', { advanceTimersByTime: (ms: number) => vi.advanceTimersByTime(ms) })
    api.record = { ...DEFAULT_RECORD, state: 'working', paused_agent_id: null, waiting_question: null }
    api.steps = [working()]
  })
  afterEach(() => {
    vi.unstubAllGlobals()
    vi.useRealTimers()
  })

  it.each([
    ['completed', 'Running', 'Completed', 'Here is the plan', () => replied()],
    // A closed session never opens again, so the record is right.
    ['closed', 'Closed', 'Closed', 'stopped; the session was closed', () => settledAt({ state: 'closed', questions: [] })],
  ])('shows how the step ended soon after the record reads %s', async (state, until, label, text, ended) => {
    await open()
    expect(screen.getByText('is working on it')).toBeInTheDocument()

    // The step ends between the two reads of a poll: only the record has it.
    const before = { session_id: 'sess-1', steps: api.steps, total_steps: 1 }
    api.getSessionSteps.mockImplementationOnce(async () => before)
    session(state)
    api.steps = [ended()]
    await poll()
    expect(status(until)).toBeInTheDocument()
    expect(screen.getByText('is working on it')).toBeInTheDocument()

    await soon()
    expect(status(label)).toBeInTheDocument()
    expect(screen.queryByText('is working on it')).toBeNull()
    expect(screen.getByText(text)).toBeInTheDocument()
  })

  it.each([
    ['working', 'Running', 'Running', () => working({ step_id: 'cr-2' })],
    ['waiting_on_owner', 'Needs approval', 'Needs approval', () => step({ step_id: 'cr-2' })],
    ['waiting_on_client', 'Waiting on client', 'Waiting on client', () => step({ step_id: 'cr-2', state: 'waiting_on_client', questions: [question(AGENT_ASKED)] })],
    ['failed', 'Completed', 'Failed', () => settledAt({ step_id: 'cr-2', state: 'failed', reason: 'agent_unavailable', questions: [] })],
  ])('reads an idle record again soon after the steps show one that is %s', async (state, until, label, next) => {
    session('completed')
    api.steps = [replied()]
    await open()

    const before = api.record
    session(state)
    api.steps = [replied(), next()]
    api.getSessionRecord.mockImplementationOnce(async () => before)
    await act(async () => { await vi.advanceTimersByTimeAsync(20_100) })
    expect(status(until)).toBeInTheDocument()

    const [recordReads] = reads()
    await soon()
    expect(reads()[0]).toBeGreaterThan(recordReads)
    expect(status(label)).toBeInTheDocument()
  })

  it('shows that the owner is needed when an idle record has steps that work and wait', async () => {
    session('completed')
    api.steps = [step(), working({ step_id: 'cr-2' })]
    await open()

    expect(status('Needs approval')).toBeInTheDocument()
  })

  it.each([
    ['replaces a completed one', () => [replied()], 'completed'],
    ['is the first one', () => [], 'open'],
  ])('reads the steps again soon after the record shows a step that failed at once and %s', async (_name, first, state) => {
    session(state)
    api.steps = first()
    await open()

    const before = { session_id: 'sess-1', steps: api.steps, total_steps: api.steps.length }
    // Every steps read up to the record's misses the new step.
    const seen = Date.now() + 20_100
    api.getSessionSteps.mockImplementation(async (id: string, _token: unknown, _signal: unknown, options?: StepsQuery) =>
      Date.now() < seen ? before : stepsPage(id, options))
    session('failed')
    api.steps = [...api.steps, settledAt({ step_id: 'cr-2', state: 'failed', reason: 'agent_unavailable', questions: [] })]
    await act(async () => { await vi.advanceTimersByTimeAsync(20_000) })
    expect(status('Failed')).toBeInTheDocument()
    expect(screen.queryByText('The agent is not available.')).toBeNull()

    await soon()
    expect(screen.getByText('The agent is not available.')).toBeInTheDocument()
  })

  it.each([
    ['completed', () => [replied()]],
    ['closed', () => [replied()]],
    ['open', () => []],
  ])('reads a session that is %s every 20 s', async (state, steps) => {
    session(state)
    api.steps = steps()
    await open()

    expect(await readsPerMinute()).toEqual([3, 3])
  })

  it('reads no faster than an active session while the steps behind the record cannot load', async () => {
    await open()
    session('completed')
    api.getSessionSteps.mockRejectedValue(new ApiError(503, 'unavailable'))

    expect(await readsPerMinute()).toEqual([15, 15])
  })

  it('reads every 20 s while the first steps of an idle session cannot load', async () => {
    session('completed')
    api.getSessionSteps.mockRejectedValue(new ApiError(503, 'unavailable'))
    await open()

    expect(await readsPerMinute()).toEqual([3, 3])
  })
})
