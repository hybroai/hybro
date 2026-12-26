import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { NavUser } from '@/components/nav-user'

const mocks = vi.hoisted(() => ({
  fullName: 'Alex Morgan',
  signOut: vi.fn(),
  openSettings: vi.fn(),
  setTheme: vi.fn(),
}))

vi.mock('@/lib/auth', () => ({
  useUser: () => ({ user: { id: 'owner', fullName: mocks.fullName, primaryEmailAddress: { emailAddress: 'alex@example.com' } } }),
  useAuthClient: () => ({ signOut: mocks.signOut }),
}))
vi.mock('@/components/settings/settings-dialog-provider', () => ({ useSettingsDialog: () => ({ openSettings: mocks.openSettings }) }))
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

  it('closes the phone menu before it opens the account window', async () => {
    const user = await openMenu()
    await user.click(screen.getByRole('menuitem', { name: 'Account' }))
    expect(onClose).toHaveBeenCalledOnce()
    expect(mocks.openSettings).toHaveBeenCalledOnce()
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
})
