import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { delay, HttpResponse } from 'msw'
import { focusManager, onlineManager, QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { iconBeside } from '../../utils/own-icon'
import userEvent from '@testing-library/user-event'
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { stubFetchWithoutSignal } from '../../utils/fetch-without-signal'
import { rule, serveRules } from '../../utils/serve-rules'
import type { RuleView } from '@/lib/api/rules'

const data = vi.hoisted(() => ({ directory: {} as Record<string, unknown>, usage: {} as Record<string, unknown> }))
// The address, as the router keeps it.
const address = vi.hoisted(() => {
  const listeners = new Set<() => void>()
  return {
    query: '',
    go(url: string) { address.query = url.split('?')[1] ?? ''; listeners.forEach(listener => listener()) },
    subscribe(listener: () => void) { listeners.add(listener); return () => { listeners.delete(listener) } },
  }
})
vi.mock('next/navigation', async () => {
  const { useSyncExternalStore, useMemo } = await import('react')
  return {
    useSearchParams: () => {
      const query = useSyncExternalStore(address.subscribe, () => address.query)
      return useMemo(() => new URLSearchParams(query), [query])
    },
    usePathname: () => '/permissions',
    useRouter: () => ({ replace: address.go }),
  }
})
vi.mock('@/hooks/useDirectory', () => ({ useDirectory: () => data.directory }))
vi.mock('@/hooks/useSessionUsage', () => ({ useSessionUsage: () => data.usage }))
vi.mock('sonner', () => ({ toast: Object.assign(vi.fn(), { success: vi.fn(), error: vi.fn() }) }))

import { toast } from 'sonner'
import { RulesPage } from '@/components/rules/rules-page'

const CHANGED = 'Your permissions were changed somewhere else. Look at them again before you change one.'
const UNFINISHED = 'Hybro could not finish this. The list shows what is stored now.'
const ECHO = rule('echo', 'e', 'deny')
const BILLING = rule('billing', 'b', 'ask', false)
const REST = rule('rest', null, 'allow')
const AGENTS = [{ id: 'e', name: 'Echo Agent' }, { id: 'd', name: 'Deploy Agent' }, { id: 'b', name: 'Billing Agent', icon: 'https://icons.example/own.png' }]
const used = (rule_id: string, asked = 0, waiting = 0, refused = 0, denied = 0) => ({ rule_id, asked, waiting, refused, denied })

const refreshAgents = vi.fn(async () => {})
const refetchUsage = vi.fn()
let client: QueryClient
let state: ReturnType<typeof serveRules>

function open(rules: RuleView[] = [ECHO, BILLING, REST], query = '') {
  address.query = query
  state = serveRules(rules)
  return render(<QueryClientProvider client={client}><RulesPage /></QueryClientProvider>)
}
beforeEach(() => {
  // The app's own defaults.
  client = new QueryClient({ defaultOptions: { queries: { staleTime: 30_000, refetchOnWindowFocus: false } } })
  data.directory = { directory: AGENTS, agentsLoading: false, agentsError: null, refreshAgents }
  data.usage = { data: { rules: [used('echo', 0, 0, 0, 1)] }, isError: false, refetch: refetchUsage }
  stubFetchWithoutSignal()
})
afterEach(() => {
  cleanup()
  client.clear()
  focusManager.setFocused(undefined)
  vi.useRealTimers()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
  vi.clearAllMocks()
})

const cells = (row: HTMLElement) => within(row).getAllByRole('cell')
const rows = () => within(screen.getByRole('table', { name: 'Permissions' })).getAllByRole('row').slice(1)
/** Each line: the name, then what stands under "Hybro should" and "On". */
const lines = () => rows().map(row => {
  const [name, answer, ...others] = cells(row)
  const select = within(answer).queryByRole<HTMLSelectElement>('combobox')
  const toggle = within(row).queryByRole('switch')
  return [name.querySelector('[title]')?.textContent ?? '', select ? select.selectedOptions[0].text : answer.textContent,
    `${toggle ? toggle.getAttribute('aria-checked') === 'true' ? 'on' : 'off' : '-'} ${others.at(-2)!.textContent}`.trim()].join(' | ')
})
const loaded = () => screen.findByRole('combobox', { name: 'Answer for every other agent' })
const answerOf = (who: string) => screen.getByRole<HTMLSelectElement>('combobox', { name: `Answer for ${who}` })
const switchOf = (who: string) => screen.getByRole('switch', { name: `Permission for ${who}` })
const deleteOf = (who: string) => screen.getByRole('button', { name: `Delete the permission for ${who}` })
const addButton = () => screen.getByRole('button', { name: 'Add permission' })
const title = () => screen.getByRole('heading', { level: 1, name: 'Permissions' })
const requests = () => state.writes.map(({ request }) => request)
const focusWindow = () => act(async () => { focusManager.setFocused(false); focusManager.setFocused(true) })
/** Holds the requests that `which` names until the returned function runs. */
function hold(which: (request: string) => boolean) {
  let release = () => {}
  const until = new Promise<void>(resolve => { release = resolve })
  state.before = async request => { if (which(request)) await until }
  return release
}
const fail = (which: (request: string) => boolean, status = 500) => { state.before = request => which(request) ? HttpResponse.json({}, { status }) : undefined }

describe('the list', () => {
  it('shows the icon of an agent', async () => {
    open()
    await screen.findByText('Billing Agent')
    expect(iconBeside('Billing Agent')).toBe('https://icons.example/own.png')
    expect(iconBeside('Echo Agent')).toBeUndefined()
  })

  it('has one line for each agent, by name, and every other agent last', async () => {
    open([REST, ECHO, BILLING].reverse())
    await loaded()
    expect(screen.getByText('What Hybro does when a client sends a message to an agent.')).toBeInTheDocument()
    expect(screen.getByText('A change applies to new messages only. Messages that already wait for you stay as they are.')).toBeInTheDocument()
    expect(screen.getAllByRole('columnheader').map(head => head.textContent)).toEqual(['When a message goes to', 'Hybro should', 'Last 30 days', 'On', 'Delete'])
    expect(lines()).toEqual([
      'Billing Agent | Ask me first | off Off, so Allow applies',
      'Echo Agent | Deny | on',
      'Every other agent | Allow | - Always on',
    ])
    expect(within(answerOf('Echo Agent')).getAllByRole('option').map(option => option.textContent)).toEqual(['Ask me first', 'Deny', 'Allow'])
    expect(screen.queryByText(/order|position/i)).toBeNull()
  })

  it('shows "Allow" for every other agent when nothing is stored', async () => {
    open([])
    await loaded()
    expect(lines()).toEqual(['Every other agent | Allow | - Always on'])
    expect(screen.queryByRole('button', { name: /^Delete/ })).toBeNull()
  })

  it('shows what really applies, and lets a spare rule only be deleted', async () => {
    open([rule('old', 'e', 'allow', false), ECHO, rule('x', null, 'deny', false), rule('y', null, 'ask'), rule('n1', 'b', 'ask', false), rule('n2', 'b', 'deny', false)])
    await loaded()
    expect(lines()).toEqual([
      'Billing Agent | Ask me first | off Off, so Ask me first applies',
      'Billing Agent | Deny | off Off, so Ask me first applies',
      'Echo Agent | Deny | on',
      'Echo Agent | Allow | - Off, so Deny applies',
      'Every other agent | Deny | - Off, so Ask me first applies',
      'Every other agent | Ask me first | - Always on',
    ])
    expect(screen.queryByText(/never/)).toBeNull()
    expect(addButton()).toBeEnabled()
    await userEvent.click(within(rows()[3]).getByRole('button', { name: 'Delete the permission for Echo Agent' }))
    expect(screen.getByRole('alertdialog')).toHaveTextContent('This permission is off, so nothing changes.')
    await userEvent.click(within(screen.getByRole('alertdialog')).getByRole('button', { name: 'Delete' }))
    await waitFor(() => expect(requests()).toEqual(['DELETE old']))
  })

  it('shows the figures of a rule, as a link to its sessions', async () => {
    data.usage = { data: { rules: [used('echo', 3, 2, 1, 1), used('rest', 4)] }, isError: false, refetch: refetchUsage }
    const allow = rule('deploy', 'd', 'allow')
    const { unmount } = open([ECHO, BILLING, allow, rule('rest', null, 'ask')])
    await loaded()
    const figure = (row: number) => cells(rows()[row])[2]
    expect(figure(0)).toHaveTextContent('None')
    // What a rule let through is not counted.
    expect(figure(1)).toBeEmptyDOMElement()
    expect(within(figure(2)).getByRole('link', { name: 'Echo Agent, 3 asked, 2 waiting, 1 rejected, 1 denied. Open the sessions' })).toHaveAttribute('href', '/sessions?rule=echo&updated=30d')
    expect(figure(3)).toHaveTextContent('4 asked')
    unmount()

    data.usage = { data: { rules: [] }, isError: false, refetch: refetchUsage }
    for (const [answer, text] of [['ask', 'None'], ['deny', 'None'], ['allow', '']] as const) {
      const every = open([rule('rest', null, answer)])
      await loaded()
      expect(figure(0).textContent).toBe(text)
      every.unmount()
      client.clear()
    }

    data.usage = { data: undefined, isError: false, refetch: refetchUsage }
    const loading = open()
    await loaded()
    expect(screen.queryByText('None')).toBeNull()
    loading.unmount()

    data.usage = { data: undefined, isError: true, refetch: refetchUsage }
    open()
    await loaded()
    expect(screen.queryByRole('columnheader', { name: 'Last 30 days' })).toBeNull()
    expect(screen.getByText("The figures couldn't load.")).toBeInTheDocument()
    expect(screen.queryByText(/^None/)).toBeNull()
    await userEvent.click(screen.getByRole('button', { name: 'Retry' }))
    expect(refetchUsage).toHaveBeenCalled()
  })

  it('reads the agents once more before one reads as removed', async () => {
    let arrive = () => {}
    refreshAgents.mockImplementationOnce(() => new Promise(resolve => { arrive = resolve }))
    open([rule('gone', 'agent_gone', 'deny'), REST])
    await loaded()
    expect(screen.getByRole('status', { name: 'Loading the name' })).toBeInTheDocument()
    expect(screen.queryByText('Deleted agent')).toBeNull()
    await act(async () => arrive())
    expect(await screen.findByText('Deleted agent')).toBeInTheDocument()
    expect(screen.getByText('agent_gone')).toBeInTheDocument()
    expect(refreshAgents).toHaveBeenCalledTimes(1)
    await userEvent.click(switchOf('the deleted agent agent_gone'))
    await waitFor(() => expect(toast.success).toHaveBeenCalledWith('Messages to the deleted agent agent_gone now go through without asking you.'))
    expect(requests()).toEqual(['PUT gone agent_gone:deny:off'])
  })

  it('shows ids, not "Deleted agent", when the agents could not load', async () => {
    data.directory = { directory: [], agentsLoading: false, agentsError: 'x', refreshAgents }
    open()
    await loaded()
    expect(lines()[0]).toMatch(/^b \|/)
    expect(screen.queryByText('Deleted agent')).toBeNull()
    expect(screen.getByText("Agents couldn't load.")).toBeInTheDocument()
    await userEvent.click(screen.getByRole('button', { name: 'Retry' }))
    expect(refreshAgents).toHaveBeenCalled()
  })
})

describe('a change', () => {
  it('says what applies now', async () => {
    open()
    await loaded()
    await userEvent.selectOptions(answerOf('Echo Agent'), 'Ask me first')
    await waitFor(() => expect(toast.success).toHaveBeenLastCalledWith('Hybro now asks you before each message to Echo Agent.'))
    await userEvent.click(switchOf('Echo Agent'))
    await waitFor(() => expect(toast.success).toHaveBeenLastCalledWith('Messages to Echo Agent now go through without asking you.'))
    expect(lines()[1]).toBe('Echo Agent | Ask me first | off Off, so Allow applies')
    await userEvent.selectOptions(answerOf('every other agent'), 'Deny')
    await waitFor(() => expect(toast.success).toHaveBeenLastCalledWith('Hybro now denies every message to every other agent.'))
    expect(requests()).toEqual(['PUT echo e:ask:on', 'PUT echo e:ask:off', 'PUT rest *:deny:on'])
  })

  it('says that nothing changes when the rule is off and stays off', async () => {
    open([ECHO, BILLING, rule('rest', null, 'deny')])
    await loaded()
    await userEvent.selectOptions(answerOf('Billing Agent'), 'Allow')
    await waitFor(() => expect(toast.success).toHaveBeenLastCalledWith('Permission saved. It is off, so nothing changes.'))
    expect(requests()).toEqual(['PUT billing b:allow:off'])
    await userEvent.click(switchOf('Billing Agent'))
    await waitFor(() => expect(toast.success).toHaveBeenLastCalledWith('Messages to Billing Agent now go through without asking you.'))
  })

  it('shows nothing before it is stored, takes one at a time, and keeps the focus', async () => {
    open()
    await loaded()
    const release = hold(request => request.startsWith('PUT'))
    await userEvent.click(switchOf('Echo Agent'))
    await waitFor(() => expect(switchOf('Echo Agent')).toHaveAttribute('aria-disabled', 'true'))
    expect(switchOf('Echo Agent')).toBeChecked()
    expect(switchOf('Echo Agent')).toHaveFocus()
    await userEvent.click(switchOf('Billing Agent'))
    fireEvent.change(answerOf('Echo Agent'), { target: { value: 'allow' } })
    expect(fireEvent.mouseDown(answerOf('Echo Agent'))).toBe(false)
    expect(fireEvent.keyDown(answerOf('Echo Agent'), { key: 'ArrowDown' })).toBe(false)
    expect(fireEvent.keyDown(answerOf('Echo Agent'), { key: 'Tab' })).toBe(true)
    await userEvent.click(deleteOf('Echo Agent'))
    await userEvent.click(addButton())
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(screen.queryByRole('alertdialog')).toBeNull()
    switchOf('Echo Agent').focus()
    release()
    await waitFor(() => expect(switchOf('Echo Agent')).not.toBeChecked())
    expect(switchOf('Echo Agent')).toHaveFocus()
    expect(requests()).toEqual(['PUT echo e:deny:off'])
  })

  it('stays locked when the page is left and opened again', async () => {
    const { unmount } = open()
    await loaded()
    const release = hold(request => request.startsWith('PUT'))
    await userEvent.click(switchOf('Echo Agent'))
    unmount()
    render(<QueryClientProvider client={client}><RulesPage /></QueryClientProvider>)
    await loaded()
    expect(switchOf('Billing Agent')).toHaveAttribute('aria-disabled', 'true')
    await userEvent.click(switchOf('Billing Agent'))
    release()
    await waitFor(() => expect(switchOf('Echo Agent')).not.toBeChecked())
    await waitFor(() => expect(switchOf('Billing Agent')).not.toHaveAttribute('aria-disabled'))
    expect(requests()).toEqual(['PUT echo e:deny:off'])
  })

  it('sends nothing for a list that changed in another tab, and shows that one', async () => {
    open()
    await loaded()
    state.rules = [{ ...ECHO, enabled: false }, BILLING, REST]
    await userEvent.selectOptions(answerOf('Echo Agent'), 'Allow')
    expect(await screen.findByRole('alert')).toHaveTextContent(CHANGED)
    expect(requests()).toEqual([])
    expect(lines()[1]).toBe('Echo Agent | Deny | off Off, so Allow applies')
    // The next one goes from what is shown now.
    await userEvent.click(switchOf('Echo Agent'))
    await waitFor(() => expect(requests()).toEqual(['PUT echo e:deny:on']))
    await waitFor(() => expect(screen.queryByRole('alert')).toBeNull())
  })

  it.each([[503, 'Permissions are unavailable right now. Try again.'], [500, UNFINISHED], [404, CHANGED]])('says why it failed with a %i, and shows what is stored', async (status, text) => {
    open()
    await loaded()
    fail(request => request.startsWith('PUT'), status)
    await userEvent.click(switchOf('Echo Agent'))
    expect(await screen.findByRole('alert')).toHaveTextContent(text)
    expect(switchOf('Echo Agent')).toBeChecked()
    expect(toast.success).not.toHaveBeenCalled()
    // The line is enough while the page stands. It goes with the next step.
    expect(toast.error).not.toHaveBeenCalled()
    await userEvent.click(deleteOf('Echo Agent'))
    expect(screen.queryByText(text)).toBeNull()
  })

  it('never lets an older read bring back the list from before it', async () => {
    open()
    await loaded()
    let reads = 0
    state.before = async request => {
      if (request !== 'GET' || ++reads !== 1) return
      const old = state.rules
      await delay(300)
      return HttpResponse.json({ rules: old })
    }
    await focusWindow()
    await waitFor(() => expect(reads).toBe(1))
    await userEvent.click(switchOf('Echo Agent'))
    await waitFor(() => expect(switchOf('Echo Agent')).not.toBeChecked())
    await act(() => delay(400))
    expect(switchOf('Echo Agent')).not.toBeChecked()
  })

  it('takes one of two changes made at the same moment', async () => {
    open()
    await loaded()
    act(() => {
      fireEvent.click(switchOf('Echo Agent'))
      fireEvent.click(switchOf('Billing Agent'))
    })
    await waitFor(() => expect(switchOf('Echo Agent')).not.toBeChecked())
    expect(requests()).toEqual(['PUT echo e:deny:off'])
  })

  it('drops a read that began in the middle of a change', async () => {
    const { unmount } = open()
    await loaded()
    const release = hold(request => request.startsWith('PUT'))
    await userEvent.click(switchOf('Echo Agent'))
    await waitFor(() => expect(state.reads).toBe(2))
    unmount()
    const write = state.before!
    let reads = 0
    state.before = async request => {
      if (request !== 'GET' || ++reads !== 1) return write(request)
      const old = state.rules
      await delay(300)
      return HttpResponse.json({ rules: old })
    }
    render(<QueryClientProvider client={client}><RulesPage /></QueryClientProvider>)
    await waitFor(() => expect(reads).toBe(1))
    release()
    await waitFor(() => expect(switchOf('Echo Agent')).not.toBeChecked())
    await act(() => delay(400))
    expect(switchOf('Echo Agent')).not.toBeChecked()
  })

  it.each([1, 2])('reads what is stored also when the owner leaves during read %i of the change', async which => {
    const { unmount } = open()
    await loaded()
    // Another tab has changed the rule before the first read, not before the second.
    if (which === 1) state.rules = [{ ...ECHO, answer: 'ask' }, BILLING, REST]
    let reads = 0
    let release = () => {}
    state.before = async request => {
      if (request === 'GET' && ++reads === which) await new Promise<void>(resolve => { release = resolve })
    }
    await userEvent.click(switchOf('Echo Agent'))
    await waitFor(() => expect(reads).toBe(which))
    unmount()
    await act(() => delay(20))
    release()
    if (which === 1) {
      await waitFor(() => expect(toast.error).toHaveBeenCalledWith(CHANGED))
      expect(requests()).toEqual([])
    } else {
      await waitFor(() => expect(toast.success).toHaveBeenCalledWith('Messages to Echo Agent now go through without asking you.'))
      expect(toast.error).not.toHaveBeenCalled()
    }
    expect(client.getQueryData<{ rules: RuleView[] }>(['rules'])?.rules).toEqual(state.rules)
  })

  it('reads before it writes, also when the clock was set back', async () => {
    open()
    await loaded()
    state.rules = [{ ...ECHO, answer: 'ask' }, BILLING, REST]
    vi.spyOn(Date, 'now').mockReturnValue(Date.now() - 60_000)
    await userEvent.click(switchOf('Echo Agent'))
    expect(await screen.findByRole('alert')).toHaveTextContent(CHANGED)
    expect(requests()).toEqual([])
  })

  it('says that the list may be old when it cannot read it afterwards, until a read gets through', async () => {
    open()
    await loaded()
    state.lose = () => true
    let down = false
    state.before = request => {
      if (request.startsWith('PUT')) down = true
      else if (down) return HttpResponse.json({}, { status: 500 })
    }
    await userEvent.click(switchOf('Echo Agent'))
    expect(await screen.findByRole('alert')).toHaveTextContent('These permissions may be out of date.')
    expect(switchOf('Echo Agent')).toBeChecked()
    expect(toast.success).not.toHaveBeenCalled()
    down = false
    await userEvent.click(screen.getByRole('button', { name: 'Retry' }))
    // What came of the change is still said, once the list can be read.
    await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent(UNFINISHED))
    expect(switchOf('Echo Agent')).not.toBeChecked()
    expect(title()).toHaveFocus()
  })

  it('says what came of it when the owner has left the page', async () => {
    const { unmount } = open()
    await loaded()
    for (const [status, expected] of [[503, 'error'], [0, 'success']] as const) {
      let release = () => {}
      const until = new Promise<void>(resolve => { release = resolve })
      state.before = async request => {
        if (!request.startsWith('PUT')) return
        await until
        if (status) return HttpResponse.json({}, { status })
      }
      const page = expected === 'error' ? { unmount } : render(<QueryClientProvider client={client}><RulesPage /></QueryClientProvider>)
      await loaded()
      await userEvent.click(switchOf('Echo Agent'))
      page.unmount()
      release()
      await waitFor(() => expect(toast[expected]).toHaveBeenCalledTimes(1))
    }
    expect(toast.error).toHaveBeenCalledWith('Permissions are unavailable right now. Try again.')
    expect(toast.success).toHaveBeenCalledWith('Messages to Echo Agent now go through without asking you.')
  })

  it('warns every page when the last read fails, also one that was opened in between', async () => {
    const { unmount } = open()
    await loaded()
    let put = () => {}
    let down = false
    state.before = async request => {
      if (request.startsWith('PUT')) await new Promise<void>(resolve => { put = resolve })
      else if (down) return HttpResponse.json({}, { status: 500 })
    }
    await userEvent.click(switchOf('Echo Agent'))
    await waitFor(() => expect(state.reads).toBe(2))
    unmount()
    render(<QueryClientProvider client={client}><RulesPage /></QueryClientProvider>)
    await waitFor(() => expect(state.reads).toBe(3))
    down = true
    put()
    expect(await screen.findByRole('alert')).toHaveTextContent('These permissions may be out of date.')
  })

  it('waits for a second try when its last read failed', async () => {
    open()
    await loaded()
    let reads = 0
    let release = () => {}
    state.before = async request => {
      if (request !== 'GET') return
      if (++reads === 2) return HttpResponse.json({}, { status: 500 })
      if (reads === 3) await new Promise<void>(resolve => { release = resolve })
    }
    await userEvent.click(switchOf('Echo Agent'))
    await waitFor(() => expect(reads).toBe(3))
    await act(() => delay(20))
    // The old list is there, so nothing is said about it yet and nothing can change.
    expect(switchOf('Billing Agent')).toHaveAttribute('aria-disabled', 'true')
    expect(screen.queryByRole('alert')).toBeNull()
    release()
    expect(await screen.findByRole('alert')).toHaveTextContent(UNFINISHED)
    expect(switchOf('Echo Agent')).not.toBeChecked()
  })

  it('leaves no old list for the next page when nobody could read the new one', async () => {
    const { unmount } = open()
    await loaded()
    let put = () => {}
    let down = false
    state.before = async request => {
      if (request.startsWith('PUT')) await new Promise<void>(resolve => { put = resolve })
      else if (down) return HttpResponse.json({}, { status: 500 })
    }
    await userEvent.click(switchOf('Echo Agent'))
    await waitFor(() => expect(state.reads).toBe(2))
    unmount()
    down = true
    put()
    await waitFor(() => expect(toast.error).toHaveBeenCalledWith(UNFINISHED))
    expect(client.getQueryData(['rules'])).toBeUndefined()
  })

  it('is sent at once when the browser reports no network, which holds no read back either', async () => {
    vi.spyOn(onlineManager, 'isOnline').mockReturnValue(false)
    open()
    await loaded()
    await userEvent.click(switchOf('Echo Agent'))
    await waitFor(() => expect(switchOf('Echo Agent')).not.toBeChecked())
    expect(requests()).toEqual(['PUT echo e:deny:off'])
  })

  it('keeps the focus on the answer for every other agent when it is stored for the first time', async () => {
    open([])
    await loaded()
    answerOf('every other agent').focus()
    fireEvent.change(answerOf('every other agent'), { target: { value: 'deny' } })
    await waitFor(() => expect(answerOf('every other agent')).toHaveDisplayValue('Deny'))
    await waitFor(() => expect(answerOf('every other agent')).not.toHaveAttribute('aria-disabled'))
    expect(answerOf('every other agent')).toHaveFocus()
  })

  it('opens the answers with an arrow key, which stores nothing', async () => {
    open()
    await loaded()
    const select = answerOf('Echo Agent')
    const matches = select.matches.bind(select)
    select.matches = selector => selector === ':open' ? false : matches(selector)
    select.showPicker = vi.fn()
    expect(fireEvent.keyDown(select, { key: 'ArrowDown' })).toBe(false)
    expect(select.showPicker).toHaveBeenCalled()
  })
})

