import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor, within } from '../../utils/test-utils'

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
    conversation_id: 'conv-1',
    closed_at: null,
  } as Record<string, unknown>,
  steps: [] as Record<string, unknown>[],
  pending: [] as Record<string, unknown>[],
  getSessionRecord: vi.fn(),
  getSessionSteps: vi.fn(),
  closeSession: vi.fn(async (id: string) => ({ session_id: id, status: 'closed' })),
  deleteSession: vi.fn(async (id: string): Promise<unknown> => ({ session_id: id, status: 'deleted' })),
  replace: vi.fn(),
  fetchPendingHitlRequests: vi.fn(),
  respondToHitlBatch: vi.fn(async () => ({ status: 'accepted', request_id: 'q1' })),
  cancelHitl: vi.fn(async () => ({ status: 'canceled', interaction_id: 'int-1', interaction_version: 4 })),
}))

vi.mock('@/lib/api/session', () => ({
  getSessionRecord: api.getSessionRecord,
  getSessionSteps: api.getSessionSteps,
  closeSession: api.closeSession,
  deleteSession: api.deleteSession,
}))
vi.mock('next/navigation', () => ({ useRouter: () => ({ replace: api.replace }) }))
vi.mock('@/lib/api/hitl', () => ({
  fetchPendingHitlRequests: api.fetchPendingHitlRequests,
  respondToHitlBatch: api.respondToHitlBatch,
  cancelHitl: api.cancelHitl,
}))
vi.mock('@/lib/auth', () => ({ useAuth: () => ({ getToken: async () => null }) }))
vi.mock('sonner', () => ({ toast: { error: vi.fn(), success: vi.fn() } }))
import { toast } from 'sonner'
import { ApiError } from '@/lib/api-client'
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
    asked_by: 'agent',
    prompt_type: 'text',
    asked_at: '2026-10-14T09:00:06Z',
    items: [{ label: 'Destination', text: 'Which destination?' }],
    outcome: 'pending',
    resolved_at: null,
    answers: [],
    answered_by: null,
    answered_by_client_id: null,
    answered_by_person: null,
    replies: [],
    ...overrides,
  }
}

