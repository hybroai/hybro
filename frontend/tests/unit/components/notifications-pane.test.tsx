import type React from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'

const nav = vi.hoisted(() => ({ pathname: '/' }))
const api = vi.hoisted(() => ({
  listSessions: vi.fn(), getSessionRecord: vi.fn(), getSessionSteps: vi.fn(), answerSessionQuestion: vi.fn(),
  listRoomHistory: vi.fn(), fetchPendingHitlRequests: vi.fn(), respondToHitlBatch: vi.fn(), cancelHitl: vi.fn(),
}))
const toast = vi.hoisted(() => ({ error: vi.fn(), success: vi.fn() }))

vi.mock('next/navigation', () => ({ usePathname: () => nav.pathname }))
vi.mock('next/link', () => ({
  default: ({ children, onClick, ...props }: React.ComponentProps<'a'> & { prefetch?: boolean }) => (
    <a {...{ ...props, prefetch: undefined }} onClick={event => { onClick?.(event); event.preventDefault() }}>{children}</a>
  ),
}))
vi.mock('sonner', () => ({ toast }))
vi.mock('@/lib/auth', () => ({ useUser: () => ({ user: { id: 'u' } }), useAuth: () => ({ getToken: async () => null }) }))
vi.mock('@/hooks/useDirectory', () => ({ useDirectory: () => ({ directory: [{ id: 'deploy', name: 'Deploy Agent', icon: 'https://icons.example/own.png' }] }) }))
vi.mock('@/lib/api/session', () => ({
  listSessions: api.listSessions, getSessionRecord: api.getSessionRecord, getSessionSteps: api.getSessionSteps, answerSessionQuestion: api.answerSessionQuestion,
}))
vi.mock('@/lib/api/room', () => ({ listRoomHistory: api.listRoomHistory }))
vi.mock('@/lib/api/hitl', () => ({
  fetchPendingHitlRequests: api.fetchPendingHitlRequests, respondToHitlBatch: api.respondToHitlBatch, cancelHitl: api.cancelHitl,
}))

import { NotificationsBell } from '@/components/notifications/notifications-bell'
import { SessionPane } from '@/components/sessions/session-pane'
import { acquireHitlSubmissionFence } from '@/hooks/room/hitl-submission-fence'
import { ApiError } from '@/lib/api-client'
import { resetUnsentHitlDrafts } from '@/lib/hitl/interaction-controller'
import { useNotificationsStore } from '@/stores/notifications-store'

const CLIENT = { client_id: 'client_ci', name: 'GitHub Actions', has_token: true }
const NOW = Date.parse('2026-12-26T10:00:00Z')
const ago = (minutes: number) => new Date(NOW - minutes * 60_000).toISOString()

interface Held { id: string; prompt: string; open: boolean; agent?: string; files?: unknown[] }
interface FakeSession { id: string; title: string; at: string; messages: Held[] }
interface Asked { id: string; prompt: string; index?: number; type?: string; choices?: string[]; more?: Record<string, unknown> }
interface FakeChat { id: string; title: string; at: string; status: string; asked: Asked[] }

/** What the backend holds. The lists follow it, unless a test sets one that is behind. */
let sessions: FakeSession[]
let chats: FakeChat[]
let sessionList: FakeSession[] | null
let chatList: FakeChat[] | null

const session = (id: string, title: string, minutes: number, prompts = [`Prompt of ${id}`]): FakeSession => ({
  id, title, at: ago(minutes), messages: prompts.map((prompt, index) => ({ id: `${id}-${index}`, prompt, open: true })),
})
const chat = (id: string, title: string, minutes: number, asked: Asked[] = [{ id: `${id}-q`, prompt: `Question of ${id}?` }]): FakeChat => ({
  id, title, at: ago(minutes), status: 'awaiting_input', asked,
})

const isHeld = (item: FakeSession) => item.messages.some(message => message.open)
const summary = (item: FakeSession, state = isHeld(item) ? 'waiting_on_owner' : 'working') => ({
  session_id: item.id, client_label: null, client: CLIENT, title: item.title, agents: [{ agent_id: 'deploy', name: 'Deploy Agent' }], state, reason: null,
  paused_agent_id: null, conversation_id: null, opened_at: item.at, last_activity_at: item.at, closed_at: null,
  total_steps: 1, steps: [{ step_id: item.messages[0].id, number: 1, agent_id: 'deploy', state, reason: null }],
})
const step = (message: Held) => ({
  step_id: message.id, client_id: CLIENT.client_id, prompt: message.prompt, files: message.files ?? [], agent_id: 'deploy', agent_name: message.agent ?? 'Deploy Agent',
  skill: null, chosen_by: 'named', state: message.open ? 'waiting_on_owner' : 'working', reason: null, agent_message: null, result: null, reply_files: [],
  sent_at: ago(5), started_at: null, finished_at: null, duration_ms: null,
  questions: [{
    question_id: `rule-${message.id}`, asked_by: 'system', prompt_type: 'approval', asked_at: ago(5), items: [{ label: null, text: `Allow ${message.id}?` }],
    outcome: message.open ? 'pending' : 'answered', resolved_at: null, answers: message.open ? [] : [{ label: null, text: 'Approve' }],
    answered_by: message.open ? null : 'owner', answered_by_client_id: null,
  }],
})
const row = (asked: Asked, index = 0) => ({
  request_id: `${asked.id}-${index}`, message_id: 'm', source: 'supervisor', prompt: asked.prompt, prompt_type: asked.type ?? 'text', choices: asked.choices ?? [],
  required: true, allow_other: false, status: 'pending', interaction_id: asked.id, interaction_version: 7, question_count: 1, question_index: index,
  client_request_id: `client-request-of-${asked.id}`, created_at: ago(9), ...asked.more,
})
const missing = (name: string) => new ApiError(404, 'Not found', { detail: `${name} not found` })
const never = () => new Promise<never>(() => {})
const find = <T extends { id: string }>(items: T[], id: string, name: string) => {
  const item = items.find(other => other.id === id)
  if (!item) throw missing(name)
  return item
}
const messageOf = (question: string) => sessions.flatMap(item => item.messages).find(message => `rule-${message.id}` === question)

