import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { http, HttpResponse } from 'msw'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import type React from 'react'
import { server } from '../../../setup/msw-server'
import { stubFetchWithoutSignal } from '../../../utils/fetch-without-signal'
import { FIELDS, settingsView } from '../../../fixtures/instance-settings'
import { toast } from 'sonner'
import { getApiUrl } from '@/lib/utils'
import type { SettingsView } from '@/lib/api/settings'
import { GeneralPage } from '@/components/settings/general-page'

vi.mock('next/navigation', () => ({ useRouter: () => ({ replace: vi.fn() }) }))

// Every settings and setup route is mocked; nothing reaches a backend.
let view: SettingsView
let puts: unknown[]
let restarts: number

function renderWith(node: React.ReactNode) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const result = render(<QueryClientProvider client={queryClient}>{node}</QueryClientProvider>)
  return { ...result, queryClient }
}

beforeEach(() => {
  view = settingsView()
  puts = []
  restarts = 0
  stubFetchWithoutSignal()
  server.use(
    http.get(getApiUrl('settings'), () => HttpResponse.json(view)),
    http.put(getApiUrl('settings'), async ({ request }) => {
      const body = await request.json() as { values: Record<string, unknown> }
      puts.push(body)
      const changed = Object.keys(body.values)
      const restartRequired = changed.some(key => FIELDS.find(f => f.key === key)?.apply === 'restart')
      view = settingsView({ revision: 'rev-2', restart_pending: restartRequired }, FIELDS.map(f => (
        f.key in body.values ? { ...f, value: body.values[f.key] as never, source: 'config', restart_pending: f.apply === 'restart' } : f
      )))
      return HttpResponse.json({ changed, restart_required: restartRequired, settings: view })
    }),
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

const saveBar = () => screen.getByRole('region', { name: 'Unsaved changes' })
const barButton = (name: string) => within(saveBar()).getByRole('button', { name })
const save = () => fireEvent.click(barButton('Save'))
const bar = () => [...saveBar().querySelectorAll('p')].map(line => line.textContent)
const type = (label: string, value: string) => fireEvent.change(screen.getByLabelText(label), { target: { value } })

describe('GeneralPage', () => {
  it('lists the groups in plain words and keeps Advanced folded', async () => {
    renderWith(<GeneralPage />)
    expect(screen.getByRole('heading', { level: 1, name: 'General' })).toBeInTheDocument()
    expect(await screen.findByRole('heading', { name: 'Approvals and agents' })).toBeInTheDocument()
    expect(screen.getByRole('heading', { name: 'Logs' })).toBeInTheDocument()
    // Groups without fields are left out.
    expect(screen.queryByRole('heading', { name: 'Chat' })).not.toBeInTheDocument()
    expect(screen.getByLabelText('Log level')).toHaveAccessibleDescription('The least serious entries to keep. Applies right away.')
    expect(screen.queryByText('Live')).not.toBeInTheDocument()

    const advanced = screen.getByRole('button', { name: 'Advanced' })
    expect(advanced).toHaveAttribute('aria-expanded', 'false')
    expect(screen.queryByLabelText('Model call attempts')).not.toBeInTheDocument()
    fireEvent.click(advanced)
    expect(advanced).toHaveAttribute('aria-expanded', 'true')
    expect(screen.getByLabelText('Model call attempts')).toHaveValue('2')
  })

  it('names the default only where the value is another, and Reset goes back to it', async () => {
    renderWith(<GeneralPage />)
    expect(await screen.findByLabelText('Time between checks (seconds)')).toHaveValue('1800')
    expect(screen.getByText('Default: 3600')).toBeInTheDocument()
    expect(screen.getAllByText(/^Default/)).toHaveLength(1)
    fireEvent.click(screen.getByRole('button', { name: 'Reset Time between checks (seconds)' }))
    expect(screen.getByLabelText('Time between checks (seconds)')).toHaveValue('3600')
    expect(screen.queryByText(/^Default/)).not.toBeInTheDocument()
    // A switch says enough by itself.
    fireEvent.click(screen.getByRole('switch', { name: 'Find local agents' }))
    expect(screen.queryByText(/^Default/)).not.toBeInTheDocument()
    save()
    await waitFor(() => expect(puts).toEqual([{ revision: 'rev-1', values: { 'backend.agent_health_check_interval': null, 'backend.local_agent_discovery_enabled': true } }]))
  })

  it('shows a setting that depends on a switch only while the switch is on', async () => {
    renderWith(<GeneralPage />)
    const find = await screen.findByRole('switch', { name: 'Find local agents' })
    expect(screen.queryByLabelText('First port')).not.toBeInTheDocument()
    fireEvent.click(find)
    expect(screen.getByLabelText('Last port')).toBeInTheDocument()
    type('First port', '9500')
    fireEvent.click(find)
    // An unsaved port stays in sight, so nothing is saved unseen.
    expect(screen.getByLabelText('First port')).toHaveValue('9500')
    expect(screen.queryByLabelText('Last port')).not.toBeInTheDocument()
    // Nor does it go away under the cursor while a new number is typed.
    type('First port', '')
    expect(screen.getByLabelText('First port')).toHaveValue('')
  })

  it('shows a hidden setting that a refused save names, until the next edit', async () => {
    const message = 'The last port cannot be below the first port.'
    server.use(http.put(getApiUrl('settings'), () => HttpResponse.json({
      detail: 'Some settings are invalid.', code: 'invalid_settings',
      errors: [{ field: 'backend.local_agent_discovery_port_end', code: 'value_error', message }],
    }, { status: 422 })))
    renderWith(<GeneralPage />)
    const find = await screen.findByRole('switch', { name: 'Find local agents' })
    fireEvent.click(find)
    type('First port', '10000')
    fireEvent.click(find)
    save()
    expect(await screen.findByText(message)).toBeInTheDocument()
    expect(screen.getByLabelText('Last port')).toHaveAccessibleDescription(message)
    expect(barButton('Save')).toHaveAttribute('aria-disabled', 'true')
    // Another first port can be the repair, so the save is open again.
    type('First port', '9500')
    expect(screen.queryByText(message)).not.toBeInTheDocument()
    expect(barButton('Save')).not.toHaveAttribute('aria-disabled')
  })

  it('saves a change that applies right away with one button, and moves the focus to the title', async () => {
    const success = vi.spyOn(toast, 'success')
    renderWith(<GeneralPage />)
    await screen.findByLabelText('Log level')
    type('Log level', 'DEBUG')
    expect(bar()).toEqual(['Log level: INFO → DEBUG'])
    expect(within(saveBar()).getAllByRole('button').map(button => button.textContent)).toEqual(['Discard', 'Save'])

    const focus = vi.spyOn(HTMLElement.prototype, 'focus')
    save()
    await waitFor(() => expect(puts).toEqual([{ revision: 'rev-1', values: { 'backend.log_level': 'DEBUG' } }]))
    await waitFor(() => expect(screen.queryByRole('region', { name: 'Unsaved changes' })).not.toBeInTheDocument())
    expect(success).toHaveBeenCalledWith('Saved.')
    expect(screen.getByRole('heading', { level: 1 })).toHaveFocus()
    // The page stays where it is.
    expect(focus).toHaveBeenLastCalledWith({ preventScroll: true })
  })

  it('offers Save and restart too when a change needs a restart', async () => {
    renderWith(<GeneralPage />)
    await screen.findByLabelText('Log level')
    type('Time between checks (seconds)', '600')
    fireEvent.click(screen.getByRole('switch', { name: 'Find local agents' }))
    type('Log level', 'DEBUG')
    expect(bar()).toEqual(['Time between checks (seconds): 1800 → 600', 'Find local agents: Off → On', 'Log level: INFO → DEBUG'])
    expect(within(saveBar()).getAllByRole('button').map(button => button.textContent)).toEqual(['Discard', 'Save', 'Save and restart'])
    fireEvent.click(barButton('Save and restart'))
    await waitFor(() => expect(restarts).toBe(1))
    expect(puts).toEqual([{ revision: 'rev-1', values: {
      'backend.agent_health_check_interval': 600, 'backend.local_agent_discovery_enabled': true, 'backend.log_level': 'DEBUG',
    } }])
  })

  it.each(['Save', 'Save and restart'])('shows on "%s" that its save runs', async name => {
    // The save never ends.
    server.use(http.put(getApiUrl('settings'), () => new Promise<never>(() => {})))
    renderWith(<GeneralPage />)
    await screen.findByLabelText('Log level')
    type('Time between checks (seconds)', '600')
    fireEvent.click(barButton(name))
    const busy = () => within(saveBar()).getAllByRole('button').filter(button => button.querySelector('.animate-spin')).map(button => button.textContent)
    await waitFor(() => expect(busy()).toEqual([name]))
  })

  it('saves without a restart when asked, and the note then offers it', async () => {
    renderWith(<GeneralPage />)
    await screen.findByLabelText('Log level')
    type('Time between checks (seconds)', '600')
    save()
    expect(await screen.findByText('Saved, but not in use yet: Time between checks (seconds).')).toBeInTheDocument()
    expect(restarts).toBe(0)
  })

  it('has only Save where Hybro cannot restart itself', async () => {
    view = settingsView({ restart: { available: false, state: 'idle', error: null, updated_at: null } })
    renderWith(<GeneralPage />)
    await screen.findByLabelText('Log level')
    type('Time between checks (seconds)', '600')
    expect(within(saveBar()).getAllByRole('button').map(button => button.textContent)).toEqual(['Discard', 'Save'])
  })

  it('keeps the save and offers the restart again when the restart is refused', async () => {
    const error = vi.spyOn(toast, 'error')
    server.use(http.post(getApiUrl('settings/restart'), () => HttpResponse.json(
      { detail: 'The configuration is invalid.', code: 'config_invalid' }, { status: 409 },
    )))
    renderWith(<GeneralPage />)
    await screen.findByLabelText('Log level')
    type('Time between checks (seconds)', '600')
    fireEvent.click(barButton('Save and restart'))
    await waitFor(() => expect(error).toHaveBeenCalledWith('The configuration is invalid.'))
    expect(await screen.findByRole('button', { name: 'Restart now' })).toBeInTheDocument()
    expect(screen.queryByRole('region', { name: 'Unsaved changes' })).not.toBeInTheDocument()
    expect(screen.getByLabelText('Time between checks (seconds)')).toHaveValue('600')
  })

  it('names three changes and counts the rest', async () => {
    renderWith(<GeneralPage />)
    await screen.findByLabelText('Log level')
    fireEvent.click(screen.getByRole('switch', { name: 'Find local agents' }))
    type('Approval deadline (hours)', '48')
    type('Time between checks (seconds)', '600')
    type('First port', '9500')
    type('Log level', 'DEBUG')
    expect(bar()).toEqual([
      'Approval deadline (hours): 168 → 48', 'Time between checks (seconds): 1800 → 600', 'Find local agents: Off → On', 'and 2 more',
    ])
  })

  it('takes every change back with Discard, and moves the focus to the title', async () => {
    renderWith(<GeneralPage />)
    await screen.findByLabelText('Log level')
    type('Approval deadline (hours)', '48')
    fireEvent.click(barButton('Discard'))
    expect(screen.getByLabelText('Approval deadline (hours)')).toHaveValue('168')
    expect(screen.queryByRole('region', { name: 'Unsaved changes' })).not.toBeInTheDocument()
    expect(screen.getByRole('heading', { level: 1 })).toHaveFocus()
  })

  it('blocks both saves while a value is invalid and shows the reason under the field', async () => {
    renderWith(<GeneralPage />)
    await screen.findByLabelText('Log level')
    type('Time between checks (seconds)', '0')
    expect(screen.getByLabelText('Time between checks (seconds)')).toHaveAccessibleDescription('Must be greater than 0.')
    expect(screen.getByLabelText('Time between checks (seconds)')).toBeInvalid()
    expect(bar()).toEqual(['1 setting needs fixing before saving.'])
    for (const name of ['Save', 'Save and restart']) {
      expect(barButton(name)).toHaveAttribute('aria-disabled', 'true')
      fireEvent.click(barButton(name))
    }
    expect(puts).toEqual([])
  })

  it('asks before a link loses the changes', async () => {
    renderWith(<><a href="/elsewhere">Sessions</a><GeneralPage /></>)
    await screen.findByLabelText('Log level')
    type('Approval deadline (hours)', '48')
    type('Log level', 'DEBUG')
    screen.getByLabelText('Log level').focus()
    fireEvent.click(screen.getByRole('link', { name: 'Sessions' }))
    const question = await screen.findByRole('alertdialog', { name: 'Leave without saving?' })
    expect(question).toHaveAccessibleDescription('Your 2 changes on this page are not saved.')
    expect(within(question).getByRole('button', { name: 'Stay' })).toHaveFocus()
    fireEvent.click(within(question).getByRole('button', { name: 'Stay' }))
    await waitFor(() => expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument())
    expect(screen.getByLabelText('Approval deadline (hours)')).toHaveValue('48')
    await waitFor(() => expect(screen.getByLabelText('Log level')).toHaveFocus())
  })

  it.each(['went away with its menu', 'has no focus, as in Safari'])('moves the focus to the title when the link that asked %s', async why => {
    renderWith(<GeneralPage />)
    await screen.findByLabelText('Log level')
    type('Log level', 'DEBUG')
    const link = document.body.appendChild(Object.assign(document.createElement('a'), { href: '/elsewhere' }))
    if (why.startsWith('went')) link.focus()
    fireEvent.click(link)
    const question = await screen.findByRole('alertdialog')
    link.remove()
    fireEvent.click(within(question).getByRole('button', { name: 'Stay' }))
    await waitFor(() => expect(screen.getByRole('heading', { level: 1, name: 'General' })).toHaveFocus())
  })

  it('shows the backend field errors from a refused save', async () => {
    server.use(http.put(getApiUrl('settings'), () => HttpResponse.json({
      detail: 'Some settings are invalid.',
      code: 'invalid_settings',
      errors: [{ field: 'backend.log_level', code: 'value_error', message: 'Not accepted here.' }],
    }, { status: 422 })))
    renderWith(<GeneralPage />)
    fireEvent.change(await screen.findByLabelText('Log level'), { target: { value: 'DEBUG' } })
    save()
    expect(await screen.findByText('Not accepted here.')).toBeInTheDocument()
    expect(bar()).toEqual(['1 setting needs fixing before saving.'])
  })

  it('explains a conflict and loads the new values on request', async () => {
    server.use(http.put(getApiUrl('settings'), () => HttpResponse.json({
      detail: 'config.json changed since it was read; reload and retry.',
      code: 'revision_conflict',
    }, { status: 409 })))
    renderWith(<GeneralPage />)
    fireEvent.change(await screen.findByLabelText('Log level'), { target: { value: 'DEBUG' } })
    save()
    const alert = await screen.findByRole('alert')
    expect(alert).toHaveTextContent('config.json changed since you opened this page')
    view = settingsView({ revision: 'rev-9' })
    fireEvent.click(within(alert).getByRole('button', { name: 'Load new values' }))
    await waitFor(() => expect(screen.queryByRole('alert')).not.toBeInTheDocument())
    expect(screen.getByLabelText('Log level')).toHaveValue('INFO')
  })

  it('saves against the revision the edits started from, so a newer file is not overwritten', async () => {
    const { queryClient } = renderWith(<GeneralPage />)
    fireEvent.change(await screen.findByLabelText('Log level'), { target: { value: 'DEBUG' } })
    // Another tab saves, and a focus refetch brings in its revision.
    view = settingsView({ revision: 'rev-5' })
    await queryClient.refetchQueries({ queryKey: ['settings', 'instance'] })
    await waitFor(() => expect(queryClient.getQueryData<SettingsView>(['settings', 'instance'])?.revision).toBe('rev-5'))
    save()
    await waitFor(() => expect(puts).toEqual([{ revision: 'rev-1', values: { 'backend.log_level': 'DEBUG' } }]))
  })

  it('clears the conflict notice after a later save succeeds', async () => {
    let refuse = true
    server.use(http.put(getApiUrl('settings'), () => (refuse
      ? HttpResponse.json({ detail: 'Changed.', code: 'revision_conflict' }, { status: 409 })
      : HttpResponse.json({ changed: ['backend.log_level'], restart_required: false, settings: view }))))
    renderWith(<GeneralPage />)
    fireEvent.change(await screen.findByLabelText('Log level'), { target: { value: 'DEBUG' } })
    save()
    expect(await screen.findByRole('alert')).toHaveTextContent('config.json changed since you opened this page')
    refuse = false
    save()
    await waitFor(() => expect(screen.queryByRole('alert')).not.toBeInTheDocument())
  })

  it('reloads the view when the save finds config.json invalid', async () => {
    server.use(http.put(getApiUrl('settings'), () => {
      view = settingsView({ config_error: 'backend.log_level: bad value.' })
      return HttpResponse.json({ detail: 'config.json is invalid.', code: 'config_invalid' }, { status: 409 })
    }))
    renderWith(<GeneralPage />)
    fireEvent.change(await screen.findByLabelText('Log level'), { target: { value: 'DEBUG' } })
    save()
    expect(await screen.findByText(/config.json has an error/)).toBeInTheDocument()
    expect(screen.getByLabelText('Log level')).toHaveAttribute('aria-disabled', 'true')
    expect(screen.getByLabelText('Approval deadline (hours)')).toBeDisabled()
  })

  it('shows refused-save errors that belong to no field on the page', async () => {
    const error = vi.spyOn(toast, 'error')
    server.use(http.put(getApiUrl('settings'), () => HttpResponse.json({
      detail: 'Some settings are invalid.',
      code: 'invalid_settings',
      errors: [
        { field: 'backend.log_level', code: 'value_error', message: 'Not accepted here.' },
        { field: null, code: 'unknown_field', message: 'backend.retired is not a setting.' },
      ],
    }, { status: 422 })))
    renderWith(<GeneralPage />)
    fireEvent.change(await screen.findByLabelText('Log level'), { target: { value: 'DEBUG' } })
    save()
    expect(await screen.findByText('Not accepted here.')).toBeInTheDocument()
    expect(error).toHaveBeenCalledWith('backend.retired is not a setting.')
  })

  it('starts a new edit from the current revision once earlier edits were undone', async () => {
    const { queryClient } = renderWith(<GeneralPage />)
    const level = await screen.findByLabelText('Log level')
    fireEvent.change(level, { target: { value: 'DEBUG' } })
    fireEvent.change(level, { target: { value: 'INFO' } })
    expect(screen.queryByRole('region', { name: 'Unsaved changes' })).not.toBeInTheDocument()
    view = settingsView({ revision: 'rev-5' })
    await queryClient.refetchQueries({ queryKey: ['settings', 'instance'] })
    await waitFor(() => expect(queryClient.getQueryData<SettingsView>(['settings', 'instance'])?.revision).toBe('rev-5'))
    fireEvent.change(level, { target: { value: 'WARNING' } })
    save()
    await waitFor(() => expect(puts).toEqual([{ revision: 'rev-5', values: { 'backend.log_level': 'WARNING' } }]))
  })

  it('keeps the edits and the conflict notice when the new values cannot be loaded', async () => {
    server.use(http.put(getApiUrl('settings'), () => HttpResponse.json({ detail: 'Changed.', code: 'revision_conflict' }, { status: 409 })))
    renderWith(<GeneralPage />)
    fireEvent.change(await screen.findByLabelText('Log level'), { target: { value: 'DEBUG' } })
    save()
    const alert = await screen.findByRole('alert')
    server.use(http.get(getApiUrl('settings'), () => HttpResponse.json({ detail: 'Down.', code: 'settings_unavailable' }, { status: 503 })))
    fireEvent.click(within(alert).getByRole('button', { name: 'Load new values' }))
    await waitFor(() => expect(within(alert).getByRole('button', { name: 'Load new values' })).toBeEnabled())
    expect(screen.getByRole('alert')).toHaveTextContent('config.json changed since you opened this page')
    expect(screen.getByLabelText('Log level')).toHaveValue('DEBUG')
  })

  it('keeps Advanced open while one of its fields has an unsaved change', async () => {
    renderWith(<GeneralPage />)
    const advanced = await screen.findByRole('button', { name: 'Advanced' })
    fireEvent.click(advanced)
    type('Model call attempts', '3')
    fireEvent.click(advanced)
    expect(advanced).toHaveAttribute('aria-expanded', 'true')
    expect(advanced).toHaveAttribute('aria-disabled', 'true')
  })

  it('opens Advanced when a refused save names one of its fields', async () => {
    server.use(http.put(getApiUrl('settings'), () => HttpResponse.json({
      detail: 'Some settings are invalid.', code: 'invalid_settings',
      errors: [{ field: 'backend.llm_gateway_max_attempts', code: 'value_error', message: 'Too many.' }],
    }, { status: 422 })))
    renderWith(<GeneralPage />)
    await screen.findByLabelText('Log level')
    type('Log level', 'DEBUG')
    save()
    expect(await screen.findByLabelText('Model call attempts')).toHaveAccessibleDescription('Too many.')
  })

  it('shows a stored null as None and returns it to the default', async () => {
    view = settingsView({}, FIELDS.map(f => f.key === 'backend.approval_deadline_hours' ? { ...f, value: null, source: 'config' } : f))
    renderWith(<GeneralPage />)
    const deadline = await screen.findByLabelText('Approval deadline (hours)')
    expect(deadline).toHaveValue('')
    expect(deadline).toHaveAttribute('placeholder', 'None')
    fireEvent.click(screen.getByRole('button', { name: 'Reset Approval deadline (hours)' }))
    expect(deadline).toHaveValue('168')
    expect(bar()).toEqual(['Approval deadline (hours): none → 168'])
    save()
    await waitFor(() => expect(puts).toEqual([{ revision: 'rev-1', values: { 'backend.approval_deadline_hours': null } }]))
  })

  it('shows the default in a field emptied of it, not None', async () => {
    renderWith(<GeneralPage />)
    const deadline = await screen.findByLabelText('Approval deadline (hours)')
    expect(deadline).toHaveValue('168')
    fireEvent.change(deadline, { target: { value: '' } })
    expect(deadline).toHaveAttribute('placeholder', '168')
  })

  it('tells people who are not admins why the page is empty', async () => {
    server.use(http.get(getApiUrl('settings'), () => HttpResponse.json(
      { detail: 'Only administrators can change settings.', code: 'forbidden' }, { status: 403 },
    )))
    renderWith(<GeneralPage />)
    expect(await screen.findByText('Only an admin can view and change these settings.')).toBeInTheDocument()
  })

  it('reports an invalid config.json and does not offer to save', async () => {
    view = settingsView({ config_error: 'backend.log_level: Input should be DEBUG, INFO, WARNING, ERROR or CRITICAL.' })
    renderWith(<GeneralPage />)
    expect(await screen.findByText(/config.json has an error/)).toBeInTheDocument()
    expect(screen.getByLabelText('Log level')).toHaveAttribute('aria-disabled', 'true')
    expect(screen.getByLabelText('Approval deadline (hours)')).toBeDisabled()
  })
})
