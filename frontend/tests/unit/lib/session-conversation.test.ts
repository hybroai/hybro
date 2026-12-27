import { describe, expect, it } from 'vitest'
import type { SessionFile, SessionStep, SessionStepQuestion } from '@/lib/api/session'
import { boxHolds, messageEntries, sessionFiles, visibleText, type Box, type Entry } from '@/lib/session-conversation'

const CLIENT = { client_id: 'client-1', name: 'GitHub Actions', has_token: true }
const NO_TOKEN = { client_id: 'no_token', name: 'No token', has_token: false }
const HYBRO_CHAT = { client_id: 'hybro_orchestrator', name: 'Hybro orchestrator', has_token: false }
const SENT = '2026-12-25T18:26:00Z'
const END = '2026-12-25T18:27:00Z'

const file = (id: string, name: string): SessionFile => ({ file_id: id, name, mime_type: 'text/plain', size_bytes: 5 })

function question(overrides: Partial<SessionStepQuestion> = {}): SessionStepQuestion {
  return {
    question_id: 'q-1', asked_by: 'agent', prompt_type: 'information', asked_at: '2026-12-25T18:26:10Z',
    items: [{ label: null, text: 'Which branch?' }], outcome: 'pending', resolved_at: null, answers: [], answered_by: null,
    answered_by_client_id: null, ...overrides,
  }
}
const answered = (overrides: Partial<SessionStepQuestion> = {}) => question({
  outcome: 'answered', resolved_at: '2026-12-25T18:26:30Z', answers: [{ label: null, text: 'main' }], answered_by: 'client',
  answered_by_client_id: 'client-1', ...overrides,
})
const rule = (overrides: Partial<SessionStepQuestion> = {}) => question({
  question_id: 'q-rule', asked_by: 'system', prompt_type: 'approval', items: [{ label: null, text: 'Allow this call to Test Agent - Run tests?' }], ...overrides,
})

function step(overrides: Partial<SessionStep> = {}): SessionStep {
  return {
    step_id: 'cr-1', client_id: 'client-1', prompt: 'Run the tests.', files: [], agent_id: 'agent-1', agent_name: 'Test Agent', skill: 'Run tests',
    chosen_by: 'named', state: 'working', reason: null, agent_message: null, result: null, reply_files: [], sent_at: SENT, started_at: SENT,
    finished_at: null, duration_ms: null, questions: [], ...overrides,
  }
}
const ended = (overrides: Partial<SessionStep>) => step({ finished_at: END, ...overrides })

const text = (value: string) => ({ type: 'text', text: value })
const missing = (value: string) => ({ type: 'missing', text: value })
const boxes = (entries: Entry[]) => entries.filter((entry): entry is Box => entry.kind === 'box')
/** The entries after the client's box. */
const after = (value: SessionStep, client = CLIENT) => messageEntries(value, client).slice(1)