/** An answer from another window. */
const answerElsewhere = (id: string) => {
  const message = sessions.flatMap(item => item.messages).find(item => item.id === id)
  if (message) message.open = false
  for (const item of chats) {
    item.asked = item.asked.filter(asked => asked.id !== id)
    if (!item.asked.length) item.status = 'processing'
  }
}

let queryClient: QueryClient
beforeEach(() => {
  vi.useFakeTimers({ shouldAdvanceTime: true, now: NOW })
  nav.pathname = '/'
  sessions = []
  chats = []
  sessionList = null
  chatList = null
  for (const mock of Object.values(api)) mock.mockReset()
  toast.error.mockReset()
  vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} })
  api.listSessions.mockImplementation(async () => ({ sessions: (sessionList ?? sessions).map(item => summary(item, sessionList ? 'waiting_on_owner' : undefined)) }))
  api.listRoomHistory.mockImplementation(async () => ({
    items: (chatList ?? chats).map(item => ({
      conversation_id: item.id, title: item.title, last_activity_at: item.at, is_pinned: false, pin_order: null, status: chatList ? 'awaiting_input' : item.status,
    })),
  }))
  api.getSessionRecord.mockImplementation(async (id: string) => {
    const item = find(sessions, id, 'Session')
    const oldest = item.messages.find(message => message.open)
    return { ...summary(item), status: 'open', waiting_question: oldest ? { question_id: `rule-${oldest.id}`, step_id: oldest.id, asked_at: ago(5), text: '' } : null }
  })
  api.getSessionSteps.mockImplementation(async (id: string, _token: unknown, _signal: unknown, query?: { since?: string }) => {
    const { messages } = find(sessions, id, 'Session')
    return { session_id: id, steps: messages.slice(query?.since ? messages.findIndex(message => message.id === query.since) : 0).map(step), total_steps: messages.length }
  })
  api.answerSessionQuestion.mockImplementation(async (_session: string, question: string) => {
    const message = messageOf(question)
    if (!message?.open) throw new ApiError(409, 'Conflict', { detail: { code: 'question_not_pending' } })
    message.open = false
    return { status: 'accepted' }
  })
  api.fetchPendingHitlRequests.mockImplementation(async (id: string) => ({ requests: find(chats, id, 'Room').asked.map(asked => row(asked, asked.index)) }))
  const end = async (id: string, interaction: string) => {
    if (!find(chats, id, 'Room').asked.some(asked => asked.id === interaction)) throw new ApiError(409, 'Conflict', { detail: 'changed' })
    answerElsewhere(interaction)
    return { status: 'ok' }
  }
  api.respondToHitlBatch.mockImplementation(end)
  api.cancelHitl.mockImplementation(end)
  queryClient = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000, refetchOnWindowFocus: false } } })
})
afterEach(() => {
  cleanup()
  act(() => useNotificationsStore.getState().setOpen(false))
  resetUnsentHitlDrafts()
  vi.useRealTimers()
})

const bell = () => screen.getByRole('button', { name: /^Notifications/ })
const pane = () => screen.getByRole('dialog', { name: 'Notifications' })
const card = (title: string) => within(pane()).getByRole('listitem', { name: title })
const cards = () => within(pane()).queryAllByRole('listitem').map(item => item.getAttribute('aria-label'))
const approve = (title: string) => within(card(title)).getByRole('button', { name: 'Approve' })
const more = () => within(pane()).queryByRole('button', { name: 'Show more' })
const pass = (ms: number) => act(async () => { await vi.advanceTimersByTimeAsync(ms) })
/** Every read of the pane and of both lists, once more. */
const poll = () => pass(31_000)

const app = (rest?: React.ReactNode) => <QueryClientProvider client={queryClient}><NotificationsBell />{rest}</QueryClientProvider>
async function open(rest?: React.ReactNode) {
  const view = render(app(rest))
  await pass(0)
  fireEvent.click(bell())
  await pass(0)
  return view
}
function type(title: string, answer: string) {
  fireEvent.change(within(card(title)).getByRole('textbox'), { target: { value: answer } })
  fireEvent.click(within(card(title)).getByRole('button', { name: 'Send' }))
}

