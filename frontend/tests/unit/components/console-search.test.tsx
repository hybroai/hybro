import type React from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import userEvent from '@testing-library/user-event'
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '../../utils/test-utils'
import { createAgent } from '../../fixtures'
import { CI } from '../../utils/serve-clients'
import { rule } from '../../utils/serve-rules'

type Read = 'directory' | 'clients' | 'sessions' | 'rules'
const mocks = vi.hoisted(() => ({
  reads: [] as string[], answers: {} as Record<string, Record<string, unknown>>, theme: 'light', setTheme: vi.fn(),
  read(name: string) {
    this.reads.push(name)
    return this.answers[name]
  },
}))
vi.mock('next/link', () => ({
  default: ({ children, href, prefetch: _prefetch, ...props }: React.ComponentProps<'a'> & { prefetch?: boolean }) => <a href={String(href)} {...props}>{children}</a>,
}))
vi.mock('next-themes', () => ({ useTheme: () => ({ resolvedTheme: mocks.theme, setTheme: mocks.setTheme }) }))
vi.mock('@/lib/auth', async original => ({ ...await original<typeof import('@/lib/auth')>(), useUser: () => ({ user: { id: 'owner' } }) }))
vi.mock('@/hooks/useDirectory', () => ({ useDirectory: () => mocks.read('directory') }))
vi.mock('@/hooks/useClients', () => ({ useClients: () => mocks.read('clients') }))
vi.mock('@/hooks/useSessions', () => ({ useSessions: () => mocks.read('sessions') }))
vi.mock('@/hooks/useRules', () => ({ useRules: () => mocks.read('rules') }))

import { ConsoleSearch } from '@/components/portal/console-search'
import { useNotificationsStore } from '@/stores/notifications-store'

const setPlatform = (platform: string) => vi.spyOn(window.navigator, 'platform', 'get').mockReturnValue(platform)
const answer = (name: Read, more: Record<string, unknown>) => { mocks.answers[name] = { ...mocks.answers[name], ...more } }

/** What a click asked for, as `useLeaveGuard` and Next see it; jsdom goes nowhere. */
let clicked: string[] = []
const seeClick = (event: MouseEvent) => {
  const link = (event.target as Element).closest('a')
  if (!link) return
  clicked.push(link.getAttribute('href')!)
  event.preventDefault()
}

beforeEach(() => {
  setPlatform('MacIntel')
  Element.prototype.scrollIntoView = vi.fn()
  mocks.reads = []
  mocks.theme = 'light'
  mocks.answers = {
    directory: { records: [createAgent({ agent_id: 'deploy', name: 'Deploy Agent', icon_url: 'https://icons.example/own.png' })], groups: [], groupsLoaded: true, groupsFailed: false, agentsError: null, refresh: vi.fn() },
    clients: { data: { clients: [CI] }, isError: false, refetch: vi.fn() },
    sessions: { data: { sessions: [] }, isError: false, refetch: vi.fn() },
    rules: { data: { rules: [rule('r1', 'deploy', 'ask')] }, isError: false, retry: vi.fn() },
  }
  clicked = []
  document.addEventListener('click', seeClick, true)
})
afterEach(() => {
  cleanup()
  document.removeEventListener('click', seeClick, true)
  useNotificationsStore.setState({ open: false })
  vi.restoreAllMocks()
  mocks.setTheme.mockReset()
})

const field = () => screen.getByRole('button', { name: 'Search Console...', hidden: true })
const input = () => screen.getByRole('combobox', { name: 'Search Console' })
const panel = () => screen.queryByRole('dialog', { name: 'Search Console' })
const chosen = () => screen.getByRole('option', { selected: true })
/** False when the browser may do nothing of its own with it. */
const shortcut = (init: KeyboardEventInit = {}) => fireEvent.keyDown(document.body, { key: 'k', metaKey: true, ...init })
const closed = () => waitFor(() => expect(panel()).toBeNull())
async function search(text = '') {
  const user = userEvent.setup()
  render(<ConsoleSearch />)
  await user.click(field())
  if (text) await user.type(input(), text)
  return user
}