describe('deleting a rule', () => {
  it.each([
    [REST, 'Messages to Echo Agent will then go through without asking you.'],
    [rule('rest', null, 'ask'), 'Hybro will then ask you before each message to Echo Agent, as for every other agent.'],
    [rule('rest', null, 'deny'), 'Hybro will then deny every message to Echo Agent, as for every other agent.'],
  ])('asks, and says what comes next', async (rest, text) => {
    open([ECHO, rest])
    await loaded()
    await userEvent.click(deleteOf('Echo Agent'))
    const question = screen.getByRole('alertdialog', { name: 'Delete the permission for Echo Agent?' })
    expect(question).toHaveTextContent(text)
    await userEvent.click(within(question).getByRole('button', { name: 'Cancel' }))
    await waitFor(() => expect(deleteOf('Echo Agent')).toHaveFocus())
    expect(requests()).toEqual([])
  })

  it('deletes it and moves the focus to the title', async () => {
    open()
    await loaded()
    await userEvent.click(deleteOf('Echo Agent'))
    await userEvent.click(screen.getByRole('button', { name: 'Delete' }))
    await waitFor(() => expect(toast.success).toHaveBeenCalledWith('Permission deleted.'))
    await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull())
    expect(lines()).toHaveLength(2)
    await waitFor(() => expect(title()).toHaveFocus())
  })

  it('closes the question after a failure too, and gives the focus back', async () => {
    open()
    await loaded()
    fail(request => request.startsWith('DELETE'))
    await userEvent.click(deleteOf('Echo Agent'))
    await userEvent.click(screen.getByRole('button', { name: 'Delete' }))
    expect(await screen.findByRole('alert')).toHaveTextContent(UNFINISHED)
    expect(screen.queryByRole('alertdialog')).toBeNull()
    await waitFor(() => expect(deleteOf('Echo Agent')).toHaveFocus())
  })

  it('gives the focus to the title when the button is locked by then', async () => {
    open()
    await loaded()
    await userEvent.click(deleteOf('Echo Agent'))
    state.rules = [rule('any', null, 'deny'), ECHO]
    await userEvent.click(screen.getByRole('button', { name: 'Delete' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('A permission never applies. Delete it before you change your permissions.')
    await waitFor(() => expect(title()).toHaveFocus())
  })

  it('sends nothing when the rules changed behind the question', async () => {
    open()
    await loaded()
    await userEvent.click(deleteOf('Echo Agent'))
    state.rules = [{ ...ECHO, answer: 'ask' }, BILLING, rule('rest', null, 'deny')]
    await focusWindow()
    await waitFor(() => expect(client.getQueryData<{ rules: RuleView[] }>(['rules'])?.rules[0].answer).toBe('ask'))
    // The question still says what it said when it was asked.
    expect(screen.getByRole('alertdialog')).toHaveTextContent('will then go through without asking you.')
    await userEvent.click(screen.getByRole('button', { name: 'Delete' }))
    expect(await screen.findByRole('alert')).toHaveTextContent(CHANGED)
    expect(requests()).toEqual([])
  })
})

describe('rules that never apply', () => {
  const NEVER = [rule('any', null, 'deny'), rule('b1', 'b', 'allow'), rule('e1', 'e', 'ask', false), rule('any2', null, 'ask')]

  it('are marked, and lock everything but their removal', async () => {
    open(NEVER, 'add=d')
    await loaded()
    const note = 'Delete them to change your permissions. What Hybro answers stays the same.'
    expect(screen.getByText(`2 permissions never apply. ${note}`)).toBeInTheDocument()
    expect(lines()).toEqual([
      'Billing Agent | Allow | - Never applies, so Deny applies',
      'Echo Agent | Ask me first | off Off, so Deny applies',
      'Every other agent | Ask me first | - Never applies, so Deny applies',
      'Every other agent | Deny | - Always on',
    ])
    expect(within(rows()[0]).queryByRole('button')).toBeNull()
    for (const control of [answerOf('Echo Agent'), switchOf('Echo Agent'), deleteOf('Echo Agent'), answerOf('every other agent'), addButton()]) {
      expect(control).toBeDisabled()
      expect(control).toHaveAccessibleDescription(`2 permissions never apply. ${note}`)
    }
    // The window does not open, not even later.
    expect(screen.queryByRole('dialog')).toBeNull()
    await waitFor(() => expect(address.query).toBe(''))
  })

  it('go after a question, from the bottom, and then the page works', async () => {
    open(NEVER)
    await loaded()
    await userEvent.click(screen.getByRole('button', { name: 'Delete 2 permissions' }))
    const question = screen.getByRole('alertdialog', { name: 'Delete 2 permissions?' })
    expect(within(question).getAllByRole('listitem').map(item => item.textContent)).toEqual(['Billing Agent: Allow', 'Every other agent: Ask me first'])
    await userEvent.click(within(question).getByRole('button', { name: 'Delete' }))
    await waitFor(() => expect(toast.success).toHaveBeenCalledWith('2 permissions deleted.'))
    expect(requests()).toEqual(['DELETE any2', 'DELETE b1'])
    await waitFor(() => expect(answerOf('Echo Agent')).toBeEnabled())
    await waitFor(() => expect(title()).toHaveFocus())
  })

  it('name the deleted agent they are for', async () => {
    open([rule('any', null, 'deny'), rule('g1', 'gone_1', 'ask'), rule('g2', 'gone_2', 'allow')])
    await loaded()
    expect(await screen.findAllByText('Deleted agent')).toHaveLength(2)
    await userEvent.click(screen.getByRole('button', { name: 'Delete 2 permissions' }))
    expect(screen.getAllByRole('listitem').map(item => item.textContent)).toEqual(['Deleted agent gone_1: Ask me first', 'Deleted agent gone_2: Allow'])
  })

  it('cannot be removed twice', async () => {
    const { unmount } = open(NEVER)
    await loaded()
    const release = hold(request => request.startsWith('DELETE'))
    await userEvent.click(screen.getByRole('button', { name: 'Delete 2 permissions' }))
    await userEvent.click(screen.getByRole('button', { name: 'Delete' }))
    unmount()
    render(<QueryClientProvider client={client}><RulesPage /></QueryClientProvider>)
    await loaded()
    expect(screen.getByRole('button', { name: 'Delete 2 permissions' })).toHaveAttribute('aria-disabled', 'true')
    await userEvent.click(screen.getByRole('button', { name: 'Delete 2 permissions' }))
    expect(screen.queryByRole('alertdialog')).toBeNull()
    release()
    await waitFor(() => expect(answerOf('Echo Agent')).toBeEnabled())
  })

  it('keep the note for the rest when a removal stops halfway, and a second try works', async () => {
    open(NEVER)
    await loaded()
    fail(request => request === 'DELETE b1')
    await userEvent.click(screen.getByRole('button', { name: 'Delete 2 permissions' }))
    await userEvent.click(screen.getByRole('button', { name: 'Delete' }))
    expect(await screen.findByRole('alert')).toHaveTextContent(UNFINISHED)
    expect(screen.getByText(/^1 permission never applies\. Delete it to change your permissions\./)).toBeInTheDocument()
    state.before = undefined
    await userEvent.click(screen.getByRole('button', { name: 'Delete 1 permission' }))
    await userEvent.click(within(screen.getByRole('alertdialog', { name: 'Delete 1 permission?' })).getByRole('button', { name: 'Delete' }))
    await waitFor(() => expect(toast.success).toHaveBeenCalledWith('1 permission deleted.'))
    expect(screen.queryByText(/never/)).toBeNull()
    expect(screen.queryByRole('alert')).toBeNull()
  })
})

describe('adding a rule', () => {
  const dialog = () => screen.findByRole('dialog', { name: 'Add permission' })
  const submit = async () => userEvent.click(within(await dialog()).getByRole('button', { name: 'Add permission' }))
  const agentBox = () => screen.getByRole<HTMLSelectElement>('combobox', { name: 'When a message goes to' })

  it('offers the agents without a rule, asks for one, and adds it', async () => {
    open()
    await loaded()
    await userEvent.click(addButton())
    await dialog()
    expect(address.query).toBe('add=')
    expect(within(agentBox()).getAllByRole('option').map(option => option.textContent)).toEqual(['Choose an agent', 'Deploy Agent'])
    expect(screen.getByRole('combobox', { name: 'Hybro should' })).toHaveDisplayValue('Ask me first')
    await submit()
    expect(agentBox()).toHaveAccessibleDescription('Choose an agent.')
    expect(agentBox()).toBeInvalid()
    await userEvent.selectOptions(agentBox(), 'Deploy Agent')
    expect(screen.queryByText('Choose an agent.')).toBeNull()
    await userEvent.selectOptions(screen.getByRole('combobox', { name: 'Hybro should' }), 'Deny')
    await submit()
    await waitFor(() => expect(toast.success).toHaveBeenCalledWith('Hybro now denies every message to Deploy Agent.'))
    expect(requests()).toEqual(['POST d:deny:off', 'ORDER echo billing new_1 rest', 'PUT new_1 d:deny:on'])
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    expect(address.query).toBe('')
    expect(lines()).toContain('Deploy Agent | Deny | on')
    // It was the last agent without a rule, which is no news now.
    expect(toast).not.toHaveBeenCalled()
    await waitFor(() => expect(addButton()).toHaveFocus())
    await userEvent.click(addButton())
    await waitFor(() => expect(toast).toHaveBeenCalledWith('Every agent has its own permission already.', expect.anything()))
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(address.query).toBe('')
  })

  it('opens from the address for an agent, or with none chosen for an unknown one', async () => {
    const first = open([ECHO, REST], 'add=d')
    await dialog()
    expect(agentBox()).toHaveDisplayValue('Deploy Agent')
    await userEvent.keyboard('{Escape}')
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    expect(address.query).toBe('')
    first.unmount()
    const second = open([ECHO, REST], 'add=nobody')
    await dialog()
    expect(agentBox()).toHaveDisplayValue('Choose an agent')
    second.unmount()
    // One that has a rule: no window.
    open([ECHO, REST], 'add=e')
    await loaded()
    await waitFor(() => expect(address.query).toBe(''))
    expect(screen.queryByRole('dialog')).toBeNull()
  })

  it('stays open while the request runs', async () => {
    open([ECHO, REST], 'add=d')
    await dialog()
    const release = hold(request => request.startsWith('POST'))
    await submit()
    await waitFor(() => expect(agentBox()).toHaveAttribute('aria-disabled', 'true'))
    await userEvent.keyboard('{Escape}')
    await userEvent.click(screen.getByRole('button', { name: 'Cancel' }))
    expect(await dialog()).toBeInTheDocument()
    release()
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    expect(requests()).toHaveLength(3)
  })

  it('stays open after a failure before anything was stored, and a second try works', async () => {
    open([ECHO, REST], 'add=d')
    await dialog()
    fail(request => request.startsWith('POST'))
    await submit()
    expect(await within(await dialog()).findByRole('alert')).toHaveTextContent(UNFINISHED)
    expect(screen.getAllByText(UNFINISHED)).toHaveLength(1)
    // An old error is not there when the window opens again.
    await userEvent.click(screen.getByRole('button', { name: 'Cancel' }))
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    expect(screen.queryByRole('alert')).toBeNull()
    await userEvent.click(addButton())
    await userEvent.selectOptions(within(await dialog()).getByRole('combobox', { name: 'When a message goes to' }), 'Deploy Agent')
    expect(screen.queryByRole('alert')).toBeNull()
    state.before = undefined
    await submit()
    await waitFor(() => expect(toast.success).toHaveBeenLastCalledWith('Hybro now asks you before each message to Deploy Agent.'))
  })

  it('closes when it stopped halfway: the rule stands there, off, and its switch does the rest', async () => {
    open([ECHO, REST], 'add=d')
    await dialog()
    fail(request => request.startsWith('ORDER'), 409)
    await submit()
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    expect(screen.getByRole('alert')).toHaveTextContent(CHANGED)
    expect(lines()[0]).toBe('Deploy Agent | Ask me first | off Off, so Allow applies')
    state.before = undefined
    await userEvent.click(switchOf('Deploy Agent'))
    await waitFor(() => expect(toast.success).toHaveBeenCalledWith('Hybro now asks you before each message to Deploy Agent.'))
    expect(requests()).toEqual(['POST d:ask:off', 'ORDER echo new_1 rest', 'PUT new_1 d:ask:on'])
    expect(screen.queryByRole('alert')).toBeNull()
  })

  it('says that it stopped halfway also when the list could only be read later', async () => {
    open([ECHO, REST], 'add=d')
    await dialog()
    let down = false
    state.before = request => {
      if (request.startsWith('ORDER')) down = true
      if (down) return HttpResponse.json({}, { status: 500 })
    }
    await submit()
    expect(await within(await dialog()).findByRole('alert')).toHaveTextContent('These permissions may be out of date.')
    state.before = undefined
    await focusWindow()
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    expect(screen.getByRole('alert')).toHaveTextContent(UNFINISHED)
    expect(lines()[0]).toBe('Deploy Agent | Ask me first | off Off, so Allow applies')
  })

  it('opens without any agent, and does not say that each has a rule', async () => {
    data.directory = { directory: [], agentsLoading: false, agentsError: null, refreshAgents }
    open([REST], 'add=')
    expect(await dialog()).toBeInTheDocument()
    expect(within(agentBox()).getAllByRole('option')).toHaveLength(1)
    expect(toast).not.toHaveBeenCalled()
  })

  it('waits, and asks for nothing, while a change from before runs', async () => {
    const { unmount } = open()
    await loaded()
    const release = hold(request => request.startsWith('PUT'))
    await userEvent.click(switchOf('Echo Agent'))
    unmount()
    address.query = 'add='
    render(<QueryClientProvider client={client}><RulesPage /></QueryClientProvider>)
    const button = within(await dialog()).getByRole('button', { name: 'Add permission' })
    expect(button).toHaveAttribute('aria-disabled', 'true')
    await userEvent.click(button)
    fireEvent.submit(button.closest('form')!)
    expect(screen.queryByText('Choose an agent.')).toBeNull()
    release()
    await waitFor(() => expect(button).toHaveAttribute('aria-disabled', 'false'))
    await userEvent.click(button)
    expect(screen.getByText('Choose an agent.')).toBeInTheDocument()
    expect(requests()).toEqual(['PUT echo e:deny:off'])
  })

  it('says that the list is full', async () => {
    open([ECHO, REST], 'add=d')
    await dialog()
    state.before = request => request.startsWith('POST') ? HttpResponse.json({ detail: { code: 'rule_limit_reached', message: 'x' } }, { status: 409 }) : undefined
    await submit()
    expect(await within(await dialog()).findByRole('alert')).toHaveTextContent('Hybro holds 100 permissions at most. Delete one to add another.')
  })

  it('cannot get past a rule that never applies and that the page has not seen', async () => {
    open([rule('any', null, 'deny')], 'add=d')
    await dialog()
    state.rules = [rule('any', null, 'deny'), rule('late', 'e', 'allow')]
    await submit()
    expect(await screen.findByRole('alert')).toHaveTextContent('A permission never applies. Delete it before you change your permissions.')
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(requests()).toEqual([])
    expect(screen.getByText(/^1 permission never applies/)).toBeInTheDocument()
  })

  it('starts on the agent while the agents still load, and takes the one of the address then', async () => {
    data.directory = { directory: [], agentsLoading: true, agentsError: null, refreshAgents }
    const { rerender } = open([ECHO, REST], 'add=d')
    await dialog()
    expect(agentBox()).toHaveDisplayValue('Loading agents')
    expect(agentBox()).toHaveFocus()
    expect(within(await dialog()).getByRole('button', { name: 'Add permission' })).toHaveAttribute('aria-disabled', 'true')
    data.directory = { directory: AGENTS, agentsLoading: false, agentsError: null, refreshAgents }
    rerender(<QueryClientProvider client={client}><RulesPage /></QueryClientProvider>)
    expect(agentBox()).toHaveDisplayValue('Deploy Agent')
    expect(agentBox()).toHaveFocus()
  })

  it('has "Retry" in place of the agents when they could not load', async () => {
    data.directory = { directory: [], agentsLoading: false, agentsError: 'x', refreshAgents }
    open([REST], 'add=')
    const window = await dialog()
    expect(within(window).getByRole('alert')).toHaveTextContent("Agents couldn't load.")
    expect(screen.queryByRole('combobox', { name: 'When a message goes to' })).toBeNull()
    await userEvent.click(within(window).getByRole('button', { name: 'Retry' }))
    expect(refreshAgents).toHaveBeenCalled()
  })
})

describe('reading', () => {
  it('shows that the rules could not load, with no button to add one', async () => {
    address.query = ''
    state = serveRules([ECHO, REST])
    fail(() => true)
    render(<QueryClientProvider client={client}><RulesPage /></QueryClientProvider>)
    expect(await screen.findByText("Permissions couldn't load.")).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Add permission' })).toBeNull()
    expect(screen.queryByRole('table')).toBeNull()
    state.before = undefined
    await userEvent.click(screen.getByRole('button', { name: 'Retry' }))
    await loaded()
    expect(addButton()).toBeInTheDocument()
  })

  it('reads again every 15 seconds, and keeps the list when that fails', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    open()
    await loaded()
    state.rules = [REST]
    await act(() => vi.advanceTimersByTimeAsync(15_100))
    await waitFor(() => expect(lines()).toHaveLength(1))
    fail(() => true)
    await act(() => vi.advanceTimersByTimeAsync(15_100))
    expect(await screen.findByRole('alert')).toHaveTextContent('These permissions may be out of date.')
    expect(lines()).toHaveLength(1)
  })

  it('does not read by itself while a change runs', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    open()
    await loaded()
    const release = hold(request => request.startsWith('PUT'))
    fireEvent.click(switchOf('Echo Agent'))
    await waitFor(() => expect(state.reads).toBe(2))
    await act(() => vi.advanceTimersByTimeAsync(31_000))
    await focusWindow()
    act(() => { onlineManager.setOnline(false); onlineManager.setOnline(true) })
    await act(() => vi.advanceTimersByTimeAsync(100))
    expect(state.reads).toBe(2)
    release()
    await waitFor(() => expect(switchOf('Echo Agent')).not.toBeChecked())
  })

  it('moves the focus to the title when the focused line goes away, and leaves it alone elsewhere', async () => {
    open()
    await loaded()
    deleteOf('Billing Agent').focus()
    state.rules = [ECHO, REST]
    await focusWindow()
    await waitFor(() => expect(title()).toHaveFocus())
    switchOf('Echo Agent').focus()
    addButton().focus()
    state.rules = [REST]
    await focusWindow()
    await waitFor(() => expect(lines()).toHaveLength(1))
    expect(addButton()).toHaveFocus()
  })

  it('does not take the focus when the owner had clicked beside the control that goes away', async () => {
    open()
    await loaded()
    deleteOf('Billing Agent').focus()
    await userEvent.click(document.body)
    state.rules = [ECHO, REST]
    await focusWindow()
    await waitFor(() => expect(lines()).toHaveLength(2))
    expect(document.body).toHaveFocus()
  })
})
