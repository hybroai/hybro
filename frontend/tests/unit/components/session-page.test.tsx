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
vi.mock('next/navigation', () => ({ useRouter: () => ({ replace: api.replace }) }))
vi.mock('@/lib/auth', () => ({ useAuth: () => ({ getToken: async () => null }) }))
vi.mock('sonner', () => ({ toast: { error: vi.fn(), success: vi.fn() } }))
vi.mock('next/link', () => ({
  default: ({ children, href, ...props }: React.ComponentProps<'a'>) => <a href={String(href)} {...props}>{children}</a>,
}))

import { SessionPage } from '@/components/sessions/session-page'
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

const list = () => screen.findByRole('list', { name: 'Session record' })
const messages = async () => Array.from((await list()).children) as HTMLElement[]
const head = () => screen.getByRole('banner')
const details = () => screen.getByRole('complementary', { name: 'Details' })
const show = (message?: string) => render(<SessionPage sessionId="sess-1" message={message} />)
const showWithClient = () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  renderPlain(<QueryClientProvider client={client}><SessionPage sessionId="sess-1" /></QueryClientProvider>)
  return client
}
const approved = (overrides: Record<string, unknown> = {}) => question({
  outcome: 'answered', answered_by: 'owner', resolved_at: '2026-10-14T09:01:00Z', answers: [{ label: null, text: 'Approve' }], ...overrides,
})
const HOTEL = {
  step_id: 'cr-2', agent_id: 'agent-2', agent_name: 'Hotel Agent', prompt: 'Book a hotel',
  questions: [question({ question_id: 'int-2', items: [{ label: null, text: 'Allow this call to Hotel Agent?' }] })],
}
// Answering one question lets its message go on.
const answers = (answer: () => Promise<unknown> | unknown = () => undefined) =>
  api.answerSessionQuestion.mockImplementation(async (_session: string, id: string) => {
    await answer()
    api.steps = api.steps.map(item => (item.questions as { question_id: string }[]).some(asked => asked.question_id === id)
      ? { ...item, state: 'working', questions: [approved({ question_id: id })] }
      : item)
    if (!api.steps.some(item => item.state === 'waiting_on_owner')) api.record = { ...api.record, state: 'working', waiting_question: null }
  })

const scrolled: Element[] = []
beforeEach(() => {
  scrolled.length = 0
  Element.prototype.scrollIntoView = function (this: Element) { scrolled.push(this) }
})
afterEach(() => { Reflect.deleteProperty(Element.prototype, 'scrollIntoView') })

