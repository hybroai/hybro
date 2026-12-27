import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { AccountPage } from '@/components/account/account-page'
import { ApiError } from '@/lib/api-client'
import type { BrowserSession } from '@/lib/api/account'

const mocks = vi.hoisted(() => ({
  updateProfile: vi.fn(), changePassword: vi.fn(), listBrowsers: vi.fn(), revokeBrowser: vi.fn(),
  refresh: vi.fn(), success: vi.fn(), error: vi.fn(),
  user: { id: 'owner', fullName: 'Ada', primaryEmailAddress: { emailAddress: 'ada@example.com' } },
}))
vi.mock('@/lib/api/account', async importOriginal => ({
  ...(await importOriginal<typeof import('@/lib/api/account')>()),
  updateProfile: mocks.updateProfile, changePassword: mocks.changePassword, listBrowsers: mocks.listBrowsers, revokeBrowser: mocks.revokeBrowser,
}))
vi.mock('@/lib/auth', async importOriginal => ({
  ...(await importOriginal<typeof import('@/lib/auth')>()),
  useAuthRefresh: () => mocks.refresh,
  useUser: () => ({ isLoaded: true, isSignedIn: true, user: mocks.user }),
}))
vi.mock('sonner', () => ({ toast: { success: mocks.success, error: mocks.error } }))

const MAC = 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) Chrome/140.0 Safari/537.36'
const IPHONE = 'Mozilla/5.0 (iPhone; CPU iPhone OS 26_0 like Mac OS X) Version/26.0 Safari/604.1'
const WINDOWS = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) Firefox/140.0'
const browser = (id: string, user_agent: string, last_used_at: string, created_at: string, current = false): BrowserSession => ({ id, user_agent, last_used_at, created_at, current })
const ME = browser('b-1', MAC, '2026-12-26T11:00:00', '2026-12-02T10:00:00', true)
const PHONE = browser('b-2', IPHONE, '2026-12-25T23:00:00', '2026-12-09T10:00:00')
const OFFICE = browser('b-3', WINDOWS, '2026-12-14T10:00:00', '2025-11-28T10:00:00')
const refused = (status: number, code: string, message: string) => new ApiError(status, 'refused', { detail: { code, message } })

/** The backend's list, which a sign-out makes shorter. */
let signedIn: BrowserSession[]

function open() {
  render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><AccountPage /></QueryClientProvider>)
}
const type = (label: string, value: string) => fireEvent.change(screen.getByLabelText(label), { target: { value } })
const click = (name: string) => fireEvent.click(screen.getByRole('button', { name }))
const rows = async () => within(await screen.findByRole('list', { name: 'Signed-in browsers' })).getAllByRole('listitem')
const asked = () => mocks.revokeBrowser.mock.calls.map(([id]) => id)

beforeEach(() => {
  vi.resetAllMocks()
  vi.useFakeTimers({ now: new Date('2026-12-26T12:00:00'), toFake: ['Date'] })
  signedIn = [ME, PHONE, OFFICE]
  mocks.listBrowsers.mockImplementation(async () => ({ items: signedIn }))
  mocks.revokeBrowser.mockImplementation(async (id: string) => { signedIn = signedIn.filter(item => item.id !== id) })
})
afterEach(() => {
  cleanup()
  vi.useRealTimers()
})