describe('a message as a conversation', () => {
  it('starts with what the client sent, to whom, when, and with which files', () => {
    const [sent] = messageEntries(step({ files: [file('f-1', 'notes.md')] }), CLIENT)
    expect(sent).toMatchObject({
      kind: 'box', side: 'client', name: 'GitHub Actions', to: 'Test Agent', at: SENT, content: [text('Run the tests.')],
      files: [{ file: file('f-1', 'notes.md'), by: 'GitHub Actions', at: SENT }],
    })
  })

  it('says when the record has no text, and names no agent when it has none', () => {
    const [sent, working] = messageEntries(step({ prompt: '', agent_id: null, agent_name: null }), CLIENT)
    expect(sent).toMatchObject({ to: null, content: [missing('The text of this message is not available.')] })
    expect(working).toMatchObject({ side: 'agent', name: 'The agent' })
  })

  it.each([
    [NO_TOKEN, 'No token', 'Waiting for the client to answer', 'The client canceled this message', 'The client'],
    [HYBRO_CHAT, 'Hybro Chat', 'Waiting for your answer in Chat', 'Hybro Chat canceled this message', 'Hybro Chat'],
    [CLIENT, 'GitHub Actions', 'Waiting for GitHub Actions to answer', 'GitHub Actions canceled this message', 'GitHub Actions'],
  ])('names the client $client_id', (client, badge, waiting, canceled, by) => {
    const asked = step({ state: 'waiting_on_client', questions: [question()], files: [file('f-1', 'notes.md')] })
    expect(messageEntries(asked, client)[0]).toMatchObject({ name: badge, files: [{ by }] })
    expect(after(asked, client).at(-1)).toMatchObject({ kind: 'line', tone: 'client', text: waiting })
    expect(after(ended({ state: 'failed', reason: 'canceled:client_canceled' }), client)).toMatchObject([{ kind: 'line', text: canceled, at: END }])
  })

  it('keeps the name of a client that is only called No token', () => {
    const named = { client_id: 'client-9', name: 'No token', has_token: true }
    expect(after(step({ state: 'waiting_on_client', questions: [question()] }), named).at(-1)).toMatchObject({ text: 'Waiting for No token to answer' })
  })

  it('holds the message with the rule\'s own question, and shows its hidden characters', () => {
    const entries = messageEntries(step({
      state: 'waiting_on_owner', prompt: 'Pay \u202e001$', agent_name: 'Test\u200b Agent', files: [file('f-1', 'a\u202egpj.exe')], questions: [rule()],
    }), CLIENT)
    expect(entries).toHaveLength(1)
    expect(entries[0]).toMatchObject({
      look: 'held', to: 'Test? Agent', content: [text('Pay ?001$')], files: [{ file: { file_id: 'f-1', name: 'a?gpj.exe' } }],
      question: { id: 'q-rule', text: 'Allow this call to Test Agent - Run tests?' },
    })
  })

  it('says that you approved it, then that the agent works', () => {
    expect(after(step({ questions: [rule({ outcome: 'answered', answered_by: 'owner', resolved_at: END, answers: [{ label: null, text: 'Approve' }] })] })))
      .toMatchObject([{ kind: 'line', text: 'You approved this message', at: END }, { kind: 'box', side: 'agent', name: 'Test Agent', look: 'working', at: null }])
  })

  it('says that you refused it, once', () => {
    expect(after(ended({ state: 'rejected', questions: [rule({ outcome: 'answered', answered_by: 'owner', resolved_at: END, answers: [{ label: null, text: 'Reject' }] })] })))
      .toMatchObject([{ kind: 'line', tone: 'bad', text: 'You rejected this message, so Test Agent never saw it', at: END }])
  })

  it('says that the rules denied it, without the rule\'s id', () => {
    const entries = after(ended({ state: 'denied', reason: "The owner's check rule rule_abc denied this agent call." }))
    expect(entries).toMatchObject([{ kind: 'line', tone: 'bad', text: 'Your permissions denied this message, so Test Agent never saw it' }])
    expect(JSON.stringify(entries)).not.toContain('rule_abc')
  })

  it('says that you did not answer the rule in time, with no agent', () => {
    expect(after(ended({ state: 'failed', reason: 'question_expired', questions: [rule({ outcome: 'expired', resolved_at: END })] })))
      .toMatchObject([{ kind: 'line', text: 'You did not answer in time, so Test Agent never saw it', at: END }])
  })

  it.each([
    ['the client', { answered_by: 'client', answered_by_client_id: 'client-1' }, 'client', 'GitHub Actions'],
    ['another client', { answered_by: 'client', answered_by_client_id: 'client-2' }, 'client', 'A client'],
    ['the owner', { answered_by: 'owner', answered_by_client_id: null }, 'owner', 'You'],
    ['nobody on record', { answered_by: null, answered_by_client_id: null }, 'owner', 'Someone'],
  ] as const)('shows an answer by %s', (_name, by, side, name) => {
    expect(after(step({ questions: [answered(by)] })).slice(0, 2)).toMatchObject([
      { side: 'agent', name: 'Test Agent', note: 'asked a question', content: [{ type: 'items', items: [{ label: null, text: 'Which branch?' }] }] },
      { side, name, note: 'answered', at: '2026-12-25T18:26:30Z', content: [{ type: 'items', items: [{ label: null, text: 'main' }] }] },
    ])
  })

  it('does not take a missing client for the one that answered', () => {
    expect(after(step({ client_id: null, questions: [answered({ answered_by_client_id: null })] }))[1]).toMatchObject({ name: 'A client' })
  })

  it('says that the answer to a sign-in is not stored', () => {
    expect(after(step({ questions: [answered({ prompt_type: 'sign_in', answers: [] })] }))[1])
      .toMatchObject({ note: 'answered', content: [missing('The answer to a sign-in is not stored')] })
  })

  it.each([
    ['expired', 'Nobody answered'],
    ['canceled', 'The question was canceled'],
  ] as const)('says that a question is over: %s', (outcome, line) => {
    expect(after(step({ questions: [question({ outcome, resolved_at: END })] }))[1]).toMatchObject({ kind: 'line', text: line, at: END })
  })

  it('shows two questions and a rule in the order of time', () => {
    const entries = after(ended({
      state: 'completed', result: 'Done.', duration_ms: 42_000,
      questions: [rule({ outcome: 'answered', answered_by: 'owner' }), answered(), answered({ question_id: 'q-2', items: [{ label: 'Speed', text: 'Fast?' }] })],
    }))
    expect(entries.map(entry => entry.kind === 'line' ? entry.text : `${entry.name}: ${entry.note}`)).toEqual([
      'You approved this message', 'Test Agent: asked a question', 'GitHub Actions: answered', 'Test Agent: asked a question', 'GitHub Actions: answered',
      'Test Agent: took 42 s',
    ])
    expect(new Set(entries.map(entry => entry.key)).size).toBe(entries.length)
  })

  it('shows the reply with its files', () => {
    expect(after(ended({ state: 'completed', result: '**Done**', duration_ms: 42_000, reply_files: [file('f-2', 'report.csv')] }))).toMatchObject([{
      side: 'agent', note: 'took 42 s', at: END, content: [{ type: 'markdown', text: '**Done**' }], files: [{ file: { name: 'report.csv' }, by: 'Test Agent', at: END }],
    }])
  })

  it('says when there is no reply, but not beside the files that are the reply', () => {
    expect(after(ended({ state: 'completed' }))).toMatchObject([{ note: null, content: [missing('The reply is not available.')] }])
    expect(after(ended({ state: 'completed', reply_files: [file('f-2', 'report.csv')] }))).toMatchObject([{ content: [], files: [{}] }])
  })

  it('shows the agent\'s own words after the failure', () => {
    expect(after(ended({ state: 'failed', reason: 'agent_failed', agent_message: 'In use by another.' }))).toMatchObject([{
      side: 'agent', note: 'could not finish', look: 'failed', at: END, content: [text('The agent failed the task.'), text('Test Agent said: In use by another.')],
    }])
  })

  it.each([
    ['time_limit_exceeded', 'This message ran over its time limit.'],
    ['interrupted', 'Hybro stopped while the agent was working.'],
    ['record_unreadable', 'Hybro could not read this message.'],
    ['budget_exhausted', 'This message used up its execution budget.'],
    ['internal_error', 'This message could not be completed.'],
    ['run_not_started', 'This message never started.'],
    ['question_expired', 'The client did not answer in time.'],
    ['question_limit_reached', 'The agent asked too many questions.'],
    ['agent_question_unusable', 'The agent asked a question that Hybro could not use.'],
    ['file_not_accepted', 'The agent does not accept the type of a file.'],
    ['file_not_found', 'A file of this message is no longer available.'],
    ['file_store_unavailable', 'Hybro could not read or store a file.'],
    ['agent_file_unusable', 'The agent returned a file that Hybro could not keep.'],
    ['agent_card_transport_unavailable', 'The agent’s card could not be fetched.'],
    ['agent_card_invalid', 'The agent’s card is not valid.'],
    ['agent_address_refused', 'The agent’s card points to an address that Hybro does not allow.'],
    ['skill_not_found', 'The agent does not have this skill.'],
    ['agent_failed', 'The agent failed the task.'],
    ['agent_rejected', 'The agent rejected the task.'],
    ['agent_canceled', 'The agent canceled the task.'],
    ['agent_expired', 'The agent’s task expired.'],
    ['agent_task_lost', 'The agent no longer has this task. Send the message again.'],
    ['agent_sign_in_required', 'The agent requires a sign-in, which Hybro does not support yet.'],
    ['agent_task_unfinished', 'Hybro did not get the end of the agent’s task.'],
    ['delivery_uncertain', 'The connection failed during the send. The agent may have received the message.'],
    ['agent_error_response', 'The agent answered with an error.'],
    ['agent_reply_too_large', 'The agent’s reply is too long.'],
    ['agent_call_error', 'The agent call failed.'],
    ['agent_not_found', 'The agent was not found.'],
    ['agent_unavailable', 'The agent is not available.'],
    ['subnet_not_found', 'The group was not found.'],
    ['forbidden', 'Hybro did not allow access to the group.'],
    ['agent_timeout', 'The message failed.'],
    [null, 'The message failed.'],
    ['The agent stopped responding.', 'The agent stopped responding.'],
  ])('explains the failure %s', (reason, sentence) => {
    expect(after(ended({ state: 'failed', reason }))).toMatchObject([{ look: 'failed', content: [text(sentence)] }])
  })

  it('names the client that let its agent\'s question expire, after a rule you approved', () => {
    const entries = after(ended({
      state: 'failed', reason: 'question_expired', questions: [rule({ outcome: 'answered', answered_by: 'owner' }), question({ outcome: 'expired', resolved_at: END })],
    }))
    expect(entries.at(-1)).toMatchObject({ look: 'failed', content: [text('The client did not answer in time.')] })
    expect(JSON.stringify(entries)).not.toContain('You did not answer')
  })

  it.each(['canceled', 'canceled:room_closed'])('shows %s as canceled', reason => {
    expect(after(ended({ state: 'failed', reason }))).toMatchObject([{ kind: 'line', text: 'This message was canceled', at: END }])
  })

  it('says that the close came before the agent\'s answer', () => {
    expect(after(ended({ state: 'closed', agent_name: null }))).toMatchObject([{ kind: 'line', text: 'The session was closed before the agent answered', at: END }])
  })
})

