import type React from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, createEvent, fireEvent, render, screen, within } from '@testing-library/react'
import { PortalSidebar } from '@/components/portal/portal-sidebar'

const mocks = vi.hoisted(() => ({ pathname: '/' }))

vi.mock('next/navigation', () => ({ usePathname: () => mocks.pathname }))
vi.mock('@/lib/auth', () => ({ useUser: () => ({ user: { id: 'owner', fullName: 'Alex Morgan' } }) }))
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

beforeEach(() => { vi.clearAllMocks() })
afterEach(cleanup)

describe('PortalSidebar', () => {
  it('lists the entries in three groups', () => {
    openAt('/')
    expect(link('Overview')).toHaveAttribute('href', '/')
    const work = screen.getByRole('list', { name: 'Work' })
    const manage = screen.getByRole('list', { name: 'Manage' })
    expect(names(work)).toEqual(['Sessions', 'Chat'])
    expect(names(manage)).toEqual(['Agents', 'Clients', 'Permissions', 'Settings'])
    expect(within(menu()).getAllByRole('link').slice(0, 7).map(item => item.getAttribute('href'))).toEqual([
      '/', '/sessions', '/chat', '/agents', '/clients', '/permissions', '/settings/model-provider',
    ])
    expect(link('Permissions')).not.toHaveAttribute('data-keeps-scroll')
  })

  it.each([
    ['/', 'Overview'],
    ['/sessions/session-1', 'Sessions'],
    ['/chat', 'New chat'],
    ['/permissions', 'Permissions'],
    ['/settings/configuration', 'General'],
  ])('at %s marks only %s', (pathname, name) => {
    openAt(pathname)
    expect(current()).toEqual([name])
    expect(within(menu()).getAllByRole('link').filter(item => item.classList.contains('text-brand')).map(item => item.textContent)).toEqual([name])
  })

  it('marks nothing at a page without an entry', () => {
    openAt('/account')
    expect(current()).toEqual([])
  })

  it('links the documentation and the community, each in a new tab', () => {
    openAt('/')
    const outside = within(menu()).getAllByRole('link').slice(7)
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

describe('Agents in the menu', () => {
  it.each([['/agents', 'Agents'], ['/agents/agent-1', 'Agents'], ['/groups', 'Groups'], ['/groups/g1', 'Groups']])('at %s opens and marks %s below it', (pathname, name) => {
    openAt(pathname)
    const entries = within(screen.getByRole('list', { name: 'Manage' })).getAllByRole('link').slice(0, 4)
    expect(entries.map(item => [item.textContent, item.getAttribute('href')])).toEqual([['Agents', '/agents'], ['Agents', '/agents'], ['Groups', '/groups'], ['Clients', '/clients']])
    expect(entries.map(item => item.getAttribute('aria-current'))).toEqual(name === 'Agents' ? [null, 'page', null, null] : [null, null, 'page', null])
  })
})

describe('Clients in the menu', () => {
  it.each([['/clients', 'Clients'], ['/clients/client_ci', 'Clients'], ['/connect', 'Connect']])('at %s opens and marks %s below it', (pathname, name) => {
    openAt(pathname)
    const entries = within(screen.getByRole('list', { name: 'Manage' })).getAllByRole('link')
    expect(entries.map(item => [item.textContent, item.getAttribute('href')])).toEqual([
      ['Agents', '/agents'], ['Clients', '/clients'], ['Clients', '/clients'], ['Connect', '/connect'], ['Permissions', '/permissions'], ['Settings', '/settings/model-provider'],
    ])
    expect(entries.map(item => item.getAttribute('aria-current'))).toEqual(name === 'Clients' ? [null, null, 'page', null, null, null] : [null, null, null, 'page', null, null])
  })
})

describe('Settings in the menu', () => {
  it('opens from another page like a link', () => {
    const goTo = openAt('/permissions')
    expect(link('Settings')).toHaveAttribute('aria-expanded', 'false')
    expect(click(link('Settings'))).toBe(false)
    goTo('/settings/model-provider')
    expect(link('Settings')).toHaveAttribute('aria-expanded', 'true')
    expect(names(screen.getByRole('list', { name: 'Manage' })).slice(-3)).toEqual(['Model provider', 'General', 'System'])
    expect(['Model provider', 'General', 'System'].map(name => link(name).getAttribute('href')))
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
    expect(current()).toEqual(['General'])
  })

  it('marks the link that only folds here, so a page with unsaved changes does not ask', () => {
    const goTo = openAt('/permissions')
    expect(link('Settings')).not.toHaveAttribute('data-stays')
    goTo('/settings/configuration')
    expect(link('Settings')).toHaveAttribute('data-stays')
    for (const name of ['General', 'System', 'Permissions', 'Chat']) expect(link(name)).not.toHaveAttribute('data-stays')
    click(link('Settings'))
    expect(link('Settings')).toHaveAttribute('data-stays')
  })

  it('leaves a click with a modifier key to the browser', () => {
    openAt('/settings/system')
    expect(click(link('Settings'), { metaKey: true })).toBe(false)
    expect(click(link('Permissions'), { ctrlKey: true })).toBe(false)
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
    expect(screen.queryByRole('link', { name: 'Permissions' })).toBeNull()
    expect(current()).toEqual(marked)
    expect(document.body).toHaveFocus()
  })

  it('goes to the main menu and back without leaving the chat, and takes the focus along', () => {
    openAt('/room/x')
    fireEvent.click(screen.getByRole('button', { name: 'Back to the main menu' }))
    expect(current()).toEqual(['Chat'])
    expect(link('Chat')).toHaveFocus()
    expect(link('Chat')).not.toHaveAttribute('aria-expanded')
    expect(link('Permissions')).toBeInTheDocument()

    expect(click(link('Chat'))).toBe(true)
    expect(screen.getByRole('button', { name: 'Back to the main menu' })).toHaveFocus()
  })

  it('takes the focus once the page after a click on Chat is there', () => {
    const goTo = openAt('/permissions')
    expect(click(link('Chat'))).toBe(false)
    goTo('/chat')
    expect(screen.getByRole('button', { name: 'Back to the main menu' })).toHaveFocus()
  })
})

describe('closing the phone menu', () => {
  it('closes after a page, New chat and an older chat', () => {
    const goTo = openAt('/')
    click(link('Permissions'))
    expect(onClose).toHaveBeenCalledTimes(1)
    goTo('/chat')
    click(link('New chat'))
    expect(onClose).toHaveBeenCalledTimes(2)
    click(link('An older chat'))
    expect(onClose).toHaveBeenCalledTimes(3)
    goTo('/settings/system')
    click(link('General'))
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

describe('collapsed icon-only mode', () => {
  it('shows only icons for every nav entry, documentation, and community item while keeping accessible names', () => {
    mocks.pathname = '/settings/configuration'
    render(<PortalSidebar onClose={onClose} collapsed />)

    expect(menu()).toHaveAttribute('data-collapsed', 'true')
    // Top-level entries only (nested Settings sub-pages are hidden while collapsed).
    const links = within(menu()).getAllByRole('link')
    expect(links.slice(0, 7).map(item => item.getAttribute('href'))).toEqual([
      '/', '/sessions', '/chat', '/agents', '/clients', '/permissions', '/settings/model-provider',
    ])
    expect(current()).toEqual(['Settings'])
    expect(screen.queryByRole('link', { name: 'General' })).toBeNull()

    // Every nav label is visually hidden via sr-only; Documentation has no visible text node.
    for (const name of ['Overview', 'Sessions', 'Chat', 'Agents', 'Clients', 'Permissions', 'Settings']) {
      const anchor = link(name)
      expect(anchor.querySelector('svg')).not.toBeNull()
      expect(within(anchor).getByText(name)).toHaveClass('sr-only')
      expect(anchor).not.toHaveAttribute('aria-expanded')
    }
    const docs = link('Documentation, opens in a new tab')
    expect(docs.textContent).toBe('')
    expect(docs.querySelector('svg')).not.toBeNull()
    expect(within(screen.getByRole('list', { name: 'Community' })).getAllByRole('link')).toHaveLength(4)
  })

  it('shows the main icon rail on chat pages and expands when clicking the active section', () => {
    const onExpand = vi.fn()
    mocks.pathname = '/room/room-1'
    render(<PortalSidebar onClose={onClose} collapsed onExpand={onExpand} />)

    expect(screen.queryByRole('region', { name: 'History' })).toBeNull()
    expect(current()).toEqual(['Chat'])

    // Clicking another section navigates normally without expanding.
    expect(click(link('Permissions'))).toBe(false)
    expect(onExpand).not.toHaveBeenCalled()

    // Clicking the current expandable section stays on the page and requests expand.
    expect(click(link('Chat'))).toBe(true)
    expect(onExpand).toHaveBeenCalledTimes(1)
  })

  it('expands when clicking the current section with sub-pages while collapsed', () => {
    const onExpand = vi.fn()
    mocks.pathname = '/settings/system'
    render(<PortalSidebar onClose={onClose} collapsed onExpand={onExpand} />)

    expect(link('Settings')).toHaveAttribute('data-stays')
    expect(click(link('Settings'))).toBe(true)
    expect(onExpand).toHaveBeenCalledTimes(1)
  })
})