describe('Profile', () => {
  it('saves a changed name, without the spaces around it', async () => {
    mocks.updateProfile.mockResolvedValue({})
    open()
    expect(screen.getByRole('heading', { name: 'Account' })).toBeInTheDocument()
    const save = screen.getByRole('button', { name: 'Save' })
    expect(save).toHaveAttribute('aria-disabled', 'true')
    fireEvent.click(save)
    type('Name', ' Ada L ')
    expect(save).toHaveAttribute('aria-disabled', 'false')
    fireEvent.click(save)
    await waitFor(() => expect(mocks.success).toHaveBeenCalledWith('Saved.'))
    expect(mocks.updateProfile.mock.calls).toEqual([[{ name: 'Ada L', email: 'ada@example.com' }]])
    expect(mocks.refresh).toHaveBeenCalledOnce()
    expect(screen.getByLabelText('Name')).toHaveValue('Ada L')
  })

  it('says below the field what is wrong', () => {
    open()
    expect(screen.getByLabelText('Name')).toHaveAttribute('maxlength', '200')
    expect(screen.getByLabelText('Email')).toHaveAccessibleDescription('You sign in with this email.')
    type('Name', '  ')
    type('Email', 'ada@example')
    click('Save')
    expect(screen.getByLabelText('Name')).toHaveAccessibleDescription('Enter a name.')
    expect(screen.getByLabelText('Email')).toHaveAccessibleDescription('Enter an email address, such as you@example.com.')
    expect(mocks.updateProfile).not.toHaveBeenCalled()
    type('Name', 'Ada L')
    expect(screen.getByLabelText('Name')).not.toHaveAttribute('aria-invalid', 'true')
  })

  it('keeps what was typed when the save fails', async () => {
    mocks.updateProfile.mockRejectedValue(new Error('network'))
    open()
    type('Name', 'Ada L')
    click('Save')
    expect(await screen.findByRole('alert')).toHaveTextContent('Your profile could not be saved. Try again.')
    expect(screen.getByLabelText('Name')).toHaveValue('Ada L')
  })
})

describe('Password', () => {
  async function openWindow(now = 'old-fixture-pw', next = 'new-fixture-pw', again = next) {
    open()
    await rows()
    click('Change password')
    type('Current password', now)
    type('New password', next)
    type('New password again', again)
    fireEvent.submit(screen.getByLabelText('New password').closest('form')!)
  }

  it('sends the current and the new one, closes and loads the browsers again', async () => {
    mocks.changePassword.mockImplementation(async () => { signedIn = [ME] })
    await openWindow()
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    expect(mocks.changePassword).toHaveBeenCalledWith({ current_password: 'old-fixture-pw', new_password: 'new-fixture-pw' })
    expect(mocks.success).toHaveBeenCalledWith('Password changed. Every other browser is signed out.')
    await waitFor(async () => expect(await rows()).toHaveLength(1))
    expect(screen.getByRole('button', { name: 'Change password' })).toHaveFocus()
    click('Change password')
    expect(screen.getByLabelText('Current password')).toHaveValue('')
  })

  it('says below each field what is wrong, and sends nothing', async () => {
    await openWindow('', 'short', 'other')
    expect(screen.getByLabelText('Current password')).toHaveAccessibleDescription('Enter your current password.')
    expect(screen.getByLabelText('New password')).toHaveAccessibleDescription('The new password needs at least 8 characters.')
    expect(screen.getByLabelText('New password again')).toHaveAccessibleDescription('The two new passwords are not the same.')
    expect(mocks.changePassword).not.toHaveBeenCalled()
  })

  it('says it in its own words when the current one is wrong', async () => {
    mocks.changePassword.mockRejectedValue(refused(401, 'invalid_credentials', 'The email or the password is wrong.'))
    await openWindow()
    await waitFor(() => expect(screen.getByLabelText('Current password')).toHaveAccessibleDescription('This is not your current password.'))
    expect(screen.getByLabelText('New password')).toHaveValue('new-fixture-pw')
  })

  it("shows the backend's sentence for another refusal", async () => {
    mocks.changePassword.mockRejectedValue(refused(429, 'too_many_attempts', 'Too many attempts. Wait a minute.'))
    await openWindow()
    expect(await screen.findByRole('alert')).toHaveTextContent('Too many attempts. Wait a minute.')
  })
})