describe('the shortcut', () => {
  it('is Command K on a Mac, and leaves the other keys alone', async () => {
    render(<ConsoleSearch />)
    expect(field()).toHaveAttribute('aria-keyshortcuts', 'Meta+K')
    expect(screen.getByText('⌘ K')).toBeInTheDocument()
    expect(shortcut({ metaKey: false, ctrlKey: true })).toBe(true)
    for (const init of [{ shiftKey: true }, { altKey: true }, { key: 'j' }, { repeat: true }, { isComposing: true }, { keyCode: 229 }]) shortcut(init)
    expect(panel()).toBeNull()
    expect(shortcut()).toBe(false)
    expect(panel()).toBeInTheDocument()
    expect(input()).toHaveFocus()
    expect(shortcut()).toBe(false)
    await closed()
  })

  it('is Ctrl K elsewhere', () => {
    setPlatform('Win32')
    render(<ConsoleSearch />)
    expect(field()).toHaveAttribute('aria-keyshortcuts', 'Control+K')
    expect(screen.getByText('Ctrl K')).toBeInTheDocument()
    shortcut()
    expect(panel()).toBeNull()
    shortcut({ metaKey: false, ctrlKey: true })
    expect(panel()).toBeInTheDocument()
  })

  it('takes a key event without a key, as the browser sends when it fills in a password', () => {
    render(<ConsoleSearch />)
    const errors = vi.fn()
    window.addEventListener('error', errors)
    document.body.dispatchEvent(new Event('keydown', { bubbles: true }))
    window.removeEventListener('error', errors)
    expect(errors).not.toHaveBeenCalled()
  })

  it('does nothing over another window or the picture viewer', () => {
    const { rerender } = render(<div aria-hidden="true"><ConsoleSearch /></div>)
    expect(shortcut()).toBe(false)
    expect(panel()).toBeNull()
    rerender(<div><ConsoleSearch /><div role="dialog" aria-modal="true" aria-label="Picture" /></div>)
    shortcut()
    expect(panel()).toBeNull()
    rerender(<div><ConsoleSearch /><div role="dialog" aria-label="A side pane" /></div>)
    shortcut()
    expect(panel()).toBeInTheDocument()
  })
})

describe('the window', () => {
  it('reads nothing before it opens', () => {
    render(<ConsoleSearch />)
    expect(mocks.reads).toEqual([])
    shortcut()
    expect(new Set(mocks.reads)).toEqual(new Set(['directory', 'clients', 'sessions', 'rules']))
  })

  it('goes back to the first result when the text changes', async () => {
    const user = await search('e')
    const box = screen.getByRole('listbox', { name: 'Results' }).parentElement!
    box.scrollTop = 200
    await user.type(input(), 'c')
    expect(box.scrollTop).toBe(0)
  })

  it('is a list that the input points into', async () => {
    const user = await search()
    expect(input()).toHaveAttribute('aria-expanded', 'true')
    expect(input()).toHaveAttribute('aria-autocomplete', 'list')
    expect(input()).toHaveAttribute('aria-controls', screen.getByRole('listbox', { name: 'Results' }).id)
    expect(within(screen.getByRole('group', { name: 'Go to' })).getAllByRole('option')).toHaveLength(4)
    const expectChosen = (name: string) => {
      expect(chosen()).toHaveTextContent(name)
      expect(input()).toHaveAttribute('aria-activedescendant', chosen().id)
    }
    expectChosen('Overview')
    await user.keyboard('{ArrowUp}')
    expectChosen('Create client')
    await user.keyboard('{ArrowDown}{ArrowDown}')
    expectChosen('Sessions')
    expect(vi.mocked(Element.prototype.scrollIntoView).mock.contexts.at(-1)).toBe(chosen())
    expect(Element.prototype.scrollIntoView).toHaveBeenLastCalledWith({ block: 'nearest' })
    // Typing chooses the first again.
    await user.keyboard('ag')
    const options = screen.getAllByRole('option')
    expect(chosen()).toBe(options[0])
    expect(screen.getByRole('status')).toHaveTextContent(`${options.length} results`)
    for (const option of options) expect(option).toHaveAttribute('tabindex', '-1')
  })

  it('shows the icon of an agent', async () => {
    await search('deploy')
    expect(chosen().querySelector('img[crossorigin]')).toHaveAttribute('src', 'https://icons.example/own.png')
  })

  it('chooses what the mouse moves over, not what comes under a still mouse', async () => {
    await search()
    const option = screen.getByRole('option', { name: 'New chat' })
    fireEvent.pointerEnter(option)
    expect(option).toHaveAttribute('aria-selected', 'false')
    fireEvent.pointerMove(option)
    expect(option).toHaveAttribute('aria-selected', 'true')
  })

  it('gives the focus back to what had it, or to the field', async () => {
    const user = userEvent.setup()
    const page = (before: boolean) => <>{before ? <button type="button">Before</button> : null}<ConsoleSearch /></>
    const { rerender } = render(page(true))
    screen.getByText('Before').focus()
    shortcut()
    await user.keyboard('zebra{Escape}')
    await closed()
    expect(screen.getByText('Before')).toHaveFocus()

    // The text is forgotten, and what had the focus goes away.
    shortcut()
    expect(input()).toHaveValue('')
    rerender(page(false))
    await user.click(screen.getByRole('button', { name: 'Close search' }))
    await closed()
    expect(field()).toHaveFocus()

    act(() => field().blur())
    shortcut()
    await user.keyboard('{Escape}')
    await closed()
    expect(field()).toHaveFocus()
  })

  it('clicks the chosen link once on Enter, and gives the focus to the field', async () => {
    const user = userEvent.setup()
    render(<><button type="button">Before</button><ConsoleSearch /></>)
    screen.getByText('Before').focus()
    shortcut()
    await user.keyboard('deploy{Enter}')
    expect(clicked).toEqual(['/agents/deploy'])
    await closed()
    expect(field()).toHaveFocus()
  })

  it('leaves the keys to an input method while it writes a word', async () => {
    await search()
    for (const how of [{ isComposing: true }, { keyCode: 229 }]) {
      for (const key of ['Enter', 'ArrowDown', 'Escape']) fireEvent.keyDown(input(), { key, ...how })
    }
    expect(clicked).toEqual([])
    expect(panel()).toBeInTheDocument()
    expect(chosen()).toHaveTextContent('Overview')
  })

  it('stays open when a click asks for a new tab', async () => {
    await search()
    const link = screen.getByRole('option', { name: 'Sessions' })
    for (const key of ['metaKey', 'ctrlKey', 'shiftKey'] as const) fireEvent.click(link, { [key]: true })
    expect(panel()).toBeInTheDocument()
    fireEvent.click(link)
    await closed()
  })

  it('opens the notifications once the focus is back', async () => {
    const user = await search()
    let focused: Element | null = null
    const stop = useNotificationsStore.subscribe(() => { focused = document.activeElement })
    await user.click(screen.getByRole('option', { name: 'Open notifications' }))
    await waitFor(() => expect(useNotificationsStore.getState().open).toBe(true))
    stop()
    expect(panel()).toBeNull()
    expect(focused).toBe(field())
  })

  it('changes the theme', async () => {
    const user = await search('dark{Enter}')
    expect(mocks.setTheme).toHaveBeenCalledWith('dark')
    await closed()
    mocks.theme = 'dark'
    await user.click(field())
    await user.type(input(), 'theme{Enter}')
    expect(mocks.setTheme).toHaveBeenLastCalledWith('light')
  })
})