describe('the bell and the pane', () => {
  it('shows both groups, newest first, with one number in the bell and in the title', async () => {
    sessions = [session('s1', 'Restart staging', 12), session('s2', 'Release checkout', 1)]
    chats = [chat('c1', 'Draft release notes', 9)]
    await open()
    expect(bell()).toHaveAccessibleName('Notifications, 3 waiting')
    expect(bell()).toHaveAttribute('aria-expanded', 'true')
    expect(within(pane()).getByRole('heading', { level: 2, name: /^Notifications/ })).toHaveTextContent('Notifications3')
    expect(cards()).toEqual(['Release checkout', 'Restart staging', 'Draft release notes'])
    expect(within(pane()).getAllByRole('heading', { level: 3 }).map(item => item.textContent)).toEqual(['Approvals', 'Questions from your chats'])
    expect(card('Release checkout')).toHaveTextContent('GitHub Actions, 1 min ago')
    expect(card('Release checkout').querySelector('img[crossorigin]')).toHaveAttribute('src', 'https://icons.example/own.png')
    expect(card('Release checkout')).toHaveTextContent('Allow s2-0?')
    expect(card('Release checkout')).toHaveTextContent('Prompt of s2')
    expect(within(card('Release checkout')).getByRole('link', { name: 'View session' })).toHaveAttribute('href', '/sessions/s2?message=s2-0')
    expect(card('Draft release notes')).toHaveTextContent('Hybro Chat, 9 min ago')
    expect(within(card('Draft release notes')).getByRole('link', { name: 'Open chat' })).toHaveAttribute('href', '/room/c1')
    expect(more()).toBeNull()
  })

  it('shows a group only when it has cards', async () => {
    chats = [chat('c1', 'Draft', 9)]
    await open()
    expect(within(pane()).getAllByRole('heading', { level: 3 }).map(item => item.textContent)).toEqual(['Questions from your chats'])
  })

  it('says when nothing waits, and has no number then', async () => {
    await open()
    expect(bell()).toHaveAccessibleName('Notifications')
    expect(pane()).toHaveTextContent('Nothing is waiting for you.')
    expect(within(pane()).getByRole('heading', { level: 2, name: /^Notifications/ })).toHaveTextContent(/^Notifications$/)
  })

  it.each([
    ['the bell', () => fireEvent.click(bell())],
    ['its close button', () => fireEvent.click(within(pane()).getByRole('button', { name: 'Close' }))],
    ['Escape', () => fireEvent.keyDown(document.activeElement!, { key: 'Escape' })],
    ['a link in it', () => fireEvent.click(within(pane()).getByRole('link', { name: 'View session' }))],
  ])('closes with %s, and the bell has the focus', async (_name, close) => {
    sessions = [session('s1', 'Release', 1)]
    await open()
    expect(pane()).toHaveFocus()
    close()
    await pass(0)
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(bell()).toHaveAttribute('aria-expanded', 'false')
    expect(bell()).toHaveFocus()
  })

  it('stays open when a link opens a new tab', async () => {
    sessions = [session('s1', 'Release', 1)]
    await open()
    fireEvent.click(within(pane()).getByRole('link', { name: 'View session' }), { metaKey: true })
    expect(pane()).toBeInTheDocument()
  })

  it('stays open over Escape in the message box of a chat', async () => {
    await open(<div contentEditable suppressContentEditableWarning data-testid="chat-input" />)
    fireEvent.keyDown(screen.getByTestId('chat-input'), { key: 'Escape' })
    expect(pane()).toBeInTheDocument()
  })

  it('closes with an Escape that no element has', async () => {
    await open()
    fireEvent.keyDown(document, { key: 'Escape' })
    await pass(0)
    expect(screen.queryByRole('dialog')).toBeNull()
  })

  it('closes on a new page', async () => {
    const view = await open()
    nav.pathname = '/rules'
    view.rerender(app())
    expect(screen.queryByRole('dialog')).toBeNull()
  })

  it('gives the focus back to the button that opened it, unless something else took it', async () => {
    render(app(<><button type="button" onClick={() => useNotificationsStore.getState().setOpen(true)}>In a chat</button><input aria-label="Elsewhere" /></>))
    const opener = screen.getByRole('button', { name: 'In a chat' })
    for (const elsewhere of [false, true]) {
      opener.focus()
      fireEvent.click(opener)
      await pass(0)
      expect(pane()).toHaveFocus()
      if (elsewhere) screen.getByRole('textbox', { name: 'Elsewhere' }).focus()
      act(() => useNotificationsStore.getState().setOpen(false))
      await pass(0)
      expect(elsewhere ? screen.getByRole('textbox', { name: 'Elsewhere' }) : opener).toHaveFocus()
    }
  })
})

