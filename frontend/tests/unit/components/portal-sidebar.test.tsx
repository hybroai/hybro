import type React from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, createEvent, fireEvent, render, screen, within } from '@testing-library/react'
import { PortalSidebar } from '@/components/portal/portal-sidebar'

const mocks = vi.hoisted(() => ({
  pathname: '/',
  rooms: [] as { status: string }[],
  sessions: [] as { state: string }[],
}))

vi.mock('next/navigation', () => ({ usePathname: () => mocks.pathname }))
vi.mock('@/lib/auth', () => ({ useUser: () => ({ user: { id: 'owner', fullName: 'Alex Morgan' } }) }))
vi.mock('@/hooks/useRoomHistory', () => ({ useRoomHistory: () => ({ data: { items: mocks.rooms } }) }))
vi.mock('@/hooks/useSessions', async importOriginal => ({
  ...await importOriginal<typeof import('@/hooks/useSessions')>(),
  useSessions: () => ({ data: { sessions: mocks.sessions } }),
}))
vi.mock('@/components/nav-user', () => ({ NavUser: () => <button type="button">Account menu</button> }))
vi.mock('@/components/portal/chat-history', () => ({
  ChatHistory: ({ onClose }: { onClose?: () => void }) => (
    <section aria-label="History"><a href="#chat" onClick={onClose}>An older chat</a></section>
  ),
}))

const onClose = vi.fn()
const menu = () => screen.getByRole('navigation', { name: 'Console' })
const link = (name: string | RegExp) => within(menu()).getByRole('link', { name })
const names = (list: HTMLElement) => within(list).getAllByRole('link').map(item => item.textContent)
const current = () => within(menu()).getAllByRole('link').filter(item => item.hasAttribute('aria-current')).map(item => item.textContent)

function openAt(pathname: string) {
  mocks.pathname = pathname
  const view = render(<PortalSidebar onClose={onClose} />)
  return (next: string) => {
    mocks.pathname = next
    view.rerender(<PortalSidebar onClose={onClose} />)
  }
}

/** Clicks and says whether the menu kept the browser on this page. */
function click(element: HTMLElement, init?: MouseEventInit) {
  const event = createEvent.click(element, { button: 0, ...init })
  let stayed = false
  // Bubbles past the menu, before jsdom or Next.js would leave the page.
  const stop = (e: Event) => { stayed = e.defaultPrevented; e.preventDefault() }
  document.addEventListener('click', stop, { once: true })
  fireEvent(element, event)
  return stayed
}

// Next.js's own link prevents the click too, to do the navigation itself. This one leaves it to the menu.
vi.mock('next/link', () => ({
  default: ({ children, scroll, ...props }: React.ComponentProps<'a'> & { prefetch?: boolean; scroll?: boolean }) => (
    <a {...{ ...props, prefetch: undefined }} data-keeps-scroll={scroll === false || undefined}>{children}</a>
  ),
}))

beforeEach(() => {
  vi.clearAllMocks()
  mocks.rooms = []
  mocks.sessions = []
})
afterEach(cleanup)

describe('PortalSidebar', () => {
  it('lists the entries in three groups', () => {
    openAt('/')
    expect(link('Overview')).toHaveAttribute('href', '/')
    const work = screen.getByRole('list', { name: 'Work' })
    const manage = screen.getByRole('list', { name: 'Manage' })
    expect(names(work)).toEqual(['Sessions', 'Chat'])
    expect(names(manage)).toEqual(['Agents', 'Network', 'Access', 'Rules', 'Settings'])
    expect(within(menu()).getAllByRole('link').slice(0, 8).map(item => item.getAttribute('href'))).toEqual([
      '/', '/sessions', '/chat', '/agents', '/network', '/connect/clients', '/rules', '/settings/model-provider',
    ])
    expect(link('Rules')).not.toHaveAttribute('data-keeps-scroll')
  })

  it.each([
    ['/', 'Overview'],
    ['/sessions/session-1', 'Sessions'],
    ['/chat', 'New chat'],
    ['/agents/agent-1', 'Agents'],
    ['/network', 'Network'],
    ['/connect/mcp', 'Access'],
    ['/rules', 'Rules'],
    ['/settings/configuration', 'Configuration'],
  ])('at %s marks only %s', (pathname, name) => {
    openAt(pathname)
    expect(current()).toEqual([name])
  })

  it('marks nothing at a page without an entry', () => {
    openAt('/about')
    expect(current()).toEqual([])
  })

  it('names the entries by what waits for the owner', () => {
    mocks.rooms = [{ status: 'awaiting_input' }, { status: 'awaiting_input' }, { status: 'idle' }]
    mocks.sessions = [{ state: 'waiting_on_owner' }, { state: 'working' }]
    openAt('/')
    expect(link('Chat, 2 need input')).toHaveTextContent('Chat2')
    expect(link('Sessions, 1 need input')).toHaveTextContent('Sessions1')
  })

  it('links the documentation and the community, each in a new tab', () => {
    openAt('/')
    const outside = within(menu()).getAllByRole('link').slice(8)
    expect(outside.map(item => [item.getAttribute('aria-label'), item.getAttribute('href')])).toEqual([
      ['Documentation, opens in a new tab', 'https://hybro.ai/docs'],
      ['Discord, opens in a new tab', 'https://discord.gg/2S5pCKzUmJ'],
      ['X, opens in a new tab', 'https://x.com/HybroAI'],
      ['LinkedIn, opens in a new tab', 'https://www.linkedin.com/company/hybroai'],
      ['GitHub, opens in a new tab', 'https://github.com/hybroai/hybro'],
    ])
    for (const item of outside) expect(item).toHaveAttribute('target', '_blank')
    expect(within(screen.getByRole('list', { name: 'Community' })).getAllByRole('link')).toHaveLength(4)
  })
})

