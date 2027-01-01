import type React from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { PortalFrame } from '@/components/portal/portal-frame'

const mocks = vi.hoisted(() => ({ phone: true }))

vi.mock('next/navigation', () => ({ usePathname: () => '/' }))
vi.mock('next/link', () => ({
  default: ({ children, onClick, ...props }: React.ComponentProps<'a'> & { prefetch?: boolean }) => (
    <a {...{ ...props, prefetch: undefined }} onClick={event => { onClick?.(event); event.preventDefault() }}>{children}</a>
  ),
}))
vi.mock('@/hooks/use-mobile', () => ({ useIsMobile: () => mocks.phone }))
vi.mock('@/lib/auth', () => ({ useUser: () => ({ user: { id: 'owner', fullName: 'Alex Morgan' } }) }))
vi.mock('@/hooks/useRoomHistory', () => ({ useRoomHistory: () => ({ data: { items: [] } }) }))
vi.mock('@/hooks/useSessions', () => ({ useSessions: () => ({ data: { sessions: [] } }), waitingOnOwnerCount: () => 0 }))
vi.mock('@/components/portal/console-search', () => ({ ConsoleSearch: () => <button type="button">Search</button> }))
vi.mock('@/components/nav-user', () => ({ NavUser: () => null }))
vi.mock('@/components/notifications/notifications-bell', () => ({ NotificationsBell: () => <button type="button">Notifications</button> }))

beforeEach(() => { mocks.phone = true })
afterEach(cleanup)

const renderFrame = () => render(<PortalFrame><h1>A page</h1></PortalFrame>)

describe('PortalFrame', () => {
  it('has the top bar, one menu and one main part on a wide screen', () => {
    mocks.phone = false
    renderFrame()
    const logo = within(screen.getByRole('banner')).getByRole('link', { name: 'Hybro, go to Overview' })
    expect(logo).toHaveAttribute('href', '/')
    expect(logo).toHaveTextContent('HYBRO')
    // After the logo and before the menu, also for the keyboard.
    const search = within(screen.getByRole('banner')).getByRole('button', { name: 'Search' })
    const bell = within(screen.getByRole('banner')).getByRole('button', { name: 'Notifications' })
    expect(logo.compareDocumentPosition(search) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    expect(search.compareDocumentPosition(bell) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    expect(bell.compareDocumentPosition(screen.getByRole('navigation', { name: 'Console' })) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    expect(logo.querySelector('svg')).toHaveAttribute('aria-hidden', 'true')
    expect(within(logo).getByText('HY')).toHaveClass('text-hybro-hy')
    expect(within(logo).getByText('BRO')).toHaveClass('text-hybro-bro')
    expect(screen.getAllByRole('navigation', { name: 'Console' })).toHaveLength(1)
    expect(within(screen.getByRole('main')).getByRole('heading', { name: 'A page' })).toBeInTheDocument()
  })

  it('opens the menu from its button on a phone, and a page closes it', async () => {
    const user = userEvent.setup()
    renderFrame()
    expect(screen.queryByRole('navigation', { name: 'Console' })).toBeNull()
    const button = screen.getByRole('button', { name: 'Menu' })
    expect(button).toHaveAttribute('aria-expanded', 'false')
    await user.click(button)
    expect(button).toHaveAttribute('aria-expanded', 'true')
    const menu = within(screen.getByRole('dialog', { name: 'Menu' }))

    await user.click(menu.getByRole('link', { name: 'Settings' }))
    expect(button).toHaveAttribute('aria-expanded', 'true')
    await user.click(menu.getByRole('link', { name: 'Permissions' }))
    expect(button).toHaveAttribute('aria-expanded', 'false')
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    expect(button).toHaveFocus()
  })

  it('stays closed when a wide window becomes narrow again', async () => {
    const user = userEvent.setup()
    const { rerender } = renderFrame()
    await user.click(screen.getByRole('button', { name: 'Menu' }))
    for (const phone of [false, true]) {
      mocks.phone = phone
      rerender(<PortalFrame><h1>A page</h1></PortalFrame>)
    }
    expect(screen.queryByRole('dialog')).toBeNull()
  })
})