describe('a held message', () => {
  it.each([
    ['Approve', 'approve', 'You approved this message.'],
    ['Refuse', 'refuse', 'You refused this message.'],
  ])('is answered with %s, and stays with its result', async (name, answer, result) => {
    sessions = [session('s1', 'Release', 1), session('s2', 'Restart', 2)]
    await open()
    const next = approve('Restart')
    const button = within(card('Release')).getByRole('button', { name })
    button.focus()
    fireEvent.click(button)
    await pass(0)
    expect(api.answerSessionQuestion.mock.calls.map(call => call.slice(0, 3))).toEqual([['s1', 'rule-s1-0', answer]])
    expect(within(card('Release')).getByRole('status')).toHaveTextContent(result)
    expect(within(card('Release')).queryByRole('button', { name: /Approve|Refuse/ })).toBeNull()
    expect(pane()).toHaveFocus()
    expect(bell()).toHaveAccessibleName('Notifications, 1 waiting')
    await poll()
    expect(cards()).toEqual(['Release', 'Restart'])
    expect(within(card('Release')).getByRole('status')).toHaveTextContent(result)
    expect(approve('Restart')).toBe(next)
  })

  it('shows its dots only until its first result: they would go on to say "Needs approval"', async () => {
    sessions = [session('s1', 'Release', 1, ['Build', 'Deploy'])]
    await open()
    expect(card('Release')).toHaveTextContent('Needs approval')
    fireEvent.click(within(card('Release')).getAllByRole('button', { name: 'Approve' })[0])
    await pass(0)
    expect(card('Release')).not.toHaveTextContent('Needs approval')
  })

  it('says that it no longer waits after an answer elsewhere, and the number follows', async () => {
    sessions = [session('s1', 'Release', 1), session('s2', 'Restart', 2)]
    await open()
    answerElsewhere('s1-0')
    api.listSessions.mockClear()
    await pass(10_500)
    expect(within(card('Release')).getByRole('status')).toHaveTextContent('This message no longer waits for you.')
    expect(within(card('Release')).queryByRole('button', { name: 'Approve' })).toBeNull()
    expect(bell()).toHaveAccessibleName('Notifications, 1 waiting')
    expect(pane()).not.toHaveTextContent('You approved')
  })

  it('never says "You approved" when another answer was first', async () => {
    sessions = [session('s1', 'Release', 1)]
    await open()
    answerElsewhere('s1-0')
    fireEvent.click(approve('Release'))
    await pass(0)
    expect(within(card('Release')).getByRole('status')).toHaveTextContent('This message no longer waits for you.')
    await poll()
    expect(pane()).not.toHaveTextContent('You approved')
  })

  it('says nothing about a question that is gone while its own answer is on its way', async () => {
    sessions = [session('s1', 'Release', 1)]
    await open()
    let arrive = () => {}
    api.answerSessionQuestion.mockImplementationOnce(() => {
      answerElsewhere('s1-0')
      return new Promise<void>(resolve => { arrive = resolve })
    })
    fireEvent.click(approve('Release'))
    await poll()
    expect(within(card('Release')).queryByRole('status')).toBeNull()
    expect(approve('Release')).toHaveAttribute('aria-disabled', 'true')
    arrive()
    await pass(0)
    expect(within(card('Release')).getByRole('status')).toHaveTextContent('You approved this message.')
  })

  it.each([
    ['a lost connection', new TypeError('Failed to fetch')],
    ['a 503', new ApiError(503, 'Service Unavailable')],
  ])('can be answered again at once after %s', async (_name, error) => {
    sessions = [session('s1', 'Release', 1)]
    await open()
    api.answerSessionQuestion.mockRejectedValueOnce(error)
    api.getSessionRecord.mockClear()
    fireEvent.click(approve('Release'))
    await pass(0)
    expect(within(card('Release')).getByRole('alert')).toHaveTextContent("Hybro couldn't confirm your answer. Try again.")
    expect(api.getSessionRecord).toHaveBeenCalledTimes(1)
    fireEvent.click(approve('Release'))
    await pass(0)
    expect(within(card('Release')).getByRole('status')).toHaveTextContent('You approved this message.')
  })

  it('shows with the read that a lost answer was saved', async () => {
    sessions = [session('s1', 'Release', 1)]
    await open()
    api.answerSessionQuestion.mockImplementationOnce(async () => {
      answerElsewhere('s1-0')
      throw new TypeError('Failed to fetch')
    })
    fireEvent.click(approve('Release'))
    await pass(0)
    expect(within(card('Release')).getByRole('status')).toHaveTextContent('This message no longer waits for you.')
    expect(within(card('Release')).queryByRole('alert')).toBeNull()
  })

  it('stays as it is when the answer and the read after it both fail', async () => {
    sessions = [session('s1', 'Release', 1)]
    await open()
    const down = new TypeError('Failed to fetch')
    api.answerSessionQuestion.mockRejectedValueOnce(down)
    api.getSessionRecord.mockRejectedValue(down)
    fireEvent.click(approve('Release'))
    await poll()
    expect(within(card('Release')).getByRole('alert')).toBeInTheDocument()
    expect(approve('Release')).toHaveAttribute('aria-disabled', 'false')
  })

  it('keeps its own buttons beside another one of its session', async () => {
    sessions = [session('s1', 'Release', 1, ['First', 'Second'])]
    await open()
    expect(bell()).toHaveAccessibleName('Notifications, 1 waiting')
    const [first, second] = within(card('Release')).getAllByRole('button', { name: 'Approve' })
    fireEvent.click(first)
    await poll()
    expect(within(card('Release')).getByRole('status')).toHaveTextContent('You approved this message.')
    expect(within(card('Release')).getByRole('button', { name: 'Approve' })).toBe(second)
    fireEvent.click(second)
    await pass(0)
    expect(api.answerSessionQuestion.mock.calls.map(call => call[1])).toEqual(['rule-s1-0', 'rule-s1-1'])
  })

  it('is read from the oldest one that waits, however old', async () => {
    sessions = [session('s1', 'Release', 1, Array.from({ length: 30 }, (_, index) => `Message ${index}`))]
    for (const [index, message] of sessions[0].messages.entries()) message.open = index === 4 || index === 29
    await open()
    expect(api.getSessionSteps.mock.calls[0][3]).toEqual({ since: 's1-4' })
    expect(card('Release')).toHaveTextContent('Message 4')
    expect(card('Release')).toHaveTextContent('Message 29')
    expect(card('Release')).not.toHaveTextContent('Message 5')
  })

  it('shows its text whole, with its hidden characters and its files', async () => {
    const lines = Array.from({ length: 300 }, (_, index) => `Line ${index}`).join('\n')
    sessions = [session('s1', 'Release', 1, [`Deploy\u200b now\n${lines}`])]
    sessions[0].messages[0].files = [{ file_id: 'f', name: 'plan\u202e.txt', mime_type: 'text/plain', size_bytes: 1200 }]
    await open()
    expect(card('Release')).toHaveTextContent('Deploy? now')
    expect(card('Release')).toHaveTextContent('Line 299')
    expect(within(card('Release')).queryByRole('button', { name: /Show/ })).toBeNull()
    expect(within(card('Release')).getByRole('button', { name: /plan\?\.txt/ })).toBeInTheDocument()
  })

  it('is one message in the pane and on the page under it', async () => {
    sessions = [session('s1', 'Release', 1, ['First', 'Second'])]
    await open(<section aria-label="Under it"><SessionPane sessionId="s1" /></section>)
    const under = () => within(screen.getByRole('region', { name: 'Under it' }))
    fireEvent.click(under().getAllByRole('button', { name: 'Approve' })[0])
    await pass(0)
    expect(within(card('Release')).getByRole('status')).toHaveTextContent('This message no longer waits for you.')
    fireEvent.click(approve('Release'))
    await pass(0)
    expect(under().queryByRole('button', { name: 'Approve' })).toBeNull()
    expect(under().getAllByText('You approved this message')).toHaveLength(2)
  })

  it('counts as over when its session was deleted', async () => {
    sessions = [session('s1', 'Release', 1)]
    await open()
    sessions = []
    await pass(10_500)
    expect(within(card('Release')).getByRole('status')).toHaveTextContent('This message no longer waits for you.')
  })
})