describe('the head and the details', () => {
  it('shows the title, the status and the facts of the session', async () => {
    api.record = { ...api.record, client: { client_id: 'client_ci', name: 'GitHub Actions', has_token: true }, last_activity_at: new Date(Date.now() - 65_000).toISOString() }
    show()
    expect(await screen.findByRole('heading', { level: 1, name: 'Generate a travel plan' })).toBeInTheDocument()
    expect(await within(head()).findByText('1 message sent')).toBeInTheDocument()
    for (const text of ['Needs approval', 'GitHub Actions', '1 agent', '1 min ago']) expect(within(head()).getByText(text)).toBeInTheDocument()
    expect(document.body.textContent).not.toMatch(/[\u4e00-\u9fff]/)
  })

  it('goes on with "min ago" over answers that are all the same', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    try {
      api.record = { ...api.record, last_activity_at: new Date(Date.now() - 30_000).toISOString() }
      show()
      await list()
      expect(within(head()).getByText('Just now')).toBeInTheDocument()
      await act(async () => { await vi.advanceTimersByTimeAsync(60_000) })
      expect(within(head()).getByText('1 min ago')).toBeInTheDocument()
    } finally {
      vi.useRealTimers()
    }
  })

  it('names Hybro Chat, and says when it waits for you there', async () => {
    api.record = { ...api.record, client: { client_id: 'hybro_orchestrator', name: 'Hybro orchestrator', has_token: false }, state: 'waiting_on_client', waiting_question: null }
    api.steps = [step({ client_id: 'hybro_orchestrator', state: 'waiting_on_client', questions: [question(AGENT_ASKED)] })]
    show()
    expect(await screen.findByText('Waiting for your answer in Chat')).toBeInTheDocument()
    expect(within(head()).getByText('Needs your answer')).toBeInTheDocument()
    expect(within(details()).getByText('Hybro Chat')).toBeInTheDocument()
  })

  it('returns to the list view the owner came from', async () => {
    window.sessionStorage.setItem(SESSION_LIST_QUERY_STORAGE_KEY, 'status=waiting_on_owner')
    show()
    await waitFor(() => expect(screen.getByRole('link', { name: 'Sessions' })).toHaveAttribute('href', '/sessions?status=waiting_on_owner'))
    window.sessionStorage.removeItem(SESSION_LIST_QUERY_STORAGE_KEY)
  })

  it('copies the address of the page, without a linked message, and the session ID', async () => {
    const writeText = vi.fn(async () => undefined)
    vi.stubGlobal('navigator', { ...navigator, clipboard: { writeText } })
    show('cr-1')
    fireEvent.click(await screen.findByRole('button', { name: 'Copy link' }))
    await waitFor(() => expect(toast.success).toHaveBeenCalledWith('Copied'))
    fireEvent.click(screen.getByRole('button', { name: 'Copy session ID' }))
    expect(writeText.mock.calls).toEqual([[`${window.location.origin}/sessions/sess-1`], ['sess-1']])
    vi.unstubAllGlobals()
  })

  it('says when it cannot copy, as on plain HTTP', async () => {
    vi.stubGlobal('navigator', { ...navigator, clipboard: undefined })
    show()
    fireEvent.click(await screen.findByRole('button', { name: 'Copy session ID' }))
    await waitFor(() => expect(toast.error).toHaveBeenCalledWith("Couldn't copy"))
    vi.unstubAllGlobals()
  })

  it('lists the session\'s details, with links to its agents', async () => {
    api.steps = [settledAt({ state: 'completed', result: 'Done', duration_ms: 61_000, questions: [] }), settledAt({ step_id: 'cr-2', state: 'completed', duration_ms: 70_000, questions: [] })]
    show()
    await list()
    const rows = Array.from(details().querySelectorAll('dt')).map(term => [term.textContent, term.nextElementSibling?.textContent])
    expect(rows.map(([label]) => label)).toEqual(['Client', 'Name it gave itself', 'Agents', 'Created', 'Last activity', 'Working time', 'Session ID'])
    expect(Object.fromEntries(rows)).toMatchObject({ Client: 'No token', 'Name it gave itself': '“Buyer agent”', 'Working time': '2 min 11 s', 'Session ID': 'sess-1' })
    expect(Object.fromEntries(rows).Created).toMatch(/^Oct 14, /)
    expect(within(details()).getByRole('link', { name: 'Travel Planner Agent' })).toHaveAttribute('href', '/agents/agent-1')
    // "No token" is not a client and has no page.
    expect(screen.queryByRole('link', { name: 'No token' })).toBeNull()
  })

  it('leaves out the name a client with a token gave itself', async () => {
    api.record = { ...api.record, client: { client_id: 'client_ci', name: 'CI bot', has_token: true } }
    show()
    await list()
    for (const part of [head(), details()]) expect(within(part).getByRole('link', { name: 'CI bot' })).toHaveAttribute('href', '/clients/client_ci')
    expect(within(details()).queryByText('Name it gave itself')).toBeNull()
  })

  it('shows a session without a message, and one that is not there', async () => {
    api.record = { ...api.record, state: 'open', waiting_question: null }
    api.steps = []
    const view = show()
    expect(await screen.findByText('No messages yet.')).toBeInTheDocument()
    expect(within(head()).getByText('Open')).toBeInTheDocument()
    view.unmount()
    api.getSessionRecord.mockRejectedValueOnce(new ApiError(404, 'Session not found'))
    show()
    expect(await screen.findByText('This session was not found.')).toBeInTheDocument()
  })

  it.each([
    ['a 503', new ApiError(503, 'unavailable')],
    ['a network error', new Error('Failed to fetch')],
  ])('offers to try again when the first read fails with %s', async (_name, error) => {
    api.getSessionRecord.mockRejectedValueOnce(error)
    show()
    expect(await screen.findByRole('alert')).toHaveTextContent("This session couldn't load.")
    expect(screen.queryByText('This session was not found.')).toBeNull()

    fireEvent.click(screen.getByRole('button', { name: 'Retry' }))
    expect(await screen.findByRole('list', { name: 'Session record' })).toBeInTheDocument()
  })

  it.each([
    [503, true],
    [404, false],
  ])('after a later read fails with %i, the session stays: %s', async (status, stays) => {
    const client = showWithClient()
    await screen.findByRole('button', { name: 'Approve' })
    api.getSessionRecord.mockImplementation(async () => { throw new ApiError(status, 'Failed') })
    await act(async () => { await client.invalidateQueries() })

    await waitFor(() => expect(client.getQueryCache().getAll().some(query => query.state.status === 'error')).toBe(true))
    expect(screen.queryByText('This session was not found.') === null).toBe(stays)
    expect(screen.queryByRole('button', { name: 'Approve' }) !== null).toBe(stays)
  })
})

