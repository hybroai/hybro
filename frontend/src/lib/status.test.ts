import { describe, expect, it } from 'vitest'
import { SESSION_STATUS } from './status'
import { SESSION_STATES } from './session-list-state'

describe('session states in the list filter', () => {
  it('offers every state, and names each one', () => {
    expect(SESSION_STATES).toContain('denied')
    expect(SESSION_STATES).toContain('open')
    expect(SESSION_STATES.map(state => SESSION_STATUS[state]?.label)).not.toContain(undefined)
  })

  it('puts a question held for the client right after the one held for the owner', () => {
    expect(SESSION_STATES.indexOf('waiting_on_client')).toBe(SESSION_STATES.indexOf('waiting_on_owner') + 1)
  })
})