function step(overrides: Record<string, unknown> = {}) {
  return {
    step_id: 'cr-1',
    client_id: 'no_token',
    prompt: 'Generate a travel plan',
    agent_id: 'agent-1',
    agent_name: 'Travel Planner Agent',
    skill: 'Trip planning',
    chosen_by: 'named',
    state: 'waiting_on_owner',
    reason: null,
    result: null,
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

beforeEach(() => {
  api.record = { ...DEFAULT_RECORD }
  api.steps = [step()]
  api.pending = [{
    request_id: 'q1', message_id: 'm', source: 'agent', agent_name: 'Travel Planner Agent',
    prompt: 'Which destination?', prompt_type: 'text', status: 'pending', created_at: '2026-10-14T09:00:06Z',
    interaction_id: 'int-1', interaction_version: 3, client_request_id: 'cr-1',
  }]
  api.getSessionRecord.mockImplementation(async () => api.record)
  api.getSessionSteps.mockImplementation(async (id: string) => ({ session_id: id, steps: api.steps }))
  api.fetchPendingHitlRequests.mockImplementation(async () => ({ requests: api.pending }))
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
    expect(within(record).getByText('needs your answer below')).toBeInTheDocument()
    // The question itself is only in the card, not repeated in the record.
    expect(within(record).queryByText('Which destination?')).toBeNull()
    const card = await screen.findByRole('region', { name: 'Travel Planner Agent needs your input' })
    expect(within(card).getByText('Which destination?')).toBeInTheDocument()
    expect(screen.queryByRole('textbox', { name: /message/i })).toBeNull()
    expect(document.body.textContent).not.toMatch(/[\u4e00-\u9fff]/)
  })

  it('shows each registered agent\'s own avatar and a generic one for the external client', async () => {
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
    expect(within(panel).getByText('Needs you')).toBeInTheDocument()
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

  it('answers a pending question', async () => {
    render(<SessionRecordView sessionId="sess-1" />)
    fireEvent.change(await screen.findByPlaceholderText('Type your answer…'), { target: { value: 'Kyoto' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send' }))

    await waitFor(() => expect(api.respondToHitlBatch).toHaveBeenCalledWith(
      'conv-1', 'int-1', [{ requestId: 'q1', answer: 'Kyoto' }], 'cr-1', expect.any(Function),
    ))
  })

  it('rejects the request with its interaction version', async () => {
    render(<SessionRecordView sessionId="sess-1" />)
    fireEvent.click(await screen.findByRole('button', { name: 'Reject' }))
    fireEvent.click(await screen.findByRole('button', { name: 'Reject request' }))

    await waitFor(() => expect(api.cancelHitl).toHaveBeenCalledWith(
      'conv-1', 'int-1', 3, expect.any(String), expect.any(Function),
    ))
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

  it('says a delete still stopping a request finishes in the background', async () => {
    api.deleteSession.mockRejectedValueOnce(new ApiError(503, 'session_delete_incomplete'))
    render(<SessionRecordView sessionId="sess-1" />)
    const panel = await screen.findByRole('complementary', { name: 'Details' })
    fireEvent.click(within(panel).getByRole('button', { name: 'Delete session' }))
    fireEvent.click(await screen.findByRole('button', { name: 'Delete' }))

    await waitFor(() => expect(api.replace).toHaveBeenCalledWith('/sessions'))
    expect(toast.success).toHaveBeenCalledWith(
      'The session is being deleted. The delete will finish in the background.',
    )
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

  it('tells the story of an answered request with the owner\'s answer, the reply and the skill', async () => {
    api.pending = []
    api.record = { ...api.record, state: 'completed' }
    api.steps = [settledAt({
      state: 'completed',
      result: 'Day 1: Fushimi Inari',
      duration_ms: 61000,
      questions: [question({ outcome: 'answered', resolved_at: '2026-10-14T09:01:00Z', answers: [{ label: 'Destination', text: 'Kyoto' }], answered_by: 'owner' })],
    })]
    render(<SessionRecordView sessionId="sess-1" />)

    const record = await screen.findByRole('list', { name: 'Session record' })
    expect(await within(record).findByText('Day 1: Fushimi Inari')).toBeInTheDocument()
    expect(within(record).getByText('asked you')).toBeInTheDocument()
    expect(within(record).getByText('Which destination?')).toBeInTheDocument()
    expect(within(record).getByText('answered')).toBeInTheDocument()
    expect(within(record).getByText('Kyoto')).toBeInTheDocument()
    expect(within(record).getAllByText('Destination')).toHaveLength(2)
    expect(within(record).getByText('replied after 1m 1s')).toBeInTheDocument()
    expect(within(record).getByText('Skill: Trip planning')).toBeInTheDocument()
    expect(screen.queryByRole('region', { name: /needs your input/ })).toBeNull()
    api.record = { ...api.record, state: 'waiting_on_owner' }
  })

  it('folds a long reply behind Show full reply', async () => {
    api.pending = []
    api.steps = [settledAt({ state: 'completed', result: 'Line\n'.repeat(20), questions: [] })]
    render(<SessionRecordView sessionId="sess-1" />)
    fireEvent.click(await screen.findByRole('button', { name: 'Show full reply' }))
    expect(screen.getByRole('button', { name: 'Show less' })).toBeInTheDocument()
  })

  it('shows a call the check rules denied with the rule sentence', async () => {
    api.pending = []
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
    api.pending = []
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
    expect(within(record).getByText('rejected the request')).toBeInTheDocument()
    expect(within(record).getAllByText('Your check rules')).toHaveLength(1)
  })

  it.each([
    ['no_token', 'no_token', 'No token'],
    ['other-client', 'no_token', 'A client'],
    ['no_token', null, 'A client'],
  ])('names the client %s (Step client %s) that answered for the owner', async (clientId, stepClient, name) => {
    api.pending = []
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
    const answered = within(record).getByText('answered for you').closest('li') as HTMLElement
    expect(within(answered).getByText(name)).toBeInTheDocument()
    expect(within(answered).getByText('Kyoto')).toBeInTheDocument()
  })

  it('says when a person gave the answer', async () => {
    api.pending = []
    api.record = { ...api.record, state: 'completed' }
    api.steps = [settledAt({
      state: 'completed',
      questions: [question({
        outcome: 'answered',
        resolved_at: '2026-10-14T09:01:00Z',
        answers: [{ label: 'Destination', text: 'Kyoto' }],
        answered_by: 'client',
        answered_by_client_id: 'no_token',
        answered_by_person: true,
      })],
    })]
    render(<SessionRecordView sessionId="sess-1" />)

    const record = await screen.findByRole('list', { name: 'Session record' })
    expect(await within(record).findByText('A person gave this answer.')).toBeInTheDocument()
  })

  it('says when the record does not say who answered', async () => {
    api.pending = []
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

  it('credits a client\'s refusal of a check rule question to the client', async () => {
    api.pending = []
    api.steps = [settledAt({
      state: 'rejected',
      questions: [question({
        asked_by: 'system',
        prompt_type: 'approval',
        items: [{ label: null, text: 'Allow Travel Planner Agent to book?' }],
        outcome: 'answered',
        resolved_at: '2026-10-14T09:01:00Z',
        answers: [{ label: null, text: 'Reject' }],
        answered_by: 'client',
        answered_by_client_id: 'no_token',
      })],
    })]
    render(<SessionRecordView sessionId="sess-1" />)

    const record = await screen.findByRole('list', { name: 'Session record' })
    const rejected = within(record).getByText('rejected the request').closest('li') as HTMLElement
    expect(within(rejected).getByText('No token')).toBeInTheDocument()
    expect(within(rejected).queryByText('You')).toBeNull()
    expect(within(record).getAllByText('rejected the request')).toHaveLength(1)
  })

  it('shows a Step the closed session stopped', async () => {
    api.pending = []
    api.record = { ...api.record, status: 'closed', state: 'closed' }
    api.steps = [step({ state: 'closed', questions: [] })]
    render(<SessionRecordView sessionId="sess-1" />)

    const record = await screen.findByRole('list', { name: 'Session record' })
    expect(within(record).getByText('stopped; the session was closed')).toBeInTheDocument()
    expect(within(record).queryByText(/is working on it/)).toBeNull()
  })

  it.each([
    ['provider_error', 'The model provider returned an error.'],
    ['agent_timeout', 'The request failed.'],
    ['The agent stopped responding.', 'The agent stopped responding.'],
  ])('shows the failure %s as %s', async (reason, text) => {
    api.pending = []
    api.steps = [settledAt({ state: 'failed', reason, questions: [] })]
    render(<SessionRecordView sessionId="sess-1" />)

    const record = await screen.findByRole('list', { name: 'Session record' })
    expect(within(record).getByText(text)).toBeInTheDocument()
    if (reason !== text) expect(within(record).queryByText(reason)).toBeNull()
  })

  it.each(['canceled', 'canceled:room_closed'])('shows a Step that failed as %s as canceled', async (reason) => {
    api.pending = []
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
        questions: [question({ question_id: 'int-2', items: [{ label: 'Budget', text: 'What budget?' }] })],
      }),
    ]
    render(<SessionRecordView sessionId="sess-1" />)

    const record = await screen.findByRole('list', { name: 'Session record' })
    // The bar answers int-1; the second step's question shows its own text.
    expect(within(record).getAllByText('needs your answer below')).toHaveLength(1)
    expect(within(record).getByText('What budget?')).toBeInTheDocument()
    expect(within(record).queryByText('Which destination?')).toBeNull()
  })

  it('credits a Step its client canceled to the client', async () => {
    api.pending = []
    api.steps = [settledAt({ state: 'failed', reason: 'canceled:client_canceled', duration_ms: 2000, questions: [] })]
    render(<SessionRecordView sessionId="sess-1" />)

    const record = await screen.findByRole('list', { name: 'Session record' })
    const canceled = within(record).getByText('canceled the request').closest('li') as HTMLElement
    expect(within(canceled).getByText('No token')).toBeInTheDocument()
    expect(within(record).queryByText('stopped after 2s; the request was canceled')).toBeNull()
  })

  it('shows the spinner for a Step still working after an answered question', async () => {
    api.pending = []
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
    const asked = within(record).getByText('needs your answer below').closest('li') as HTMLElement
    expect(within(asked).getByText('Your check rules')).toBeInTheDocument()
  })

  it('shows the owner\'s reject of a question once', async () => {
    api.pending = []
    api.steps = [settledAt({
      state: 'rejected',
      questions: [question({ outcome: 'canceled', resolved_at: '2026-10-14T09:01:00Z' })],
    })]
    render(<SessionRecordView sessionId="sess-1" />)

    const record = await screen.findByRole('list', { name: 'Session record' })
    expect(within(record).getAllByText('rejected the request')).toHaveLength(1)
  })

  it.each([
    ['expired', 'The question expired before anyone answered.'],
    ['unanswered', 'The request ended before anyone answered.'],
    ['canceled', 'The question was canceled.'],
    ['error', 'The question could not be completed.'],
  ])('shows a %s question and why the request failed', async (outcome, text) => {
    api.pending = []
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

  it('shows a session opened without a step as Open with no requests', async () => {
    api.record = { ...api.record, state: 'open', paused_agent_id: null }
    api.steps = []
    api.pending = []
    render(<SessionRecordView sessionId="sess-1" />)

    expect(await screen.findByText('No requests yet.')).toBeInTheDocument()
    expect(screen.getByText('Open')).toBeInTheDocument()
  })

  it('shows a request that never started', async () => {
    api.pending = []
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

  it('shows a held question with the client without a no-answer entry', async () => {
    api.pending = []
    api.steps = [settledAt({
      state: 'waiting_on_client',
      questions: [question({ outcome: 'with_client' })],
    })]
    render(<SessionRecordView sessionId="sess-1" />)

    const record = await screen.findByRole('list', { name: 'Session record' })
    expect(within(record).getByText('asked the client')).toBeInTheDocument()
    expect(within(record).getByText('has the question')).toBeInTheDocument()
    expect(within(record).queryByText('The question is with the client.')).toBeNull()
    expect(within(record).queryByText('got no answer')).toBeNull()
    expect(within(record).queryByText('asked you')).toBeNull()
  })

  it('shows a question the client replied to, with its replies', async () => {
    api.pending = []
    api.steps = [settledAt({
      state: 'working',
      questions: [question({ outcome: 'replied', replies: ['Paris, if it is cheaper.'] })],
    })]
    render(<SessionRecordView sessionId="sess-1" />)

    const record = await screen.findByRole('list', { name: 'Session record' })
    expect(within(record).getByText('asked the client')).toBeInTheDocument()
    expect(within(record).getByText('replied')).toBeInTheDocument()
    expect(within(record).getByText('Paris, if it is cheaper.')).toBeInTheDocument()
    expect(within(record).queryByText('got no answer')).toBeNull()
    expect(within(record).queryByText('asked you')).toBeNull()
  })

  it('shows that the client replied when its replies could not be read', async () => {
    api.pending = []
    api.steps = [settledAt({
      state: 'working',
      questions: [question({ outcome: 'replied', replies: [] })],
    })]
    render(<SessionRecordView sessionId="sess-1" />)

    const record = await screen.findByRole('list', { name: 'Session record' })
    expect(within(record).getByText('asked the client')).toBeInTheDocument()
    expect(within(record).getByText('replied')).toBeInTheDocument()
  })

  it('shows the earlier replies of a question the agent asked again', async () => {
    api.pending = []
    api.steps = [settledAt({
      state: 'waiting_on_client',
      questions: [question({ outcome: 'with_client', replies: ['Paris', 'Rome'] })],
    })]
    render(<SessionRecordView sessionId="sess-1" />)

    const record = await screen.findByRole('list', { name: 'Session record' })
    expect(within(record).getByText('has the question')).toBeInTheDocument()
    expect(within(record).getByText('Paris')).toBeInTheDocument()
    expect(within(record).getByText('Rome')).toBeInTheDocument()
  })

  it('shows a dropped question without saying the agent asked you', async () => {
    api.pending = []
    api.steps = [settledAt({
      state: 'failed',
      reason: 'canceled:client_canceled',
      questions: [question({ outcome: 'dropped' })],
    })]
    render(<SessionRecordView sessionId="sess-1" />)

    const record = await screen.findByRole('list', { name: 'Session record' })
    expect(within(record).getByText('asked the client')).toBeInTheDocument()
    expect(within(record).getByText('dropped the question')).toBeInTheDocument()
    expect(within(record).queryByText('canceled the step')).toBeNull()
    expect(within(record).queryByText('asked you')).toBeNull()
    expect(within(record).queryByText('got no answer')).toBeNull()
  })
})