describe('Signed-in browsers', () => {
  it('names each browser, and this one has no button', async () => {
    open()
    const [me, phone, office] = await rows()
    expect(me).toHaveTextContent('Chrome on MacSigned in Dec 2This browser')
    expect(within(me).queryByRole('button')).not.toBeInTheDocument()
    expect(within(me).getByText('Chrome on Mac')).toHaveAttribute('title', MAC)
    expect(phone).toHaveTextContent('Safari on iPhoneLast used yesterday, signed in Dec 9')
    // Two browsers can have the same name.
    expect(within(phone).getByRole('button')).toHaveAccessibleDescription('Last used yesterday, signed in Dec 9')
    expect(office).toHaveTextContent('Firefox on WindowsLast used Dec 14, signed in Nov 28, 2025')
  })

  it('signs one out, and the focus goes to the heading', async () => {
    open()
    await rows()
    click('Sign out Safari on iPhone')
    await waitFor(async () => expect(await rows()).toHaveLength(2))
    expect(asked()).toEqual(['b-2'])
    expect(mocks.success).toHaveBeenCalledWith('Safari on iPhone is signed out.')
    expect(screen.getByRole('heading', { name: 'Signed-in browsers' })).toHaveFocus()
    expect(screen.queryByRole('button', { name: 'Sign out all others' })).not.toBeInTheDocument()
  })

  it('counts one that is already gone as signed out, and says when it did not work', async () => {
    open()
    await rows()
    mocks.revokeBrowser.mockRejectedValueOnce(new Error('network'))
    click('Sign out Safari on iPhone')
    await waitFor(() => expect(mocks.error).toHaveBeenCalledWith('Safari on iPhone could not be signed out. Try again.'))
    mocks.revokeBrowser.mockRejectedValueOnce(refused(404, 'not_found', 'Unknown browser.'))
    click('Sign out Safari on iPhone')
    await waitFor(() => expect(mocks.success).toHaveBeenCalledWith('Safari on iPhone is signed out.'))
  })

  async function signOutOthers(meanwhile = () => {}) {
    open()
    await rows()
    meanwhile()
    click('Sign out all others')
    const question = within(screen.getByRole('alertdialog', { name: 'Sign out all others?' }))
    expect(question.getByText('This signs out 2 browsers. You stay signed in here.')).toBeInTheDocument()
    expect(asked()).toEqual([])
    fireEvent.click(question.getByRole('button', { name: 'Sign out' }))
    await waitFor(() => expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument())
  }

  it('signs all others out after a question, and never this one', async () => {
    mocks.revokeBrowser.mockRejectedValueOnce(refused(404, 'not_found', 'Unknown browser.'))
    await signOutOthers()
    expect(asked()).toEqual(['b-2', 'b-3'])
    expect(mocks.success).toHaveBeenCalledWith('Every other browser is signed out.')
    expect(screen.getByRole('heading', { name: 'Signed-in browsers' })).toHaveFocus()
  })

  it('also signs out a browser that came after the list was read', async () => {
    await signOutOthers(() => { signedIn = [...signedIn, browser('b-4', WINDOWS, '2026-12-26T11:59:00', '2026-12-26T11:59:00')] })
    expect(asked()).toEqual(['b-2', 'b-3', 'b-4'])
    expect(await rows()).toHaveLength(1)
  })

  it('stops at a failure, says so and shows who is still signed in', async () => {
    signedIn = [ME, OFFICE, PHONE]
    mocks.revokeBrowser
      .mockImplementationOnce(async (id: string) => { signedIn = signedIn.filter(item => item.id !== id) })
      .mockRejectedValueOnce(new Error('network'))
    await signOutOthers()
    expect(mocks.error).toHaveBeenCalledWith('Only 1 of 2 browsers could be signed out. Try again.')
    expect(mocks.success).not.toHaveBeenCalled()
    await waitFor(async () => expect((await rows()).map(row => row.textContent)).toEqual([expect.stringContaining('This browser'), expect.stringContaining('iPhone')]))
  })

  it('can try again when the list does not load', async () => {
    mocks.listBrowsers.mockRejectedValue(refused(503, 'account_unavailable', 'The account store is unavailable.'))
    open()
    expect(screen.getByText('Loading…')).toBeInTheDocument()
    expect(await screen.findByRole('alert')).toHaveTextContent('The account store is unavailable.')
    mocks.listBrowsers.mockResolvedValue({ items: signedIn })
    click('Try again')
    expect(await rows()).toHaveLength(3)
  })
})