describe('a question from a chat', () => {
  it('is answered with its client request id, and stays with its result', async () => {
    chats = [chat('c1', 'Draft', 9), chat('c2', 'Trip', 10)]
    await open()
    type('Draft', 'Customers')
    await pass(0)
    expect(api.respondToHitlBatch.mock.calls[0].slice(0, 4)).toEqual([
      'c1', 'c1-q', [{ requestId: 'c1-q-0', answer: 'Customers' }], 'client-request-of-c1-q',
    ])
    expect(within(card('Draft')).getByRole('status')).toHaveTextContent('Answer sent.')
    expect(within(card('Draft')).queryByRole('textbox')).toBeNull()
    expect(bell()).toHaveAccessibleName('Notifications, 1 waiting')
    await poll()
    expect(cards()).toEqual(['Draft', 'Trip'])
    expect(within(card('Draft')).getByRole('status')).toHaveTextContent('Answer sent.')
  })

  it('keeps its form, which cannot be used, after an answer elsewhere', async () => {
    chats = [chat('c1', 'Draft', 9)]
    await open()
    answerElsewhere('c1-q')
    await pass(10_500)
    expect(within(card('Draft')).getByRole('status')).toHaveTextContent('This question no longer waits for you.')
    expect(card('Draft')).not.toHaveTextContent('9 min ago')
    expect(card('Draft')).toHaveTextContent('Question of c1?')
    expect(within(card('Draft')).getByTestId('hitl-response-bar').closest('[inert]')).not.toBeNull()
  })

  it('reads again after a 409: gone', async () => {
    chats = [chat('c1', 'Draft', 9)]
    await open()
    answerElsewhere('c1-q')
    type('Draft', 'Customers')
    await pass(0)
    expect(within(card('Draft')).getByRole('status')).toHaveTextContent('This question no longer waits for you.')
    expect(card('Draft')).not.toHaveTextContent('Answer sent.')
  })

  it('reads again after a 409: still there, so it can be sent again', async () => {
    chats = [chat('c1', 'Draft', 9)]
    await open()
    api.respondToHitlBatch.mockRejectedValueOnce(new ApiError(409, 'Conflict', { detail: 'Another answer is on its way' }))
    api.fetchPendingHitlRequests.mockClear()
    type('Draft', 'Customers')
    await pass(0)
    expect(within(card('Draft')).getByRole('alert')).toHaveTextContent('This request changed before submission.')
    expect(api.fetchPendingHitlRequests).toHaveBeenCalledTimes(1)
    fireEvent.click(within(card('Draft')).getByRole('button', { name: 'Send' }))
    await pass(0)
    expect(within(card('Draft')).getByRole('status')).toHaveTextContent('Answer sent.')
  })

  it('says after a 409 that it is gone, also while the chats list hangs', async () => {
    chats = [chat('c1', 'Draft', 9)]
    await open()
    answerElsewhere('c1-q')
    api.listRoomHistory.mockImplementation(never)
    type('Draft', 'Customers')
    await pass(0)
    expect(within(card('Draft')).getByRole('status')).toHaveTextContent('This question no longer waits for you.')
    expect(within(card('Draft')).queryByText('Sending…')).toBeNull()
  })

  it('gives the focus to the pane when the form that had it ends elsewhere', async () => {
    chats = [chat('c1', 'Draft', 9)]
    await open()
    within(card('Draft')).getByRole('textbox').focus()
    answerElsewhere('c1-q')
    await pass(10_500)
    expect(pane()).toHaveFocus()
  })

  it('is not sent while its chat in this tab sends an answer', async () => {
    chats = [chat('c1', 'Draft', 9)]
    await open()
    const release = acquireHitlSubmissionFence('c1', 'c1-q')
    try {
      type('Draft', 'Customers')
      await pass(0)
      expect(api.respondToHitlBatch).not.toHaveBeenCalled()
      expect(within(card('Draft')).getByRole('alert')).toHaveTextContent('This questionnaire is already being submitted.')
    } finally {
      release()
    }
  })

  it('says nothing about a question that is gone while its own answer is on its way', async () => {
    chats = [chat('c1', 'Draft', 9)]
    await open()
    let arrive = () => {}
    api.respondToHitlBatch.mockImplementationOnce(() => {
      answerElsewhere('c1-q')
      return new Promise<void>(resolve => { arrive = resolve })
    })
    type('Draft', 'Customers')
    await poll()
    expect(within(card('Draft')).queryByRole('status')).toBeNull()
    arrive()
    await pass(0)
    expect(within(card('Draft')).getByRole('status')).toHaveTextContent('Answer sent.')
  })

  it('can be sent again after an answer whose result nobody knows', async () => {
    chats = [chat('c1', 'Draft', 9)]
    await open()
    api.respondToHitlBatch.mockRejectedValueOnce(new TypeError('Failed to fetch'))
    api.fetchPendingHitlRequests.mockClear()
    type('Draft', 'Customers')
    await pass(0)
    expect(within(card('Draft')).getByRole('alert')).toHaveTextContent("Hybro couldn't confirm your answers. Send them again.")
    expect(api.fetchPendingHitlRequests).toHaveBeenCalledTimes(1)
    expect(within(card('Draft')).getByRole('textbox')).toHaveValue('Customers')
  })

  it('counts as over when its chat was deleted', async () => {
    chats = [chat('c1', 'Draft', 9)]
    await open()
    chats = []
    type('Draft', 'Customers')
    await pass(0)
    expect(within(card('Draft')).getByRole('status')).toHaveTextContent('This question no longer waits for you.')
  })

  async function reject(title: string) {
    fireEvent.click(within(card(title)).getByRole('button', { name: 'Reject' }))
    fireEvent.click(screen.getByRole('button', { name: 'Reject request' }))
    await pass(0)
  }

  it('is rejected with its version and its client request id', async () => {
    chats = [chat('c1', 'Draft', 9)]
    await open()
    await reject('Draft')
    expect(api.cancelHitl.mock.calls[0].slice(0, 4)).toEqual(['c1', 'c1-q', 7, 'client-request-of-c1-q'])
    expect(within(card('Draft')).getByRole('status')).toHaveTextContent('You rejected this request.')
  })

  it('sends no rejection without a version, and reads again for it', async () => {
    chats = [chat('c1', 'Draft', 9)]
    chats[0].asked[0].more = { interaction_version: null }
    await open()
    chats[0].asked[0].more = {}
    await reject('Draft')
    expect(api.cancelHitl).not.toHaveBeenCalled()
    expect(toast.error).toHaveBeenCalledWith("Hybro couldn't confirm the rejection. Try again.")
    await reject('Draft')
    expect(api.cancelHitl.mock.calls[0][2]).toBe(7)
  })

  it('is rejected with the client request id of any of its questions', async () => {
    const asked = { id: 'c1-q', prompt: 'Which city?' }
    chats = [chat('c1', 'Draft', 9, [{ ...asked, more: { client_request_id: null } }, { ...asked, index: 1 }])]
    await open()
    await reject('Draft')
    expect(api.cancelHitl.mock.calls[0][3]).toBe('client-request-of-c1-q')
  })

  it('is rejected with an id of its own when none of its questions has one', async () => {
    chats = [chat('c1', 'Draft', 9)]
    chats[0].asked[0].more = { client_request_id: null }
    await open()
    await reject('Draft')
    expect(api.cancelHitl.mock.calls[0][3]).toMatch(/^[0-9a-f]{32}$/)
  })

  it.each([
    ['answered elsewhere', () => answerElsewhere('c1-q')],
    ['deleted with its chat', () => { chats = [] }],
  ])('asks for no second try of a rejection when it was %s', async (_name, end) => {
    chats = [chat('c1', 'Draft', 9)]
    await open()
    end()
    const works = api.fetchPendingHitlRequests.getMockImplementation()!
    api.fetchPendingHitlRequests.mockImplementation(async (id: string) => {
      await new Promise(resolve => setTimeout(resolve, 1_000))
      return works(id)
    })
    await reject('Draft')
    await pass(1_000)
    expect(within(card('Draft')).getByRole('status')).toHaveTextContent('This question no longer waits for you.')
    expect(toast.error).not.toHaveBeenCalled()
  })

  it('cannot be used while its rejection is on its way', async () => {
    chats = [chat('c1', 'Draft', 9)]
    await open()
    let arrive = () => {}
    api.cancelHitl.mockImplementationOnce(() => new Promise<void>(resolve => { arrive = resolve }))
    await reject('Draft')
    expect(within(card('Draft')).getByTestId('hitl-response-bar').closest('[inert]')).not.toBeNull()
    arrive()
    await pass(0)
    expect(within(card('Draft')).getByRole('status')).toHaveTextContent('You rejected this request.')
  })

  it('does not claim to know that a rejection failed, reads again, and then uses the new version', async () => {
    chats = [chat('c1', 'Draft', 9)]
    await open()
    api.cancelHitl.mockRejectedValueOnce(new ApiError(409, 'Conflict', { detail: 'changed' }))
    chats[0].asked[0].more = { interaction_version: 8 }
    await reject('Draft')
    expect(toast.error).toHaveBeenCalledWith("Hybro couldn't confirm the rejection. Try again.")
    expect(within(card('Draft')).queryByRole('status')).toBeNull()
    expect(within(card('Draft')).getByTestId('hitl-response-bar').closest('[inert]')).toBeNull()
    await reject('Draft')
    expect(api.cancelHitl.mock.calls[1][2]).toBe(8)
  })

  it('shows what an agent wants approved whole and with its hidden characters', async () => {
    chats = [chat('c1', 'Push', 9, [{ id: 'c1-q', type: 'approval', prompt: 'Push to main\u200b?' }])]
    await open()
    const text = within(card('Push')).getByText('Push to main??')
    expect(text.className).not.toContain('max-h')
    fireEvent.click(approve('Push'))
    await pass(0)
    expect(within(card('Push')).getByRole('status')).toHaveTextContent('Answer sent.')
  })

  it('leaves the focus on the pane when it appears', async () => {
    chats = [chat('c1', 'Draft', 9), chat('c2', 'Trip', 10)]
    await open()
    await pass(100)
    expect(pane()).toHaveFocus()
  })
})