describe('close and delete', () => {
  const closeButton = () => screen.getByRole('button', { name: 'Close session' })
  const deleteButton = () => within(details()).getByRole('button', { name: 'Delete' })
  const confirmClose = async () => {
    fireEvent.click(await screen.findByRole('button', { name: 'Close session' }))
    fireEvent.click(within(await screen.findByRole('alertdialog', { name: 'Close this session?' })).getByRole('button', { name: 'Close session' }))
  }
  const confirmDelete = async () => {
    await screen.findByRole('complementary', { name: 'Details' })
    fireEvent.click(deleteButton())
    fireEvent.click(within(await screen.findByRole('alertdialog', { name: 'Delete this session?' })).getByRole('button', { name: 'Delete' }))
  }

  it('closes the session after confirmation, and says so at the end', async () => {
    api.closeSession.mockImplementationOnce(async id => {
      api.record = { ...api.record, status: 'closed', state: 'closed', closed_at: '2026-10-14T09:06:00Z', waiting_question: null }
      return { session_id: id, status: 'closed' }
    })
    show()
    await confirmClose()
    await waitFor(() => expect(api.closeSession).toHaveBeenCalledWith('sess-1', expect.any(Function)))
    expect(await screen.findByText('The session was closed')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Close session' })).toBeNull()
    expect(deleteButton()).toBeEnabled()
  })

  it('deletes the session after confirmation and goes back to the list', async () => {
    show()
    await confirmDelete()
    await waitFor(() => expect(api.replace).toHaveBeenCalledWith('/sessions'))
    expect(api.deleteSession).toHaveBeenCalledWith('sess-1', expect.any(Function))
    expect(toast.success).toHaveBeenCalledWith('Session deleted.')
  })

  it('keeps the session when the delete is not confirmed', async () => {
    show()
    await list()
    fireEvent.click(deleteButton())
    expect(await screen.findByRole('alertdialog')).toHaveTextContent('Its messages and files are deleted for good. This cannot be undone.')
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))
    expect(api.deleteSession).not.toHaveBeenCalled()
  })

  it.each([
    ['a 503', new ApiError(503, 'refused', { detail: { code: 'step_store_unavailable', message: 'unavailable' } })],
    ['a 500', new ApiError(500, 'failed')],
  ])('stays on the session after %s, which deleted nothing', async (_name, error) => {
    api.deleteSession.mockRejectedValueOnce(error)
    show()
    await confirmDelete()
    await waitFor(() => expect(toast.error).toHaveBeenCalledWith("The session couldn't be deleted. Try again."))
    expect(api.replace).not.toHaveBeenCalled()
    expect(toast.success).not.toHaveBeenCalled()
    expect(deleteButton()).toBeEnabled()
  })

  it('goes back to the list when another delete already removed the session', async () => {
    api.deleteSession.mockRejectedValueOnce(new ApiError(404, 'refused', { detail: { code: 'session_not_found' } }))
    show()
    await confirmDelete()
    await waitFor(() => expect(api.replace).toHaveBeenCalledWith('/sessions'))
    expect(toast.success).toHaveBeenCalledWith('The session was already deleted.')
    // The page is leaving: neither button comes back.
    expect(deleteButton()).toBeDisabled()
    expect(closeButton()).toBeDisabled()
  })

  it('stops reading the session while its delete runs', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    try {
      const pendingDelete = deferred<unknown>()
      api.deleteSession.mockImplementationOnce(() => pendingDelete.promise)
      show()
      await confirmDelete()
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
    show()
    await confirmClose()
    await waitFor(() => expect(deleteButton()).toBeDisabled())
    await act(async () => { pendingClose.resolve({ session_id: 'sess-1', status: 'open' }) })
    await waitFor(() => expect(deleteButton()).toBeEnabled())
  })
})

