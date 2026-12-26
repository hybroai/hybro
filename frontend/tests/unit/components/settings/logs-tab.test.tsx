import { useSyncExternalStore } from 'react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { LogsTab } from '@/components/settings/logs-tab'
import { readLog, type LogEntry } from '@/lib/api/diagnostics'
import { logEntry } from '../../../fixtures/log-entry'

const mocks = vi.hoisted(() => ({ writeText: vi.fn(), success: vi.fn(), error: vi.fn() }))
vi.mock('sonner', () => ({ toast: { success: mocks.success, error: mocks.error } }))
vi.mock('@/lib/api/diagnostics', async importOriginal => ({ ...(await importOriginal<typeof import('@/lib/api/diagnostics')>()), readLog: vi.fn() }))
vi.mock('@/lib/auth', () => ({ useUser: () => ({ user: { id: 'owner' } }) }))
vi.mock('@/hooks/useNetworks', () => ({ useNetworks: () => ({ directory: [{ id: 'agent-docs', name: 'Docs Agent' }] }) }))
vi.mock('@/hooks/useSessions', () => ({ useSessions: () => ({ data: { sessions: [{ session_id: 'session-1', title: 'Release checkout' }] } }) }))
// Next keeps this in step with the browser's own history calls.
vi.mock('next/navigation', () => ({
  useSearchParams: () => new URLSearchParams(useSyncExternalStore(
    changed => {
      const timer = setInterval(changed, 5)
      return () => clearInterval(timer)
    },
    () => window.location.search,
  )),
}))

const read = vi.mocked(readLog)
const page = (entries: LogEntry[], before: string | null = null) => ({ entries, before })
const DOCS = logEntry(990, { level: 'warning', event: 'agent_deactivated', fields: { agent_id: 'agent-docs', trigger: 'health_check' }, trace_id: 'trace-7' })
const WORK = logEntry(995, { event: 'step_call_ended', fields: { session_id: 'session-1', state: 'done', code: null, duration_ms: 22014 } })
const OTHER = logEntry(980, { level: 'error', event: 'index_creation_failed', fields: { session_id: '0f9c2b7a-1111-2222-3333-444455556666', nested: { tries: [1, 2] } } })

const open = () => render(
  <QueryClientProvider client={new QueryClient()}><LogsTab /></QueryClientProvider>,
)
const rows = async () => {
  await screen.findAllByRole('button', { name: /./ })
  return within(await screen.findByRole('table', { name: 'Log' })).getAllByRole('row').slice(1)
}
const cells = (row: HTMLElement) => within(row).getAllByRole('cell').map(cell => cell.textContent)

beforeEach(() => {
  vi.resetAllMocks()
  vi.useFakeTimers({ now: new Date('2026-12-26T12:00:00Z'), toFake: ['Date'] })
  window.history.replaceState(null, '', '/settings/system?tab=logs')
  Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText: mocks.writeText } })
  read.mockResolvedValue(page([WORK, DOCS, OTHER]))
})
afterEach(() => {
  cleanup()
  vi.useRealTimers()
})