describe('what is missing', () => {
  const NOTHING = 'Nothing matches. Try an agent, a client or a page name.'

  it('says that nothing matches when every list is there', async () => {
    const user = await search('zebra')
    expect(screen.getByRole('status')).toHaveTextContent(NOTHING)
    expect(input()).toHaveAttribute('aria-expanded', 'false')
    expect(input()).not.toHaveAttribute('aria-activedescendant')
    await user.keyboard('{ArrowDown}{Enter}')
    expect(panel()).toBeInTheDocument()
  })

  it('names what still loads, once there is text', async () => {
    answer('directory', { records: undefined })
    answer('clients', { data: undefined })
    const user = await search()
    expect(screen.queryByText(/^Loading/)).toBeNull()
    await user.type(input(), 'zebra')
    // Groups and rules need the names of the agents.
    expect(screen.getByText('Loading agents, groups, clients and permissions...')).toBeInTheDocument()
    expect(screen.queryByText(NOTHING)).toBeNull()
    expect(screen.queryByRole('alert')).toBeNull()
  })

  it('names what failed, and Retry asks for that again', async () => {
    answer('clients', { data: undefined, isError: true })
    const user = await search('zebra')
    const alert = screen.getByRole('alert')
    expect(alert).toHaveTextContent("Clients couldn't load.")
    expect(screen.getByRole('listbox')).not.toContainElement(alert)
    expect(screen.queryByText(NOTHING)).toBeNull()
    await user.click(within(alert).getByRole('button', { name: 'Retry' }))
    expect(mocks.answers.clients.refetch).toHaveBeenCalledOnce()
    for (const other of [mocks.answers.directory.refresh, mocks.answers.sessions.refetch, mocks.answers.rules.retry]) expect(other).not.toHaveBeenCalled()
  })

  it('fails the groups and the rules with the agents', async () => {
    answer('directory', { records: undefined, agentsError: 'No' })
    const user = await search('zebra')
    expect(screen.getByRole('alert')).toHaveTextContent("Agents, groups and permissions couldn't load.")
    await user.click(screen.getByRole('button', { name: 'Retry' }))
    expect(mocks.answers.directory.refresh).toHaveBeenCalledOnce()
  })

  it('keeps an old list whose new read failed', async () => {
    answer('clients', { isError: true })
    await search('ci bot')
    expect(screen.getByRole('option', { name: /CI bot/ })).toHaveAttribute('href', '/clients/client_ci')
    expect(screen.queryByRole('alert')).toBeNull()
  })
})
