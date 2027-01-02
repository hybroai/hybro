import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { NavUser } from '@/components/nav-user'

const mocks = vi.hoisted(() => ({
  fullName: 'Alex Morgan',
  signOut: vi.fn(),
  path: '/',
  setTheme: vi.fn(),
}))

vi.mock('@/lib/auth', () => ({
  useUser: () => ({ user: { id: 'owner', fullName: mocks.fullName, primaryEmailAddress: { emailAddress: 'alex@example.com' } } }),
  useAuthClient: () => ({ signOut: mocks.signOut }),
}))
vi.mock('next/navigation', () => ({ usePathname: () => mocks.path }))
vi.mock('next-themes', () => ({ useTheme: () => ({ theme: 'dark', setTheme: mocks.setTheme }) }))

const onClose = vi.fn()

async function openMenu() {
  const user = userEvent.setup()
  render(<NavUser onClose={onClose} />)
  await user.click(screen.getByRole('button', { name: /Account menu/ }))
  return user
}

beforeEach(() => {
  vi.clearAllMocks()
  mocks.fullName = 'Alex Morgan'
  mocks.path = '/'
})
afterEach(cleanup)

describe('NavUser', () => {
  it.each([['Alex Morgan', 'AM'], ['alex', 'A'], ['Alex van Morgan', 'AV']])('shows the initials of %s as %s', (fullName, initials) => {
    mocks.fullName = fullName
    render(<NavUser onClose={onClose} />)
    const button = screen.getByRole('button', { name: `${fullName} Owner Account menu` })
    expect(button).toHaveTextContent(new RegExp(`^${initials}`))
  })

  it('has Account, Theme and Sign out, and does not repeat the email', async () => {
    await openMenu()
    expect(screen.getAllByRole('menuitem').map(item => item.textContent)).toEqual(['Account', 'Theme', 'Sign out'])
    expect(screen.queryByText('alex@example.com')).toBeNull()
  })

  it('links to the account page, and closes itself and the phone menu', async () => {
    const user = await openMenu()
    const account = screen.getByRole('menuitem', { name: 'Account' })
    expect(account).toHaveAttribute('href', '/account')
    account.addEventListener('click', event => event.preventDefault())
    await user.click(account)
    await waitFor(() => expect(onClose).toHaveBeenCalledOnce())
    expect(screen.queryByRole('menu')).toBeNull()
  })

  it('closes both menus also when something else stopped the click', async () => {
    const user = await openMenu()
    const stop = (event: Event) => event.preventDefault()
    document.addEventListener('click', stop, { capture: true })
    await user.click(screen.getByRole('menuitem', { name: 'Account' }))
    document.removeEventListener('click', stop, { capture: true })
    await waitFor(() => expect(onClose).toHaveBeenCalledOnce())
    expect(screen.queryByRole('menu')).toBeNull()
  })

  it.each(['Owner', ' owner '])('says Owner once for the name %j', fullName => {
    mocks.fullName = fullName
    render(<NavUser onClose={onClose} />)
    expect(screen.getByRole('button', { name: 'Owner Account menu' })).toBeInTheDocument()
  })

  it('marks the owner on the account page', () => {
    mocks.path = '/account'
    render(<NavUser onClose={onClose} />)
    expect(screen.getByRole('button')).toHaveAttribute('aria-current', 'page')
  })

  it('sets one of three themes', async () => {
    const user = await openMenu()
    screen.getByRole('menuitem', { name: 'Theme' }).focus()
    await user.keyboard('{ArrowRight}')
    const themes = await screen.findAllByRole('menuitemradio')
    expect(themes.map(theme => theme.textContent)).toEqual(['Light', 'Dark', 'System'])
    expect(themes[1]).toBeChecked()
    themes[0]!.focus()
    await user.keyboard('{Enter}')
    expect(mocks.setTheme).toHaveBeenCalledWith('light')
  })

  it('signs out', async () => {
    const user = await openMenu()
    await user.click(screen.getByRole('menuitem', { name: 'Sign out' }))
    expect(mocks.signOut).toHaveBeenCalledOnce()
    expect(onClose).not.toHaveBeenCalled()
  })

  it('shows only the avatar in collapsed mode and opens the menu', async () => {
    const user = userEvent.setup()
    render(<NavUser onClose={onClose} collapsed />)
    const button = screen.getByRole('button', { name: 'Alex Morgan Owner Account menu' })
    expect(button.querySelector('svg')).toBeNull()
    expect(button.querySelector('.sr-only')).not.toBeNull()
    await user.click(button)
    expect(screen.getAllByRole('menuitem').map(item => item.textContent)).toEqual(['Account', 'Theme', 'Sign out'])
  })
})
