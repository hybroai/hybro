import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { http, HttpResponse } from 'msw'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import type React from 'react'
import { toast } from 'sonner'
import { server } from '../../../setup/msw-server'
import { stubFetchWithoutSignal } from '../../../utils/fetch-without-signal'
import { FIELDS, settingsView } from '../../../fixtures/instance-settings'
import { getApiUrl } from '@/lib/utils'
import { publicConfig } from '@/lib/config'
import { RESTART_POLL_MS, instanceSettingsQueryKey } from '@/hooks/useInstanceSettings'
import type { SettingsField, SettingsView } from '@/lib/api/settings'
import { RestartBanner } from '@/components/settings/restart-banner'
import { SystemPage } from '@/components/settings/system-page'

vi.mock('next/navigation', () => ({ useSearchParams: () => new URLSearchParams() }))

// The settings routes are mocked; nothing reaches a backend.
const RESTARTING = 'Restarting Hybro. This page connects again by itself.'
const idle = { state: 'idle' as const, error: null, updated_at: null }
const completed = { available: true, state: 'completed' as const, error: null, updated_at: 2 }
let view: SettingsView
let restarts: number

function renderWith(node: React.ReactNode) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const result = render(<QueryClientProvider client={queryClient}>{node}</QueryClientProvider>)
  return { ...result, queryClient }
}

const waiting = (...keys: string[]) => FIELDS.map(field => (keys.includes(field.key) ? { ...field, restart_pending: true } : field))

beforeEach(() => {
  view = settingsView()
  restarts = 0
  stubFetchWithoutSignal()
  server.use(
    http.get(getApiUrl('settings'), () => HttpResponse.json(view)),
    http.post(getApiUrl('settings/restart'), () => {
      restarts += 1
      view = { ...view, restart: { available: true, state: 'requested', error: null, updated_at: 1 } }
      return HttpResponse.json({ restart: view.restart }, { status: 202 })
    }),
  )
})

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