describe('LogsTab', () => {
  it('names each entry in plain words, with its session or agent', async () => {
    open()
    const [work, docs, other] = await rows()
    expect(cells(work).slice(1)).toEqual(['Info', 'Agent finished its workRelease checkout', 'Release checkout'])
    expect(cells(docs).slice(1)).toEqual(['Warning', 'Agent went offlineDocs Agent', 'Docs Agent'])
    // A session that is not loaded shows the start of its id, without a read for each row.
    expect(cells(other).slice(1)).toEqual(['Error', 'Index creation failed0f9c2b7a', '0f9c2b7a'])
    expect(screen.getByText('Newest first. When the log is full, Hybro drops the oldest entries.')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Load older entries' })).not.toBeInTheDocument()
  })

  it('filters by level and time, and keeps both in the address', async () => {
    open()
    await rows()
    fireEvent.change(screen.getByLabelText('Level'), { target: { value: 'warning' } })
    await waitFor(() => expect(read).toHaveBeenLastCalledWith({ level: 'warning' }, expect.anything()))
    fireEvent.change(screen.getByLabelText('Time'), { target: { value: '1h' } })
    await waitFor(() => expect(read).toHaveBeenLastCalledWith({ level: 'warning', since: '2026-12-26T11:00:00.000Z' }, expect.anything()))
    expect(window.location.search).toBe('?tab=logs&level=warning&time=1h')

    fireEvent.click(screen.getByRole('button', { name: 'Clear' }))
    await waitFor(() => expect(window.location.search).toBe('?tab=logs'))
    await waitFor(() => expect(screen.queryByRole('button', { name: 'Clear' })).not.toBeInTheDocument())
  })

  it('reads the filters from the address, and ignores values it does not know', async () => {
    window.history.replaceState(null, '', '/settings/system?tab=logs&level=error&time=forever')
    open()
    await rows()
    expect(read).toHaveBeenCalledWith({ level: 'error' }, expect.anything())
    expect(screen.getByLabelText('Level')).toHaveValue('error')
    expect(screen.getByLabelText('Time')).toHaveValue('')
  })

  it('loads older entries with the same start of the time range, and says how many', async () => {
    window.history.replaceState(null, '', '/settings/system?tab=logs&time=24h')
    read.mockResolvedValueOnce(page([WORK, DOCS], '990')).mockResolvedValueOnce(page([OTHER]))
    open()
    await rows()
    vi.setSystemTime(new Date('2026-12-26T13:00:00Z'))
    fireEvent.click(screen.getByRole('button', { name: 'Load older entries' }))
    await waitFor(async () => expect(await rows()).toHaveLength(3))
    expect(read).toHaveBeenLastCalledWith({ since: '2026-12-25T12:00:00.000Z', before: '990' }, expect.anything())
    expect(screen.getByRole('status')).toHaveTextContent('1 older entry loaded')
    // The button is gone, so the focus goes to the line below it.
    expect(screen.getByText(/^Newest first/)).toHaveFocus()
    expect(screen.queryByRole('button', { name: 'Load older entries' })).not.toBeInTheDocument()
  })

  it('leaves the focus with someone who went on while older entries load', async () => {
    let release = () => {}
    read.mockResolvedValueOnce(page([WORK], '995')).mockReturnValueOnce(new Promise(resolve => { release = () => resolve(page([OTHER])) }))
    open()
    await rows()
    fireEvent.click(screen.getByRole('button', { name: 'Load older entries' }))
    screen.getByLabelText('Level').focus()
    release()
    await waitFor(() => expect(screen.getByRole('status')).toHaveTextContent('1 older entry loaded'))
    expect(screen.getByLabelText('Level')).toHaveFocus()
  })

  it('leaves the focus alone when the filter changes while older entries load', async () => {
    let release = () => {}
    read.mockResolvedValueOnce(page([WORK], '995')).mockReturnValueOnce(new Promise(resolve => { release = () => resolve(page([OTHER])) })).mockResolvedValue(page([DOCS], '990'))
    open()
    await rows()
    fireEvent.click(screen.getByRole('button', { name: 'Load older entries' }))
    const level = screen.getByLabelText('Level')
    level.focus()
    fireEvent.change(level, { target: { value: 'warning' } })
    release()
    await screen.findByText('Agent went offline')
    expect(level).toHaveFocus()
    expect(screen.getByRole('status')).toBeEmptyDOMElement()
  })

  it('keeps the loaded entries when older ones fail', async () => {
    read.mockResolvedValueOnce(page([WORK], '995')).mockRejectedValueOnce(new Error('down'))
    open()
    await rows()
    fireEvent.click(screen.getByRole('button', { name: 'Load older entries' }))
    expect(await screen.findByRole('alert')).toHaveTextContent("Older entries couldn't load. Try again.")
    expect(await rows()).toHaveLength(1)
    expect(screen.getByRole('button', { name: 'Load older entries' })).not.toHaveAttribute('aria-disabled', 'true')
  })

  it('says when the log could not load, and tries again', async () => {
    read.mockRejectedValueOnce(new Error('down'))
    open()
    expect(await screen.findByRole('alert')).toHaveTextContent("The log couldn't load.")
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }))
    expect(await rows()).toHaveLength(3)
    expect(screen.getByLabelText('Level')).toHaveFocus()
  })

  it('says when reading again failed, and keeps the old entries', async () => {
    open()
    await rows()
    read.mockRejectedValueOnce(new Error('down'))
    window.dispatchEvent(new Event('visibilitychange'))
    expect(await screen.findByRole('alert')).toHaveTextContent("The log couldn't load.")
    expect(await rows()).toHaveLength(3)
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }))
    await waitFor(() => expect(screen.queryByRole('alert')).not.toBeInTheDocument())
  })

  it('tells an empty log from filters that match nothing', async () => {
    read.mockResolvedValue(page([]))
    open()
    expect(await screen.findByText('Nothing yet.')).toBeInTheDocument()
    fireEvent.change(screen.getByLabelText('Level'), { target: { value: 'error' } })
    expect(await screen.findByText('No entries match.')).toBeInTheDocument()
    fireEvent.click(screen.getAllByRole('button', { name: 'Clear' }).at(-1)!)
    expect(await screen.findByText('Nothing yet.')).toBeInTheDocument()
  })

  it('opens an entry with every field, copies it, and leads to its agent', async () => {
    open()
    const [, docs] = await rows()
    fireEvent.click(within(docs).getByRole('button'))
    const window_ = await screen.findByRole('dialog', { name: 'Agent went offline' })
    const shown = [...window_.querySelectorAll('dt')].map(term => [term.textContent, term.nextSibling?.textContent])
    expect(shown).toEqual([
      ['Time', expect.stringMatching(/^Dec 26, /)], ['Level', 'Warning'], ['Agent', 'Docs Agent'], ['Event', 'agent_deactivated'],
      ['agent_id', 'agent-docs'], ['trigger', 'health_check'], ['Trace ID', 'trace-7'],
    ])
    expect(within(window_).getByRole('link', { name: 'Open agent' })).toHaveAttribute('href', '/network/agents/agent-docs')
    fireEvent.click(within(window_).getByRole('button', { name: 'Copy' }))
    expect(mocks.writeText).toHaveBeenCalledWith(shown.map(([label, value]) => `${label}: ${value}`).join('\n'))

    fireEvent.click(within(window_).getByRole('button', { name: 'Close' }))
    await waitFor(() => expect(within(docs).getByRole('button')).toHaveFocus())
  })

  it('leads to the session, and shows empty and nested values as text', async () => {
    open()
    const [work, , other] = await rows()
    fireEvent.click(within(work).getByRole('button'))
    let shown = await screen.findByRole('dialog', { name: 'Agent finished its work' })
    expect(within(shown).getByText('code').nextSibling).toHaveTextContent('none')
    expect(within(shown).getByRole('link', { name: 'Open session' })).toHaveAttribute('href', '/sessions/session-1')
    fireEvent.click(within(shown).getByRole('button', { name: 'Close' }))
    fireEvent.click(within(other).getByRole('button'))
    shown = await screen.findByRole('dialog', { name: 'Index creation failed' })
    expect(within(shown).getByText('nested').nextSibling).toHaveTextContent('{"tries":[1,2]}')
  })
})
