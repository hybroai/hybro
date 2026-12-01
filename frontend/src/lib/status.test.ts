import { describe, expect, it } from 'vitest'
import { sessionStateView } from './status'
import { SESSION_STATES } from './session-list-state'

describe('session state labels', () => {
  it('labels a step a check rule denied apart from an owner rejection', () => {
    expect(sessionStateView('denied').label).toBe('Denied')
    expect(sessionStateView('rejected').label).toBe('Rejected')
  })

  it('offers every state in the list filter', () => {
    expect(SESSION_STATES).toContain('denied')
    expect(SESSION_STATES).toContain('open')
  })

  it('labels a question held for the client as With client, not Needs you', () => {
    expect(sessionStateView('waiting_on_client').label).toBe('With client')
    expect(sessionStateView('waiting_on_client').label).not.toBe('Needs you')
    expect(SESSION_STATES.indexOf('waiting_on_client')).toBe(
      SESSION_STATES.indexOf('waiting_on_owner') + 1,
    )
  })

  it('shows a session opened without a step as Open', () => {
    expect(sessionStateView('open')).toMatchObject({ label: 'Open', tone: 'offline' })
  })
})