describe('find and files', () => {
  const steps = [
    step({ step_id: 'cr-1', files: [file('f-1', 'notes.md')], state: 'completed', finished_at: END, result: 'Kyoto', reply_files: [file('f-2', 'plan.csv')] }),
    step({ step_id: 'cr-2', files: [file('f-2', 'plan.csv'), file('f-1', 'notes.md')], questions: [answered({ answers: [{ label: 'Branch', text: 'main' }] })] }),
  ]

  it('finds a box by name, receiver, text, question and file name', () => {
    const [sent, reply] = boxes(messageEntries(steps[0], CLIENT))
    const [, , answer, working] = boxes(messageEntries(steps[1], CLIENT))
    for (const words of ['github', 'test agent', 'run THE tests', 'notes.md']) expect(boxHolds(sent, words)).toBe(true)
    expect(boxHolds(reply, 'kyoto')).toBe(true)
    expect(boxHolds(reply, 'notes')).toBe(false)
    expect(boxHolds(answer, 'branch')).toBe(true)
    // It says only that the agent works; the drawing leaves it out.
    expect(boxHolds(working, 'test')).toBe(false)
  })

  it('lists each file once, with who added it first', () => {
    expect(sessionFiles(steps, CLIENT)).toEqual([
      { file: file('f-1', 'notes.md'), by: 'GitHub Actions', at: SENT },
      { file: file('f-2', 'plan.csv'), by: 'Test Agent', at: END },
    ])
  })
})