describe('what the pane opened with', () => {
  const buttons = () => within(pane()).getAllByRole('button', { name: /Approve|Refuse|Send|Reject/ })

  it('stays in its place over every read: one ends, one comes, the order changes', async () => {
    sessions = [session('s1', 'One', 1), session('s2', 'Two', 2), session('s3', 'Three', 3)]
    chats = [chat('c1', 'Draft', 9)]
    await open()
    const before = buttons()
    sessions[2].at = ago(0)
    sessions = [session('s0', 'New', 0), ...sessions]
    chats = [chat('c0', 'New chat', 0), ...chats]
    await poll()
    expect(cards()).toEqual(['One', 'Two', 'Three', 'Draft'])
    expect(buttons()).toEqual(before)
    answerElsewhere('s2-0')
    await poll()
    expect(cards()).toEqual(['One', 'Two', 'Three', 'Draft'])
    expect(buttons()).toEqual([...before.slice(0, 2), ...before.slice(4)])
  })

  it('stays when a list that had failed comes', async () => {
    sessions = [session('s1', 'One', 1)]
    chats = [chat('c1', 'Draft', 9)]
    api.listRoomHistory.mockRejectedValue(new Error('down'))
    await open()
    expect(within(pane()).getByRole('alert')).toHaveTextContent("Questions from your chats couldn't load.")
    const before = buttons()
    api.listRoomHistory.mockImplementation(async () => ({ items: [{ conversation_id: 'c1', title: 'Draft', last_activity_at: ago(9), status: 'awaiting_input' }] }))
    await poll()
    expect(cards()).toEqual(['One'])
    expect(buttons()).toEqual(before)
    fireEvent.click(within(pane()).getByRole('button', { name: 'Retry' }))
    await pass(0)
    expect(cards()).toEqual(['One', 'Draft'])
    expect(within(pane()).queryByRole('alert')).toBeNull()
  })

  it('waits 5 s at most for a list that hangs, and shows the other group', async () => {
    chats = [chat('c1', 'Draft', 9)]
    api.listSessions.mockImplementation(never)
    await open()
    expect(within(pane()).getByRole('status', { name: 'Loading' })).toBeInTheDocument()
    await pass(5_000)
    expect(cards()).toEqual(['Draft'])
    expect(within(pane()).getByRole('alert')).toHaveTextContent("Approvals couldn't load.")
  })

  it('gets no new content without a click once it had a card, also when none waits any more', async () => {
    sessions = [session('s1', 'One', 1)]
    await open()
    fireEvent.click(approve('One'))
    await pass(0)
    sessions = [session('s2', 'Two', 0), ...sessions]
    await poll()
    expect(cards()).toEqual(['One'])
    expect(more()).toBeInTheDocument()
  })

  it('shows the first card by itself while it has none', async () => {
    await open()
    sessions = [session('s1', 'One', 1)]
    await poll()
    expect(cards()).toEqual(['One'])
    expect(more()).toBeNull()
  })

  it('has nothing left to say when a list that had failed comes and nothing waits', async () => {
    api.listSessions.mockRejectedValue(new Error('down'))
    await open()
    expect(within(pane()).getByRole('alert')).toHaveTextContent("Approvals couldn't load.")
    api.listSessions.mockImplementation(async () => ({ sessions: [] }))
    await poll()
    expect(within(pane()).queryByRole('alert')).toBeNull()
    expect(pane()).toHaveTextContent('Nothing is waiting for you.')
  })

  it('does not say that nothing waits when it could not ask', async () => {
    await open()
    expect(pane()).toHaveTextContent('Nothing is waiting for you.')
    api.listSessions.mockRejectedValue(new Error('down'))
    await poll()
    expect(pane()).not.toHaveTextContent('Nothing is waiting for you.')
    expect(pane()).toHaveTextContent("Hybro couldn't check what waits for you. It keeps trying.")
    api.listSessions.mockImplementation(async () => ({ sessions: [] }))
    await poll()
    expect(pane()).toHaveTextContent('Nothing is waiting for you.')
  })

  it('does not say that nothing waits while a list from before hangs', async () => {
    render(app())
    await pass(1_000)
    api.listRoomHistory.mockImplementation(never)
    fireEvent.click(bell())
    await pass(5_000)
    expect(within(pane()).queryByRole('status', { name: 'Loading' })).toBeNull()
    expect(pane()).not.toHaveTextContent('Nothing is waiting for you.')
  })

  it('reads its list again when the first read of a card is empty', async () => {
    chats = [chat('c1', 'Draft', 9)]
    chatList = [...chats]
    render(app())
    await pass(0)
    answerElsewhere('c1-q')
    api.fetchPendingHitlRequests.mockImplementationOnce(async () => {
      chatList = null
      return { requests: [] }
    })
    fireEvent.click(bell())
    await pass(0)
    expect(cards()).toEqual([])
    expect(bell()).toHaveAccessibleName('Notifications')
  })

  it('leaves out what the list still names but nobody waits for any more', async () => {
    const old = session('s1', 'One', 1)
    old.messages[0].open = false
    sessions = [old]
    sessionList = [old]
    await open()
    expect(cards()).toEqual([])
    expect(more()).toBeNull()
    expect(pane()).toHaveTextContent('Nothing is waiting for you.')
    api.getSessionRecord.mockClear()
    await poll()
    expect(cards()).toEqual([])
    expect(api.getSessionRecord.mock.calls.length).toBeLessThanOrEqual(4)
  })

  it('shows only what still waits when it opens again right after an answer', async () => {
    sessions = [session('s1', 'One', 1), session('s2', 'Two', 2)]
    await open()
    sessionList = [...sessions]
    fireEvent.click(approve('One'))
    await pass(0)
    fireEvent.click(bell())
    fireEvent.click(bell())
    await pass(0)
    expect(cards()).toEqual(['Two'])
  })

  it('makes 10 reads for 11 sessions', async () => {
    sessions = Array.from({ length: 11 }, (_, index) => session(`s${index}`, `Session ${index}`, index))
    await open()
    expect(api.getSessionRecord).toHaveBeenCalledTimes(10)
    expect(cards()).toHaveLength(10)
    expect(cards()).not.toContain('Session 10')
    expect(bell()).toHaveAccessibleName('Notifications, 11 waiting')
  })

  it('reads its list again when a card has lost something', async () => {
    chats = [chat('c1', 'Draft', 9)]
    await open()
    await pass(500)
    answerElsewhere('c1-q')
    api.listRoomHistory.mockClear()
    await act(async () => { await queryClient.refetchQueries({ queryKey: ['hitl-pending'] }) })
    await pass(0)
    expect(api.listRoomHistory).toHaveBeenCalledTimes(1)
    expect(bell()).toHaveAccessibleName('Notifications')
  })
})