describe('a held message', () => {
  const button = async (index: number, name: string) => within((await messages())[index]).getByRole('button', { name })

  it('shows the whole text, its hidden characters, the rule\'s question and two buttons', async () => {
    const long = `Generate a travel plan\u202e. ${'word '.repeat(400)}The end.`
    api.steps = [step({ prompt: long })]
    show()
    const [held] = await messages()
    expect(held).toHaveAccessibleName('Message 1, No token to Travel Planner Agent')
    expect(held).toHaveTextContent('Generate a travel plan?. word')
    expect(held).toHaveTextContent('The end.')
    expect(within(held).getByText('This message needs your approval. Travel Planner Agent has not seen it yet.')).toBeInTheDocument()
    expect(within(held).getByText('Allow this call to Travel Planner Agent - Trip planning?')).toBeInTheDocument()
    expect(within(held).getAllByRole('button').map(item => item.textContent)).toEqual(['Reject', 'Approve'])
  })

  it.each([
    ['Approve', 'approve'],
    ['Reject', 'refuse'],
  ])('is answered with %s, and reads the session once', async (name, answer) => {
    answers()
    show()
    const decide = await button(0, name)
    api.getSessionRecord.mockClear()
    api.getSessionSteps.mockClear()
    fireEvent.click(decide)

    await waitFor(() => expect(screen.queryByRole('button', { name })).toBeNull())
    expect(api.answerSessionQuestion.mock.calls.map(call => call.slice(0, 3))).toEqual([['sess-1', 'int-1', answer]])
    expect(api.getSessionRecord).toHaveBeenCalledTimes(1)
    expect(api.getSessionSteps).toHaveBeenCalledTimes(1)
  })

  it('answers each held message\'s own question', async () => {
    api.steps = [step(), step(HOTEL)]
    answers()
    show()
    fireEvent.click(await button(1, 'Reject'))
    await waitFor(() => expect(api.answerSessionQuestion).toHaveBeenLastCalledWith('sess-1', 'int-2', 'refuse', expect.any(Function)))
    await waitFor(async () => expect(within((await messages())[1]).queryByRole('button')).toBeNull())
    expect(await button(0, 'Approve')).toBeInTheDocument()
  })

  it('stays off, with the focus, until a read shows the result, and then gives the focus to the message', async () => {
    const saved = deferred<void>()
    answers(() => saved.promise)
    show()
    const approve = await button(0, 'Approve')
    approve.focus()
    fireEvent.click(approve)
    fireEvent.click(approve)
    fireEvent.click(await button(0, 'Reject'))
    expect(approve).toHaveAttribute('aria-disabled', 'true')
    expect(approve).toHaveFocus()
    expect(api.answerSessionQuestion).toHaveBeenCalledTimes(1)
    await act(async () => { saved.resolve() })
    await waitFor(() => expect(approve).not.toBeInTheDocument())
    expect((await messages())[0]).toHaveFocus()
    expect(scrolled).toEqual([])
  })

  it('leaves the focus where the owner put it, and moves none for an answer from another window', async () => {
    const saved = deferred<void>()
    answers(() => saved.promise)
    api.steps = [step(), step(HOTEL)]
    const client = showWithClient()
    fireEvent.click(await button(0, 'Approve'))
    screen.getByRole('searchbox', { name: 'Find in session' }).focus()
    await act(async () => { saved.resolve() })
    await waitFor(async () => expect(within((await messages())[0]).queryByRole('button')).toBeNull())
    expect(screen.getByRole('searchbox', { name: 'Find in session' })).toHaveFocus()

    ;(document.activeElement as HTMLElement).blur()
    api.steps = [api.steps[0], step({ ...HOTEL, state: 'working', questions: [approved({ question_id: 'int-2' })] })]
    await act(async () => { await client.invalidateQueries() })
    await waitFor(() => expect(screen.queryByRole('button', { name: 'Approve' })).toBeNull())
    expect(document.body).toHaveFocus()
  })

  it('takes only the first click of a double click', async () => {
    api.steps = [step(), step(HOTEL)]
    answers()
    show()
    fireEvent.click(await button(1, 'Approve'), { detail: 2 })
    expect(api.answerSessionQuestion).not.toHaveBeenCalled()
    fireEvent.click(await button(1, 'Approve'), { detail: 1 })
    expect(api.answerSessionQuestion).toHaveBeenCalledTimes(1)
  })

  it('reads the session again, without an error, when the question was decided elsewhere', async () => {
    api.answerSessionQuestion.mockImplementationOnce(async () => {
      api.steps = [settledAt({ state: 'rejected', questions: [approved({ answers: [{ label: null, text: 'Reject' }] })] })]
      throw new ApiError(409, 'Conflict', { detail: { code: 'question_not_pending' } })
    })
    show()
    fireEvent.click(await button(0, 'Approve'))
    expect(await screen.findByText('You rejected this message, so Travel Planner Agent never saw it')).toBeInTheDocument()
    expect(screen.queryByRole('alert')).toBeNull()
  })

  describe.each([
    ['a 503', new ApiError(503, 'Service Unavailable')],
    ['a 404', new ApiError(404, 'Not Found')],
    ['a network error', new TypeError('Failed to fetch')],
  ])('after %s', (_name, error) => {
    it('says that nobody knows, and can be answered again', async () => {
      answers()
      api.answerSessionQuestion.mockImplementationOnce(async () => { throw error })
      show()
      const approve = await button(0, 'Approve')
      api.getSessionSteps.mockClear()
      fireEvent.click(approve)
      expect(await screen.findByRole('alert')).toHaveTextContent("Hybro couldn't confirm your answer. Try again.")
      await waitFor(() => expect(api.getSessionSteps).toHaveBeenCalledTimes(1))
      expect(approve).toHaveAttribute('aria-disabled', 'false')
      fireEvent.click(approve)
      await waitFor(() => expect(screen.queryByRole('button', { name: 'Approve' })).toBeNull())
      expect(api.answerSessionQuestion).toHaveBeenCalledTimes(2)
    })

    it('shows a saved answer with the read, and gives the focus to the message', async () => {
      answers(() => { throw error })
      api.answerSessionQuestion.mockImplementationOnce(async () => {
        api.steps = [step({ state: 'working', questions: [approved()] })]
        throw error
      })
      show()
      const approve = await button(0, 'Approve')
      approve.focus()
      fireEvent.click(approve)
      expect(await screen.findByText('You approved this message')).toBeInTheDocument()
      expect(approve).not.toBeInTheDocument()
      expect((await messages())[0]).toHaveFocus()
    })
  })

  it('is where Review request goes: to the oldest one, without its filter', async () => {
    api.steps = [settledAt({ step_id: 'cr-0', state: 'completed', result: 'Done', questions: [] }), step(), step(HOTEL)]
    show()
    await list()
    expect(scrolled).toEqual([])
    fireEvent.click(screen.getByRole('button', { name: 'Only Hotel Agent' }))
    expect(await messages()).toHaveLength(1)
    fireEvent.click(screen.getByRole('button', { name: 'Review request' }))
    expect(await messages()).toHaveLength(3)
    expect((await messages())[1]).toHaveFocus()
    expect(scrolled).toEqual([(await messages())[1]])
  })
})