describe('RestartBanner', () => {
  it('names the saved settings that wait, and restarts', async () => {
    view = settingsView({ restart_pending: true }, waiting('backend.approval_deadline_hours', 'backend.agent_health_check_interval'))
    renderWith(<RestartBanner />)
    expect(await screen.findByText('Saved, but not in use yet: Approval deadline (hours), Time between checks (seconds).')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Restart now' }))
    await waitFor(() => expect(restarts).toBe(1))
    expect(await screen.findByText(RESTARTING)).toBeInTheDocument()
  })

  it('names nothing when only the image size waits, which is not in the list', async () => {
    view = settingsView({ restart_pending: true })
    renderWith(<RestartBanner />)
    expect(await screen.findByText('Saved, but not in use yet.')).toBeInTheDocument()
  })

  it('asks for a terminal restart where Hybro cannot restart itself', async () => {
    view = settingsView({ restart_pending: true, restart: { ...idle, available: false } })
    renderWith(<RestartBanner />)
    expect(await screen.findByText('Saved, but not in use yet. Restart Hybro from the terminal to use it.')).toBeInTheDocument()
    expect(screen.queryByRole('button')).not.toBeInTheDocument()
  })

  it('reports a failed restart', async () => {
    view = settingsView({ restart: { available: true, state: 'failed', error: 'The frontend did not start.', updated_at: 5 } })
    renderWith(<RestartBanner />)
    expect(await screen.findByRole('alert')).toHaveTextContent('The last restart failed: The frontend did not start. Check the logs with hybro logs.')
  })

  it('polls through a restart, keeps the last view while the backend is down, and says once when it ends', async () => {
    const success = vi.spyOn(toast, 'success')
    vi.useFakeTimers({ shouldAdvanceTime: true })
    try {
      let down = false
      let failedPolls = 0
      server.use(http.get(getApiUrl('settings'), () => {
        if (!down) return HttpResponse.json(view)
        failedPolls += 1
        return HttpResponse.error()
      }))
      view = settingsView({ restart_pending: true })
      const { container, queryClient } = renderWith(<RestartBanner />)

      for (const round of [1, 2]) {
        fireEvent.click(await screen.findByRole('button', { name: 'Restart now' }))
        expect(await screen.findByText(RESTARTING)).toBeInTheDocument()
        down = true
        failedPolls = 0
        await vi.advanceTimersByTimeAsync(RESTART_POLL_MS * 2)
        expect(failedPolls).toBeGreaterThanOrEqual(2)
        expect(screen.getByText(RESTARTING)).toBeInTheDocument()
        expect(success).toHaveBeenCalledTimes(round - 1)
        view = settingsView({ restart: completed })
        down = false
        await vi.advanceTimersByTimeAsync(RESTART_POLL_MS)
        await waitFor(() => expect(success).toHaveBeenCalledTimes(round))
        expect(success).toHaveBeenLastCalledWith('Hybro restarted.')
        expect(container).toBeEmptyDOMElement()
        view = settingsView({ restart_pending: true, restart: completed })
        await queryClient.refetchQueries({ queryKey: instanceSettingsQueryKey })
      }
      expect(success).toHaveBeenCalledTimes(2)
    } finally {
      vi.useRealTimers()
    }
  })

  it('says nothing about a restart that this page did not see', async () => {
    const success = vi.spyOn(toast, 'success')
    view = settingsView({ restart: completed })
    const { container, queryClient } = renderWith(<RestartBanner />)
    await waitFor(() => expect(queryClient.getQueryData(instanceSettingsQueryKey)).toBeDefined())
    expect(container).toBeEmptyDOMElement()
    expect(success).not.toHaveBeenCalled()
  })

  it('shows a starting restart from any control, so it is not asked twice', async () => {
    let release: () => void = () => {}
    server.use(http.post(getApiUrl('settings/restart'), async () => {
      restarts += 1
      await new Promise<void>(resolve => { release = resolve })
      view = { ...view, restart: { available: true, state: 'requested', error: null, updated_at: 1 } }
      return HttpResponse.json({ restart: view.restart }, { status: 202 })
    }))
    view = settingsView({ restart_pending: true })
    renderWith(<SystemPage />)
    fireEvent.click(await screen.findByRole('button', { name: 'Restart' }))
    fireEvent.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name: 'Restart' }))
    expect(await screen.findByText(RESTARTING)).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Restart now' })).not.toBeInTheDocument()
    await waitFor(() => expect(screen.getByRole('button', { name: 'Restart' })).toBeDisabled())
    release()
    await waitFor(() => expect(restarts).toBe(1))
  })

  it('reports a refused restart request and keeps offering the restart', async () => {
    const error = vi.spyOn(toast, 'error')
    server.use(http.post(getApiUrl('settings/restart'), () => HttpResponse.json(
      { detail: 'The configuration is invalid.', code: 'config_invalid' }, { status: 409 },
    )))
    view = settingsView({ restart_pending: true })
    renderWith(<RestartBanner />)
    fireEvent.click(await screen.findByRole('button', { name: 'Restart now' }))
    await waitFor(() => expect(error).toHaveBeenCalledWith('The configuration is invalid.'))
    expect(await screen.findByRole('button', { name: 'Restart now' })).toBeInTheDocument()
  })

  it('follows a restart another tab started when this one is refused', async () => {
    server.use(http.post(getApiUrl('settings/restart'), () => {
      view = { ...view, restart: { available: true, state: 'restarting', error: null, updated_at: 3 } }
      return HttpResponse.json({ detail: 'A restart is already in progress.', code: 'restart_in_progress' }, { status: 409 })
    }))
    view = settingsView({ restart_pending: true })
    renderWith(<RestartBanner />)
    fireEvent.click(await screen.findByRole('button', { name: 'Restart now' }))
    expect(await screen.findByText(RESTARTING)).toBeInTheDocument()
    await waitFor(() => expect(screen.queryByRole('button', { name: 'Restart now' })).not.toBeInTheDocument())
  })

  describe('a setting that a browser reads once per page load', () => {
    const field: SettingsField = {
      ...FIELDS[0], key: 'frontend.max_message_length', label: 'Maximum message length',
      value: publicConfig().max_message_length, restart_pending: false,
    }
    const RELOAD = 'Reload this page to use the new Maximum message length.'

    it('asks for a reload when Hybro uses another value than this page, whoever restarted it', async () => {
      view = settingsView({}, [...FIELDS, { ...field, value: publicConfig().max_message_length + 1 }])
      renderWith(<RestartBanner />)
      expect(await screen.findByText(RELOAD)).toBeInTheDocument()
      expect(screen.getByRole('button', { name: 'Reload page' })).toBeInTheDocument()
    })

    it.each([
      ['the values are the same', field, true],
      ['the new value still waits for a restart', { ...field, value: 1, restart_pending: true }, true],
      ['Hybro runs from a checkout, where a reload does not bring it', { ...field, value: 1 }, false],
    ])('does not when %s', async (_case, shown, available) => {
      view = settingsView({ restart: { ...idle, available } }, [...FIELDS, shown])
      const { queryClient } = renderWith(<RestartBanner />)
      await waitFor(() => expect(queryClient.getQueryData(instanceSettingsQueryKey)).toBeDefined())
      expect(screen.queryByText(RELOAD)).not.toBeInTheDocument()
    })
  })
})
