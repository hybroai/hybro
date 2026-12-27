import { describe, expect, it } from 'vitest'
import type { SessionState } from '@/lib/api/session'
import {
  agentStatusRank, agentStatusView, inactiveReasonText, messageStatus, roomStatusView, RULE_ANSWER, SESSION_STATUS, sessionStatus,
  STATUS_LOOK, type SessionStatus, type StatusTone,
} from '@/lib/status'

describe('status mapping (spec 7.2)', () => {
  it('maps agent states', () => {
    expect(agentStatusView('active')).toEqual({ label: 'Online', tone: 'done' })
    expect(agentStatusView('inactive')).toEqual({ label: 'Offline', tone: 'offline' })
    expect(agentStatusView('unavailable')).toEqual({ label: 'Offline', tone: 'offline' })
    expect(agentStatusView('unknown')).toEqual({ label: 'Unverified', tone: 'idle' })
    expect(agentStatusView('deleted')).toEqual({ label: 'Removed', tone: 'failed' })
  })

  it('names the setup an inactive agent waits for', () => {
    expect(agentStatusView('inactive', 'provider_not_configured')).toEqual({ label: 'Needs model provider', tone: 'waiting' })
    expect(agentStatusView('inactive', 'image_model_not_configured')).toEqual({ label: 'Needs image model', tone: 'waiting' })
    // A stale reason never overrides an active or removed status.
    expect(agentStatusView('active', 'provider_not_configured').label).toBe('Online')
    expect(inactiveReasonText('provider_not_configured')).toBe('Needs a model provider. Set one up in Settings, Model provider.')
    expect(inactiveReasonText('image_model_not_configured')).toBe('Needs an image model. Choose one in Settings, Model provider.')
    expect(inactiveReasonText(null)).toBeNull()
  })

  it('never shows offline in red', () => {
    expect(agentStatusView('inactive').tone).not.toBe('failed')
    expect(STATUS_LOOK.offline.text).not.toBe(STATUS_LOOK.failed.text)
  })

  it('gives a message that waits, runs or failed a shape of its own', () => {
    const shape = (status: SessionStatus) => STATUS_LOOK[SESSION_STATUS[status].tone].shape
    expect(shape('waiting_on_owner')).toBe('ring')
    expect(shape('needs_answer')).toBe('ring')
    expect(shape('waiting_on_client')).toBe('ring')
    expect(shape('working')).toBe('arc')
    expect(shape('failed')).toBe('cross')
    for (const status of ['completed', 'denied', 'rejected', 'canceled', 'open'] as const) expect(shape(status)).toBe('dot')
  })

  it('gives each answer of a rule a colour and an icon of its own', () => {
    expect(Object.entries(RULE_ANSWER)).toEqual([
      ['ask', { label: 'Ask me first', tone: 'waiting' }], ['deny', { label: 'Deny', tone: 'denied' }], ['allow', { label: 'Allow', tone: 'done' }],
    ])
    const looks = Object.values(RULE_ANSWER).map(({ tone }) => STATUS_LOOK[tone])
    expect(new Set(looks.map(look => look.text)).size).toBe(3)
    expect(new Set(looks.map(look => look.icon)).size).toBe(3)
  })

  it('maps room states', () => {
    expect(roomStatusView('idle')).toBeNull()
    expect(roomStatusView('queued')).toEqual({ label: 'Queued', tone: 'idle' })
    expect(roomStatusView('processing')).toEqual({ label: 'Running', tone: 'running' })
    expect(roomStatusView('awaiting_input')).toEqual({ label: 'Needs input', tone: 'question' })
  })

  const session = (state: SessionState, reason: string | null = null, clientId: string | null = 'client-1') => ({ state, reason, clientId })
  const shown = (status: SessionStatus) => SESSION_STATUS[status]

  it.each<[SessionState, string | null, string | null, string, StatusTone]>([
    ['waiting_on_owner', null, 'client-1', 'Needs approval', 'waiting'],
    ['waiting_on_client', null, 'hybro_orchestrator', 'Needs your answer', 'question'],
    ['waiting_on_client', null, 'client-1', 'Waiting on client', 'client'],
    ['waiting_on_client', null, null, 'Waiting on client', 'client'],
    ['working', null, 'client-1', 'Running', 'running'],
    ['completed', null, 'client-1', 'Completed', 'done'],
    ['denied', "The owner's check rule rule_abc denied this agent call.", 'client-1', 'Denied by a rule', 'stopped'],
    ['rejected', null, 'client-1', 'Refused by you', 'stopped'],
    ['failed', 'agent_failed', 'client-1', 'Failed', 'failed'],
    ['failed', null, 'client-1', 'Failed', 'failed'],
    ['failed', 'canceled:client_canceled', 'client-1', 'Canceled', 'stopped'],
    ['open', null, 'client-1', 'Open', 'idle'],
  ])('shows a session or a message that is %s (%s, client %s) as %s', (state, reason, clientId, label, tone) => {
    expect(shown(sessionStatus(session(state, reason, clientId)))).toEqual({ label, tone })
    expect(shown(messageStatus(session(state, reason, clientId)))).toEqual({ label, tone })
  })

  it('shows a session as closed, and a message that the close ended as canceled', () => {
    expect(shown(sessionStatus(session('closed')))).toEqual({ label: 'Closed', tone: 'stopped' })
    expect(shown(messageStatus(session('closed')))).toEqual({ label: 'Canceled', tone: 'stopped' })
  })

  it('orders the statuses by who has to act', () => {
    expect(Object.keys(SESSION_STATUS)).toEqual([
      'waiting_on_owner', 'needs_answer', 'failed', 'working', 'waiting_on_client', 'completed',
      'denied', 'rejected', 'canceled', 'closed', 'open',
    ])
  })

  it('gives every tone an icon and a text color', () => {
    expect(Object.keys(STATUS_LOOK)).toHaveLength(10)
    for (const { icon, text } of Object.values(STATUS_LOOK)) {
      expect(icon).toBeTruthy()
      expect(text).toMatch(/^text-status-/)
    }
  })

  it('exposes a status sort rank', () => {
    expect(agentStatusRank('active')).toBeLessThan(agentStatusRank('unknown'))
    expect(agentStatusRank('unknown')).toBeLessThan(agentStatusRank('inactive'))
    expect(agentStatusRank('inactive')).toBeLessThan(agentStatusRank('deleted'))
  })
})