describe('Show more', () => {
  const click = async () => {
    fireEvent.click(more()!)
    await pass(0)
  }

  it('brings the rest of a long list', async () => {
    sessions = Array.from({ length: 11 }, (_, index) => session(`s${index}`, `Session ${index}`, index))
    await open()
    await click()
    expect(cards()).toHaveLength(11)
    expect(more()).toBeNull()
  })

  it('brings a session and a chat that came later, at their place', async () => {
    sessions = [session('s1', 'One', 1)]
    chats = [chat('c1', 'Draft', 9)]
    await open()
    sessions = [session('s0', 'New', 0), ...sessions]
    chats = [...chats, chat('c2', 'Trip', 5)]
    await poll()
    await click()
    expect(cards()).toEqual(['New', 'One', 'Trip', 'Draft'])
  })

  it('brings the next question of a chat that its list leaves out while it works', async () => {
    chats = [chat('c1', 'Draft', 9)]
    await open()
    type('Draft', 'Customers')
    await pass(0)
    chats[0].asked = [{ id: 'next', prompt: 'How long?' }]
    chats[0].status = 'processing'
    await poll()
    expect(card('Draft')).not.toHaveTextContent('How long?')
    await click()
    expect(card('Draft')).toHaveTextContent('How long?')
    expect(within(card('Draft')).getByRole('textbox')).toBeInTheDocument()
  })

  it('brings a second held message of a session', async () => {
    sessions = [session('s1', 'One', 1)]
    await open()
    sessions[0].messages.push({ id: 's1-1', prompt: 'Second', open: true })
    await poll()
    expect(card('One')).not.toHaveTextContent('Second')
    await click()
    expect(card('One')).toHaveTextContent('Second')
  })

  it('leaves no old button while it reads, and the focus on the pane', async () => {
    sessions = [session('s1', 'One', 1)]
    await open()
    sessions.push(session('s2', 'Two', 2))
    await poll()
    const old = approve('One')
    api.getSessionRecord.mockImplementation(never)
    more()!.focus()
    fireEvent.click(more()!)
    expect(old).not.toBeInTheDocument()
    expect(more()).toBeNull()
    await pass(0)
    expect(pane()).toHaveFocus()
    await pass(5_000)
    expect(cards()).toEqual(['One', 'Two'])
    expect(card('One')).toHaveTextContent("This message couldn't load.")
  })

  it('keeps an answer on its way true over new content', async () => {
    sessions = [session('s1', 'One', 1)]
    await open()
    sessions.push(session('s2', 'Two', 2))
    await poll()
    let arrive = () => {}
    api.answerSessionQuestion.mockImplementationOnce(() => new Promise<void>(resolve => { arrive = resolve }))
    fireEvent.click(approve('One'))
    await click()
    answerElsewhere('s1-0')
    arrive()
    await pass(0)
    expect(within(card('One')).getByRole('status')).toHaveTextContent('You approved this message.')
  })

  it('keeps an own answer over a second one that came too late', async () => {
    sessions = [session('s1', 'One', 1)]
    await open()
    sessions.push(session('s2', 'Two', 2))
    await poll()
    const arrive: (() => void)[] = []
    const works = api.answerSessionQuestion.getMockImplementation()!
    api.answerSessionQuestion.mockImplementation(async (...args: unknown[]) => {
      await new Promise<void>(resolve => { arrive.push(resolve) })
      return works(...args)
    })
    fireEvent.click(approve('One'))
    await click()
    fireEvent.click(within(card('One')).getByRole('button', { name: 'Refuse' }))
    for (const answer of arrive) {
      answer()
      await pass(0)
      expect(within(card('One')).getByRole('status')).toHaveTextContent('You approved this message.')
    }
    expect(arrive).toHaveLength(2)
  })
})