describe('Settings in the menu', () => {
  it('opens from another page like a link', () => {
    const goTo = openAt('/rules')
    expect(link('Settings')).toHaveAttribute('aria-expanded', 'false')
    expect(click(link('Settings'))).toBe(false)
    goTo('/settings/model-provider')
    expect(link('Settings')).toHaveAttribute('aria-expanded', 'true')
    expect(names(screen.getByRole('list', { name: 'Manage' })).slice(-3)).toEqual(['Model provider', 'Configuration', 'System'])
    expect(['Model provider', 'Configuration', 'System'].map(name => link(name).getAttribute('href')))
      .toEqual(['/settings/model-provider', '/settings/configuration', '/settings/system'])
  })

  it('folds and unfolds its pages on its own pages, and stays there', () => {
    const goTo = openAt('/settings/system')
    expect(click(link('Settings'))).toBe(true)
    expect(screen.queryByRole('link', { name: 'System' })).toBeNull()
    expect(link('Settings')).toHaveAttribute('aria-expanded', 'false')
    expect(current()).toEqual(['Settings'])
    expect(click(link('Settings'))).toBe(true)
    expect(current()).toEqual(['System'])

    click(link('Settings'))
    goTo('/settings/configuration')
    expect(current()).toEqual(['Configuration'])
  })

  it('leaves a click with a modifier key to the browser', () => {
    openAt('/settings/system')
    expect(click(link('Settings'), { metaKey: true })).toBe(false)
    expect(click(link('Rules'), { ctrlKey: true })).toBe(false)
    expect(current()).toEqual(['System'])
    expect(onClose).not.toHaveBeenCalled()
  })
})

describe("Chat's own menu", () => {
  it.each([['/chat', ['New chat']], ['/room/x', []]])('takes the place of the main menu at %s', (pathname, marked) => {
    openAt(pathname)
    expect(screen.getByRole('button', { name: 'Back to the main menu' })).toBeInTheDocument()
    expect(link('New chat')).toHaveAttribute('href', '/chat')
    expect(screen.getByRole('region', { name: 'History' })).toBeInTheDocument()
    expect(screen.queryByRole('link', { name: 'Rules' })).toBeNull()
    expect(current()).toEqual(marked)
    expect(document.body).toHaveFocus()
  })

  it('goes to the main menu and back without leaving the chat, and takes the focus along', () => {
    openAt('/room/x')
    fireEvent.click(screen.getByRole('button', { name: 'Back to the main menu' }))
    expect(current()).toEqual(['Chat'])
    expect(link('Chat')).toHaveFocus()
    expect(link('Chat')).not.toHaveAttribute('aria-expanded')
    expect(link('Rules')).toBeInTheDocument()

    expect(click(link('Chat'))).toBe(true)
    expect(screen.getByRole('button', { name: 'Back to the main menu' })).toHaveFocus()
  })

  it('takes the focus once the page after a click on Chat is there', () => {
    const goTo = openAt('/rules')
    expect(click(link('Chat'))).toBe(false)
    goTo('/chat')
    expect(screen.getByRole('button', { name: 'Back to the main menu' })).toHaveFocus()
  })
})

describe('closing the phone menu', () => {
  it('closes after a page, New chat and an older chat', () => {
    const goTo = openAt('/')
    click(link('Rules'))
    expect(onClose).toHaveBeenCalledTimes(1)
    goTo('/chat')
    click(link('New chat'))
    expect(onClose).toHaveBeenCalledTimes(2)
    click(link('An older chat'))
    expect(onClose).toHaveBeenCalledTimes(3)
    goTo('/settings/system')
    click(link('Configuration'))
    expect(onClose).toHaveBeenCalledTimes(4)
  })

  it('stays open after Settings, a fold and Chat', () => {
    const goTo = openAt('/')
    click(link('Settings'))
    click(link('Chat'))
    goTo('/settings/system')
    click(link('Settings'))
    goTo('/chat')
    fireEvent.click(screen.getByRole('button', { name: 'Back to the main menu' }))
    click(link('Chat'))
    expect(onClose).not.toHaveBeenCalled()
  })
})