describe('a linked message', () => {
  beforeEach(() => { api.record = { ...api.record, waiting_question: null, state: 'completed' } })

  it('is read however old it is, shown once, and stays loaded', async () => {
    api.steps = numbered(120)
    show('cr-5')
    await screen.findByText('Prompt 5')
    expect(stepCalls()).toEqual([{ limit: 50 }, { since: 'cr-5' }])
    expect(prompts()).toHaveLength(115)
    const target = (await messages())[0]
    expect(target).toHaveAccessibleName('Message 6, No token to Travel Planner Agent')
    expect(target).toHaveFocus()
    expect(scrolled).toEqual([target])
  })

  it('opens at the top with a wrong one, and says nothing', async () => {
    api.steps = numbered(60)
    show('nothing')
    await screen.findByText('Prompt 59')
    expect(prompts()).toHaveLength(50)
    expect(scrolled).toEqual([])
    expect(toast.error).not.toHaveBeenCalled()
  })

  it('and the held one are both shown, though both are older than the newest 50', async () => {
    api.steps = numbered(120)
    api.steps[3] = step({ step_id: 'cr-3', prompt: 'Prompt 3' })
    api.record = { ...DEFAULT_RECORD, waiting_question: { ...(DEFAULT_RECORD.waiting_question as object), step_id: 'cr-3' } }
    show('cr-10')
    expect(await screen.findByText('Prompt 3')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Approve' })).toBeInTheDocument()
    expect((await messages())[7]).toHaveFocus()
  })
})

describe('find, lanes and files', () => {
  const NOTES = { file_id: 'a'.repeat(32), name: 'notes.txt', mime_type: 'text/plain', size_bytes: 5 }
  const find = (value: string) => fireEvent.change(screen.getByRole('searchbox', { name: 'Find in session' }), { target: { value } })
  beforeEach(() => { api.record = { ...api.record, waiting_question: null, state: 'completed' } })

  it('keeps only the boxes that hold the words, and shows all again', async () => {
    api.steps = [
      settledAt({ state: 'completed', prompt: 'Plan Kyoto', result: 'Day one', questions: [approved()] }),
      settledAt({ ...HOTEL, state: 'completed', result: 'Booked in Kyoto', questions: [] }),
    ]
    show()
    await list()
    expect(screen.queryByRole('button', { name: 'Show all' })).toBeNull()
    find('kyoto')
    expect(await messages()).toHaveLength(2)
    for (const text of ['Plan Kyoto', 'Booked in Kyoto']) expect(screen.getByText(text)).toBeInTheDocument()
    for (const text of ['Day one', 'Book a hotel', 'You approved this message']) expect(screen.queryByText(text)).toBeNull()
    find('nowhere')
    expect(screen.getByText('No messages match.')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Show all' }))
    expect(screen.getByRole('searchbox', { name: 'Find in session' })).toHaveFocus()
    expect(screen.getByText('Day one')).toBeInTheDocument()
    expect(screen.getByRole('searchbox', { name: 'Find in session' })).toHaveValue('')

    // A tap must not open a phone's keyboard over the messages.
    find('nowhere')
    screen.getByRole('searchbox', { name: 'Find in session' }).blur()
    fireEvent.click(screen.getByRole('button', { name: 'Show all' }), { detail: 1 })
    expect(screen.getByRole('searchbox', { name: 'Find in session' })).not.toHaveFocus()
  })

  it('leaves the focus in the find box when the linked message comes while someone types', async () => {
    api.steps = numbered(60)
    api.getSessionSteps
      .mockImplementationOnce(async (id: string) => stepsPage(id, { limit: 50 }))
      .mockRejectedValueOnce(new ApiError(503, 'unavailable'))
    show('cr-2')
    await waitFor(async () => expect(await messages()).toHaveLength(50))
    const box = screen.getByRole('searchbox', { name: 'Find in session' })
    box.focus()
    const { agent_name } = api.steps[2]
    find(String(agent_name))
    await waitFor(async () => expect(await messages()).toHaveLength(60))
    expect(box).toHaveFocus()
  })

  it('reads every message first, and never says that none matches before', async () => {
    api.steps = numbered(260)
    show()
    await screen.findByText('Prompt 259')
    const all = deferred<ReturnType<typeof stepsPage>>()
    api.getSessionSteps.mockImplementationOnce(() => all.promise)
    find('Prompt 3 ')
    find('Prompt 3')
    find('nowhere')
    await waitFor(() => expect(screen.getByText('Loading the older messages')).toBeInTheDocument())
    expect(screen.queryByText('No messages match.')).toBeNull()
    expect(screen.queryByRole('button', { name: /Show earlier/ })).toBeNull()
    await act(async () => { all.resolve(stepsPage('sess-1')) })
    expect(await screen.findByText('No messages match.')).toBeInTheDocument()
    find('Prompt 25')
    expect(prompts()).toHaveLength(11)
    expect(stepCalls()).toEqual([{ limit: 50 }, null])
  })

  it('says when the older ones cannot load, and tries again', async () => {
    api.steps = numbered(60)
    show()
    await screen.findByText('Prompt 59')
    api.getSessionSteps.mockRejectedValueOnce(new ApiError(503, 'unavailable'))
    find('Prompt 2')
    expect(await screen.findByText("Some older messages couldn't load.")).toBeInTheDocument()
    expect(prompts()).toHaveLength(10)
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }))
    await waitFor(() => expect(prompts()).toHaveLength(11))
    expect(screen.queryByText("Some older messages couldn't load.")).toBeNull()
  })

  it('does not scroll for older messages while a filter is on', async () => {
    const scrollBy = vi.spyOn(window, 'scrollBy').mockImplementation(() => undefined)
    vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function (this: HTMLElement) {
      return { top: this.parentElement ? Array.from(this.parentElement.children).indexOf(this) * 100 : 0 } as DOMRect
    })
    api.steps = numbered(60)
    show()
    await screen.findByText('Prompt 59')
    find('Prompt')
    await screen.findByText('Prompt 0')
    expect(scrollBy).not.toHaveBeenCalled()
    vi.restoreAllMocks()
  })

  it('shows the messages of one agent, and all again', async () => {
    api.steps = [settledAt({ state: 'completed', questions: [] }), settledAt({ ...HOTEL, state: 'completed', questions: [] })]
    show()
    await list()
    const only = screen.getByRole('button', { name: 'Only Hotel Agent' })
    fireEvent.click(only)
    expect(only).toHaveAttribute('aria-pressed', 'true')
    expect((await messages()).map(item => item.getAttribute('aria-label'))).toEqual(['Message 2, No token to Hotel Agent'])
    fireEvent.click(only)
    expect(await messages()).toHaveLength(2)
  })

  it('has no lanes for a single message', async () => {
    show()
    await list()
    expect(screen.queryByRole('button', { name: /^Only / })).toBeNull()
  })

  it('lists each file once, and counts them when every message is loaded', async () => {
    api.steps = [settledAt({ state: 'completed', files: [NOTES], questions: [] }), settledAt({ step_id: 'cr-2', state: 'completed', files: [NOTES], questions: [] })]
    show()
    await list()
    const tab = screen.getByRole('tab', { name: 'Files (1)' })
    fireEvent.mouseDown(tab)
    const rows = within(await screen.findByRole('tabpanel')).getAllByRole('button')
    expect(rows).toHaveLength(1)
    expect(rows[0]).toHaveTextContent('notes.txt')
    expect(rows[0]).toHaveTextContent('The client')
    expect(rows[0]).toHaveTextContent('5 B')
  })

  it('reads every message for the Files tab, also when it opens before the first ones are there', async () => {
    api.steps = numbered(60)
    const first = deferred<ReturnType<typeof stepsPage>>()
    api.getSessionSteps.mockImplementationOnce(() => first.promise)
    show()
    fireEvent.mouseDown(await screen.findByRole('tab', { name: 'Files' }))
    await act(async () => { first.resolve(stepsPage('sess-1', { limit: 50 })) })
    expect(await screen.findByRole('tab', { name: 'Files (0)' })).toBeInTheDocument()
    expect(screen.getByText('No files in this session.')).toBeInTheDocument()
    expect(stepCalls()).toEqual([{ limit: 50 }, null])
  })

  it('says in the Files tab and beside the find box when the first messages cannot be read', async () => {
    api.getSessionSteps.mockRejectedValue(new ApiError(503, 'unavailable'))
    show()
    const failed = "The record couldn't load. It refreshes automatically."
    expect(await screen.findByText(failed)).toBeInTheDocument()
    fireEvent.mouseDown(screen.getByRole('tab', { name: 'Files' }))
    find('kyoto')
    for (const part of [screen.getByRole('tabpanel', { name: 'Files' }), screen.getByRole('region', { name: 'Conversation' })]) {
      expect(within(part).getByText(failed)).toBeInTheDocument()
    }
    expect(screen.queryByText('Loading the older messages')).toBeNull()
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
const earlierButton = () => screen.queryByRole('button', { name: /Show earlier messages/ })

function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (error: unknown) => void
  const promise = new Promise<T>((done, fail) => { resolve = done; reject = fail })
  return { promise, resolve, reject }
}

async function poll() {
  await act(async () => { await vi.advanceTimersByTimeAsync(4_000) })
}

describe('SessionPage steps paging', () => {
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
    render(<SessionPage sessionId="sess-1" />)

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
    render(<SessionPage sessionId="sess-1" />)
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
    render(<SessionPage sessionId="sess-1" />)
    await screen.findByText('Prompt 49')
    expect(earlierButton()).toBeNull()
  })

  it('keeps the anchor and the loaded steps when the earlier read misses it', async () => {
    api.steps = numbered(60)
    render(<SessionPage sessionId="sess-1" />)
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
    render(<SessionPage sessionId="sess-1" />)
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
    render(<SessionPage sessionId="sess-1" />)
    await screen.findByText('Prompt 59')
    api.getSessionSteps.mockRejectedValueOnce(new ApiError(503, 'unavailable'))

    fireEvent.click(earlierButton()!)

    await waitFor(() => expect(toast.error).toHaveBeenCalledWith("Earlier messages couldn't load. Try again."))
    expect(screen.getByText("Couldn't refresh. Retrying.")).toBeInTheDocument()
    expect(prompts()).toHaveLength(50)
    expect(earlierButton()).toBeEnabled()
    await poll()
    expect(stepCalls().at(-1)).toEqual({ since: 'cr-10' })
  })

  it('shows the full error only when nothing has loaded', async () => {
    api.steps = numbered(3)
    api.getSessionSteps.mockRejectedValueOnce(new ApiError(503, 'unavailable'))
    render(<SessionPage sessionId="sess-1" />)

    expect(await screen.findByText('The record couldn\'t load. It refreshes automatically.')).toBeInTheDocument()
    expect(screen.queryByText("Couldn't refresh. Retrying.")).toBeNull()
  })

  it('reads the newest again when the anchor step is gone', async () => {
    api.steps = numbered(60)
    render(<SessionPage sessionId="sess-1" />)
    await screen.findByText('Prompt 59')
    api.steps = api.steps.slice(11)

    await poll()
    await poll()

    expect(stepCalls()).toEqual([{ limit: 50 }, { since: 'cr-10' }, { limit: 50 }])
  })

  it('writes no anchor from a poll the earlier read canceled', async () => {
    api.steps = numbered(60)
    render(<SessionPage sessionId="sess-1" />)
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
    render(<SessionPage sessionId="sess-1" />)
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
    render(<SessionPage sessionId="sess-1" />)
    await screen.findByText('Prompt 59')
    expect(scrollBy).not.toHaveBeenCalled()

    fireEvent.click(earlierButton()!)
    await screen.findByText('Prompt 0')

    // Ten steps came in above the one the reader was at.
    expect(scrollBy).toHaveBeenCalledTimes(1)
    expect(scrollBy).toHaveBeenCalledWith(0, 1_000)
    vi.restoreAllMocks()
  })

  it('counts every message of the session in the head', async () => {
    api.steps = numbered(60)
    render(<SessionPage sessionId="sess-1" />)
    await screen.findByText('Prompt 59')
    expect(prompts()).toHaveLength(50)
    expect(within(head()).getByText('60 messages sent')).toBeInTheDocument()
  })

  it('shows no messages and no button for a session without a step', async () => {
    api.steps = []
    render(<SessionPage sessionId="sess-1" />)
    expect(await screen.findByText('No messages yet.')).toBeInTheDocument()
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
    renderPlain(<QueryClientProvider client={client}><SessionPage sessionId="sess-1" /></QueryClientProvider>)
    await screen.findByText('Prompt 59')

    fireEvent.click(earlierButton()!)

    await waitFor(() => expect(toast.error).toHaveBeenCalledWith("Earlier messages couldn't load. Try again."))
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
          {shown ? <SessionPage sessionId="sess-1" /> : null}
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
    const view = render(<SessionPage sessionId="sess-1" />)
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

describe('SessionPage polling', () => {
  const working = (overrides: Record<string, unknown> = {}) => step({ state: 'working', questions: [], ...overrides })
  const replied = (overrides: Record<string, unknown> = {}) => settledAt({ state: 'completed', result: 'Here is the plan', questions: [], ...overrides })
  const session = (state: string) => { api.record = { ...api.record, state, status: state === 'closed' ? 'closed' : 'open' } }
  const open = async () => {
    render(<SessionPage sessionId="sess-1" />)
    await screen.findByRole('complementary', { name: 'Details' })
    await waitFor(() => expect(api.getSessionSteps).toHaveBeenCalled())
    await act(async () => { await vi.advanceTimersByTimeAsync(0) })
  }
  // One active poll and the time its reads and their render take.
  const soon = async () => {
    await act(async () => { await vi.advanceTimersByTimeAsync(4_100) })
  }
  const reads = () => [api.getSessionRecord.mock.calls.length, api.getSessionSteps.mock.calls.length]
  const status = (label: string) => within(head()).queryByText(label)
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
    ['closed', 'Closed', 'Closed', 'The session was closed before Travel Planner Agent answered', () => settledAt({ state: 'closed', questions: [] })],
  ])('shows how the step ended soon after the record reads %s', async (state, until, label, text, ended) => {
    await open()
    expect(screen.getByText('Working on it')).toBeInTheDocument()

    // The step ends between the two reads of a poll: only the record has it.
    const before = { session_id: 'sess-1', steps: api.steps, total_steps: 1 }
    api.getSessionSteps.mockImplementationOnce(async () => before)
    session(state)
    api.steps = [ended()]
    await poll()
    expect(status(until)).toBeInTheDocument()
    expect(screen.getByText('Working on it')).toBeInTheDocument()

    await soon()
    expect(status(label)).toBeInTheDocument()
    expect(screen.queryByText('Working on it')).toBeNull()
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