describe('the first read of a card', () => {
  it.each([
    ['fails', async () => { throw new Error('down') }, 0],
    ['takes too long', never, 5_000],
  ])('%s: a line with Retry, which stays over a read that works', async (_name, read, wait) => {
    sessions = [session('s1', 'One', 1), session('s2', 'Two', 2)]
    const works = api.getSessionRecord.getMockImplementation()!
    api.getSessionRecord.mockImplementation((id: string) => id === 's1' ? read() : works(id))
    await open()
    await pass(wait)
    expect(cards()).toEqual(['One', 'Two'])
    expect(card('One')).toHaveTextContent("This message couldn't load.")
    expect(within(card('One')).getByRole('link', { name: 'View session' })).toHaveAttribute('href', '/sessions/s1')
    api.getSessionRecord.mockImplementation(works)
    await poll()
    expect(within(card('One')).queryByRole('button', { name: 'Approve' })).toBeNull()
    expect(more()).toBeNull()
    fireEvent.click(within(card('One')).getByRole('button', { name: 'Retry' }))
    await pass(0)
    expect(approve('One')).toBeInTheDocument()
  })

  it('takes with Retry only a read that starts after the click, and leaves out what is over', async () => {
    chats = [chat('c1', 'Draft', 9)]
    const works = api.fetchPendingHitlRequests.getMockImplementation()!
    api.fetchPendingHitlRequests.mockRejectedValue(new Error('down'))
    await open()
    let arrive: (rows: unknown) => void = () => {}
    api.fetchPendingHitlRequests.mockImplementation(() => new Promise(resolve => { arrive = resolve }))
    await pass(10_000)
    const old = arrive
    const before = await works('c1')
    answerElsewhere('c1-q')
    api.fetchPendingHitlRequests.mockImplementation(works)
    fireEvent.click(within(card('Draft')).getByRole('button', { name: 'Retry' }))
    old(before)
    await pass(0)
    expect(cards()).toEqual([])
    expect(pane()).toHaveTextContent('Nothing is waiting for you.')
  })

  it('brings no button with Retry beside those that can be clicked', async () => {
    sessions = [session('s1', 'One', 1), session('s2', 'Two', 2)]
    const works = api.getSessionRecord.getMockImplementation()!
    api.getSessionRecord.mockImplementation((id: string) => id === 's1' ? Promise.reject(new Error('down')) : works(id))
    await open()
    const below = approve('Two')
    api.getSessionRecord.mockImplementation(never)
    fireEvent.click(within(card('One')).getByRole('button', { name: 'Retry' }))
    expect(below).not.toBeInTheDocument()
    expect(within(pane()).getByRole('status', { name: 'Loading' })).toBeInTheDocument()
  })

  it('keeps a chat that failed and left its list, in the new content', async () => {
    chats = [chat('c1', 'Draft', 9)]
    const works = api.fetchPendingHitlRequests.getMockImplementation()!
    api.fetchPendingHitlRequests.mockRejectedValue(new Error('down'))
    await open()
    chats[0].status = 'processing'
    api.fetchPendingHitlRequests.mockImplementation(works)
    fireEvent.click(within(card('Draft')).getByRole('button', { name: 'Retry' }))
    await pass(0)
    expect(within(card('Draft')).getByRole('textbox')).toBeInTheDocument()
  })
})
