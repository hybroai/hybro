import { describe, expect, it } from 'vitest'
import type { HitlPendingRequest } from '@/lib/api/hitl'
import { pendingQuestions } from '@/lib/hitl/pending-questions'

const row = (more: Partial<HitlPendingRequest> = {}): HitlPendingRequest => ({
  request_id: 'r1', message_id: 'm1', source: 'supervisor', prompt: 'Who reads this?', prompt_type: 'text', status: 'pending',
  interaction_id: 'i1', interaction_version: 3, question_index: 0, client_request_id: 'client-request-1', created_at: '2026-12-26T09:00:00Z', ...more,
})

describe('pendingQuestions', () => {
  it('gives nothing for nothing', () => {
    expect(pendingQuestions([])).toEqual([])
  })

  it('keeps what an answer needs: the ids, the version and the client request id', () => {
    expect(pendingQuestions([row()])).toEqual([{
      id: 'i1', version: 3, askedAt: '2026-12-26T09:00:00Z',
      hitls: [expect.objectContaining({
        hitlId: 'r1', interactionId: 'i1', clientRequestId: 'client-request-1', source: 'supervisor', prompt: 'Who reads this?',
        promptType: 'text', lifecycleState: 'open', groupIndex: 0,
      })],
    }])
  })

  it.each([undefined, null, 0])('has no version when the row says %s: the backend takes none under 1', version => {
    expect(pendingQuestions([row({ interaction_version: version })])[0].version).toBeNull()
  })

  it.each(['text', 'textarea', 'choice', 'single_choice', 'multi_choice', 'confirmation', 'approval', 'authentication', 'date'] as const)('keeps the type %s', type => {
    expect(pendingQuestions([row({ prompt_type: type })])[0].hitls[0].promptType).toBe(type)
  })

  it('shows a type it does not know as text', () => {
    expect(pendingQuestions([row({ prompt_type: 'slider' as never })])[0].hitls[0].promptType).toBe('text')
  })

  it('keeps the choices, the header and "Other"', () => {
    const [{ hitls: [hitl] }] = pendingQuestions([row({
      prompt_type: 'single_choice', choices: ['a', 'b'], header: 'Readers', allow_other: true, choice_options: [{ value: 'a', label: 'Customers' }],
    })])
    expect(hitl.choices).toEqual(['a', 'b'])
    expect(hitl.presentation).toEqual({ header: 'Readers', allowOther: true, choiceOptions: [{ value: 'a', label: 'Customers' }] })
  })

  it('makes one entry for each interaction, with all its questions', () => {
    const questions = pendingQuestions([
      row(), row({ request_id: 'r2', question_index: 1 }), row({ request_id: 'r3', interaction_id: 'i2', interaction_version: 1 }),
    ])
    expect(questions.map(({ id, version, hitls }) => [id, version, hitls.map(hitl => hitl.hitlId)])).toEqual([
      ['i1', 3, ['r1', 'r2']], ['i2', 1, ['r3']],
    ])
  })
})
