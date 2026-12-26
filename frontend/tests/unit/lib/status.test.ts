import { describe, expect, it } from 'vitest'
import {
  agentStatusRank, agentStatusView, gatewayStatusView, inactiveReasonText, roomStatusView, sessionStateView, STATUS_LOOK,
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
    expect(gatewayStatusView('unavailable').tone).not.toBe('failed')
    expect(STATUS_LOOK.offline.text).not.toBe(STATUS_LOOK.failed.text)
  })

  it('maps gateway states', () => {
    expect(gatewayStatusView('ready')).toEqual({ label: 'Ready', tone: 'done' })
    expect(gatewayStatusView('unsupported_auth')).toEqual({ label: 'Unavailable', tone: 'offline' })
    expect(gatewayStatusView('error')).toEqual({ label: "Can't check", tone: 'failed' })
    expect(gatewayStatusView('checking')).toEqual({ label: 'Checking', tone: 'running' })
  })

  it('maps room states', () => {
    expect(roomStatusView('idle')).toBeNull()
    expect(roomStatusView('queued')).toEqual({ label: 'Queued', tone: 'idle' })
    expect(roomStatusView('processing')).toEqual({ label: 'Running', tone: 'running' })
    expect(roomStatusView('awaiting_input')).toEqual({ label: 'Needs input', tone: 'question' })
  })

  it('maps session states', () => {
    expect(sessionStateView('waiting_on_owner')).toEqual({ label: 'Needs you', tone: 'waiting' })
    expect(sessionStateView('waiting_on_client')).toEqual({ label: 'With client', tone: 'client' })
    expect(sessionStateView('working')).toEqual({ label: 'Working', tone: 'running' })
    expect(sessionStateView('open')).toEqual({ label: 'Open', tone: 'idle' })
    expect(sessionStateView('completed')).toEqual({ label: 'Completed', tone: 'done' })
    expect(sessionStateView('rejected')).toEqual({ label: 'Rejected', tone: 'stopped' })
    expect(sessionStateView('denied')).toEqual({ label: 'Denied', tone: 'stopped' })
    expect(sessionStateView('failed')).toEqual({ label: 'Failed', tone: 'failed' })
    expect(sessionStateView('closed')).toEqual({ label: 'Closed', tone: 'stopped' })
  })

  it('gives every tone an icon and a text color', () => {
    expect(Object.keys(STATUS_LOOK)).toHaveLength(9)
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