// Each result is the one `visible_text` in backend/approval/text.py gives.
describe('visibleText', () => {
  it.each([
    ['plain text', 'Pay 10$\nnow\tplease', 'Pay 10$\nnow\tplease'],
    ['a bidi control', 'a\u202eb', 'a?b'],
    ['tag characters', 'a\u{E0041}\u{E0042}b', 'a??b'],
    ['a zero-width space and joiner', 'a\u200bb\u200dc', 'a?b?c'],
    ['controls', 'a\u0000b\u001bc\rd', 'a?b?c?d'],
    ['a private-use, an unassigned and a lone surrogate code point', 'a\ue000b\u0378c\ud800d', 'a?b?c?d'],
    ['line and paragraph separators', 'a\u2028b\u2029c', 'a?b?c'],
    ['blank letters', '\u3164\u2800\u115f\u1160\uffa0\u034f', '??????'],
    ['a variation selector', '\u2764\ufe0f', '\u2764?'],
    ['three marks on one letter', 'e\u0301\u0302\u0303\u0304x', 'e\u0301\u0302??x'],
    ['other spaces', 'a\u00a0b\u3000c', 'a b c'],
    ['Windows line ends', 'a\r\nb', 'a\nb'],
    ['50 blank lines', `a${'\n'.repeat(51)}b`, 'a\n\nb'],
    ['blank lines with spaces in them', 'a\n \n\t\n\u00a0\nb', 'a\n\nb'],
    ['one blank line', 'a\n\nb', 'a\n\nb'],
  ])('shows %s', (_name, raw, shown) => {
    expect(visibleText(raw)).toBe(shown)
  })
})
