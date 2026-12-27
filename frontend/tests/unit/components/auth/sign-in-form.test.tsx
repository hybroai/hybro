import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import React from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const signIn = vi.fn()
const setupOwner = vi.fn()
const getAuthStatus = vi.fn()
const assign = vi.fn()
vi.mock('@/lib/api/account', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api/account')>()),
  signIn: (...args: unknown[]) => signIn(...args),
  setupOwner: (...args: unknown[]) => setupOwner(...args),
  getAuthStatus: (...args: unknown[]) => getAuthStatus(...args),
}))
vi.mock('@/lib/navigation', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/navigation')>()),
  goTo: (url: string) => assign(url),
}))

beforeEach(() => {
  vi.clearAllMocks()
  getAuthStatus.mockResolvedValue({ account_exists: false, owner: null })
  window.location.hash = ''
})
afterEach(cleanup)

function fill(label: RegExp, value: string) {
  fireEvent.change(screen.getByLabelText(label), { target: { value } })
}

/** Renders the setup page and waits until it knows whether the account exists. */
async function renderSetup() {
  const { SetupForm } = await import('@/components/auth/setup-form')
  render(<SetupForm />)
  await waitFor(() => expect(screen.queryByLabelText('Loading')).not.toBeInTheDocument())
}

describe('SignInForm', () => {
  it('signs in and returns to the page that asked', async () => {
    signIn.mockResolvedValue({})
    const { SignInForm } = await import('@/components/auth/sign-in-form')
    render(<SignInForm redirectUrl="/sessions" />)
    fill(/^Email/, 'ada@example.com')
    fill(/^Password/, 'fixture-password')
    fireEvent.click(screen.getByRole('button', { name: 'Sign in' }))
    await waitFor(() => expect(assign).toHaveBeenCalledWith('/sessions'))
    expect(signIn).toHaveBeenCalledWith('ada@example.com', 'fixture-password')
  })

  it('never redirects to another site', async () => {
    signIn.mockResolvedValue({})
    const { SignInForm } = await import('@/components/auth/sign-in-form')
    render(<SignInForm redirectUrl="//evil.example/x" />)
    fill(/^Email/, 'ada@example.com')
    fill(/^Password/, 'fixture-password')
    fireEvent.click(screen.getByRole('button', { name: 'Sign in' }))
    await waitFor(() => expect(assign).toHaveBeenCalledWith('/'))
  })

  it('shows the refusal and keeps the email', async () => {
    const { ApiError } = await import('@/lib/api-client')
    signIn.mockRejectedValue(new ApiError(401, 'x', { detail: { code: 'invalid_credentials', message: 'The email or the password is wrong.' } }))
    const { SignInForm } = await import('@/components/auth/sign-in-form')
    render(<SignInForm redirectUrl="/" />)
    fill(/^Email/, 'ada@example.com')
    fill(/^Password/, 'wrong-fixture')
    fireEvent.click(screen.getByRole('button', { name: 'Sign in' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('The email or the password is wrong.')
    expect(screen.getByLabelText(/^Email/)).toHaveValue('ada@example.com')
    expect(assign).not.toHaveBeenCalled()
  })
})

describe('a browser that stores nothing', () => {
  it.each(['sign-in', 'setup'])('gets the reason on the %s page, which stays open', async (page) => {
    const { BrowserStorageRefused } = await import('@/lib/browser-token')
    signIn.mockRejectedValue(new BrowserStorageRefused())
    setupOwner.mockRejectedValue(new BrowserStorageRefused())
    if (page === 'sign-in') {
      const { SignInForm } = await import('@/components/auth/sign-in-form')
      render(<SignInForm redirectUrl="/" />)
    } else {
      window.location.hash = '#fixture-code'
      await renderSetup()
      fill(/^Name/, 'Ada')
      fill(/^Confirm password/, 'fixture-password')
    }
    fill(/^Email/, 'ada@example.com')
    fill(/^Password/, 'fixture-password')
    fireEvent.click(screen.getByRole('button', { name: page === 'sign-in' ? 'Sign in' : 'Create account' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('Your browser did not let Hybro save the sign-in.')
    expect(assign).not.toHaveBeenCalled()
  })
})

describe('SetupForm', () => {
  it('reads the code from the fragment and creates the owner', async () => {
    window.location.hash = '#fixture-code'
    setupOwner.mockResolvedValue({})
    await renderSetup()
    fill(/^Name/, 'Ada')
    fill(/^Email/, 'ada@example.com')
    fill(/^Password/, 'fixture-password')
    fill(/^Confirm password/, 'fixture-password')
    fireEvent.click(screen.getByRole('button', { name: 'Create account' }))
    await waitFor(() => expect(assign).toHaveBeenCalledWith('/'))
    expect(setupOwner).toHaveBeenCalledWith({
      code: 'fixture-code', name: 'Ada', email: 'ada@example.com', password: 'fixture-password',
    })
  })

  it('without a code, asks for the setup link instead of the account form', async () => {
    await renderSetup()
    expect(screen.getByText('Open your setup link')).toBeInTheDocument()
    expect(screen.getByText(/prints a new link and replaces the earlier one/)).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Create account' })).not.toBeInTheDocument()
  })

  it('uses a pasted setup link as the code', async () => {
    setupOwner.mockResolvedValue({})
    await renderSetup()
    fill(/^Setup link/, 'http://localhost:3100/setup#pasted-code')
    fireEvent.click(screen.getByRole('button', { name: 'Continue' }))
    expect(screen.getByText('Create your owner account')).toBeInTheDocument()
    expect(window.location.hash).toBe('#pasted-code')
    fill(/^Name/, 'Ada')
    fill(/^Email/, 'ada@example.com')
    fill(/^Password/, 'fixture-password')
    fill(/^Confirm password/, 'fixture-password')
    fireEvent.click(screen.getByRole('button', { name: 'Create account' }))
    await waitFor(() => expect(setupOwner).toHaveBeenCalledWith({
      code: 'pasted-code', name: 'Ada', email: 'ada@example.com', password: 'fixture-password',
    }))
  })

  it('sends the code currently in the fragment after a paste', async () => {
    setupOwner.mockResolvedValue({})
    await renderSetup()
    fill(/^Setup link/, 'http://localhost:3100/setup#old-code')
    fireEvent.click(screen.getByRole('button', { name: 'Continue' }))
    window.location.hash = '#new-code'
    window.dispatchEvent(new HashChangeEvent('hashchange'))
    fill(/^Name/, 'Ada')
    fill(/^Email/, 'ada@example.com')
    fill(/^Password/, 'fixture-password')
    fill(/^Confirm password/, 'fixture-password')
    fireEvent.click(screen.getByRole('button', { name: 'Create account' }))
    await waitFor(() => expect(setupOwner).toHaveBeenCalledWith({
      code: 'new-code', name: 'Ada', email: 'ada@example.com', password: 'fixture-password',
    }))
  })

  it('accepts a bare code and drops trailing punctuation', async () => {
    setupOwner.mockResolvedValue({})
    await renderSetup()
    fill(/^Setup link/, 'bare-code.')
    fireEvent.click(screen.getByRole('button', { name: 'Continue' }))
    expect(window.location.hash).toBe('#bare-code')
    fill(/^Name/, 'Ada')
    fill(/^Email/, 'ada@example.com')
    fill(/^Password/, 'fixture-password')
    fill(/^Confirm password/, 'fixture-password')
    fireEvent.click(screen.getByRole('button', { name: 'Create account' }))
    await waitFor(() => expect(setupOwner).toHaveBeenCalledWith({
      code: 'bare-code', name: 'Ada', email: 'ada@example.com', password: 'fixture-password',
    }))
  })

  it('reads the setup url from the three lines the terminal prints', async () => {
    await renderSetup()
    fill(/^Setup link/, [
      'Create the owner account by opening this link:',
      'http://localhost:3000/setup#terminal-code',
      'This is a new link. It replaces any earlier one, works once, and expires in 24 hours.',
    ].join('\n'))
    fireEvent.click(screen.getByRole('button', { name: 'Continue' }))
    expect(screen.getByText('Create your owner account')).toBeInTheDocument()
    expect(window.location.hash).toBe('#terminal-code')
  })

  it('returns to the paste field when the setup link is no longer valid', async () => {
    const { ApiError } = await import('@/lib/api-client')
    window.location.hash = '#old-code'
    setupOwner.mockRejectedValue(new ApiError(403, 'forbidden', {
      detail: { code: 'invalid_setup_code', message: 'This setup link is no longer valid.' },
    }))
    await renderSetup()
    fill(/^Name/, 'Ada')
    fill(/^Email/, 'ada@example.com')
    fill(/^Password/, 'fixture-password')
    fill(/^Confirm password/, 'fixture-password')
    fireEvent.click(screen.getByRole('button', { name: 'Create account' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('This setup link is no longer valid.')
    expect(screen.getByText('Open your setup link')).toBeInTheDocument()
    expect(window.location.hash).toBe('')
    expect(assign).not.toHaveBeenCalled()
  })

  it('drops the refusal when a new link is opened in the address bar', async () => {
    const { ApiError } = await import('@/lib/api-client')
    window.location.hash = '#old-code'
    setupOwner.mockRejectedValue(new ApiError(403, 'forbidden', {
      detail: { code: 'invalid_setup_code', message: 'This setup link is no longer valid.' },
    }))
    await renderSetup()
    fill(/^Name/, 'Ada')
    fill(/^Email/, 'ada@example.com')
    fill(/^Password/, 'fixture-password')
    fill(/^Confirm password/, 'fixture-password')
    fireEvent.click(screen.getByRole('button', { name: 'Create account' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('This setup link is no longer valid.')
    window.location.hash = '#new-code'
    window.dispatchEvent(new HashChangeEvent('hashchange'))
    expect(await screen.findByText('Create your owner account')).toBeInTheDocument()
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  })

  it('continues when Enter is pressed in the paste field', async () => {
    await renderSetup()
    const field = screen.getByLabelText(/^Setup link/)
    fill(/^Setup link/, 'http://localhost:3100/setup#enter-code')
    fireEvent.keyDown(field, { key: 'Enter' })
    expect(screen.getByText('Create your owner account')).toBeInTheDocument()
    expect(window.location.hash).toBe('#enter-code')
  })

  it('returns to the paste field from the account form', async () => {
    window.location.hash = '#fixture-code'
    await renderSetup()
    fireEvent.click(screen.getByRole('button', { name: 'Use another link' }))
    expect(screen.getByText('Open your setup link')).toBeInTheDocument()
    expect(window.location.hash).toBe('')
  })

  it('refuses a link that has no setup code', async () => {
    await renderSetup()
    fill(/^Setup link/, 'http://localhost:3100/setup')
    fireEvent.click(screen.getByRole('button', { name: 'Continue' }))
    expect(screen.getByText(/no setup code/)).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Create account' })).not.toBeInTheDocument()
  })

  it('with several administrators to choose from, points to hybro owner create', async () => {
    const { ApiError } = await import('@/lib/api-client')
    window.location.hash = '#fixture-code'
    setupOwner.mockRejectedValue(new ApiError(409, 'conflict', {
      detail: {
        code: 'owner_id_required',
        message: 'Choose which administrator the owner account takes over.',
        choices: ['user_a', 'user_b'],
      },
    }))
    await renderSetup()
    fill(/^Name/, 'Ada')
    fill(/^Email/, 'ada@example.com')
    fill(/^Password/, 'fixture-password')
    fill(/^Confirm password/, 'fixture-password')
    fireEvent.click(screen.getByRole('button', { name: 'Create account' }))
    const alert = await screen.findByRole('alert')
    expect(alert).toHaveTextContent('hybro owner create --name <name> --email <email> --owner-id <id>')
    expect(alert).toHaveTextContent('user_a, user_b')
    expect(assign).not.toHaveBeenCalled()
  })

  it('does not send mismatched passwords', async () => {
    window.location.hash = '#fixture-code'
    await renderSetup()
    fill(/^Name/, 'Ada')
    fill(/^Email/, 'ada@example.com')
    fill(/^Password/, 'fixture-password')
    fill(/^Confirm password/, 'other-fixture')
    expect(screen.getByRole('button', { name: 'Create account' })).toBeDisabled()
  })

  it.each(['#used-code', ''])('with an owner account, says the link is over and offers sign-in (fragment "%s")', async (hash) => {
    window.location.hash = hash
    getAuthStatus.mockResolvedValue({ account_exists: true, owner: null })
    await renderSetup()
    expect(screen.getByText(/This link can no longer be used/)).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Sign in' })).toHaveAttribute('href', '/sign-in')
    expect(screen.queryByRole('textbox')).not.toBeInTheDocument()
    expect(setupOwner).not.toHaveBeenCalled()
  })

  it('offers sign-in when the account was created while the form was open', async () => {
    const { ApiError } = await import('@/lib/api-client')
    window.location.hash = '#fixture-code'
    setupOwner.mockRejectedValue(new ApiError(409, 'conflict', {
      detail: { code: 'account_exists', message: 'The owner account already exists.' },
    }))
    await renderSetup()
    fill(/^Name/, 'Ada')
    fill(/^Email/, 'ada@example.com')
    fill(/^Password/, 'fixture-password')
    fill(/^Confirm password/, 'fixture-password')
    fireEvent.click(screen.getByRole('button', { name: 'Create account' }))
    expect(await screen.findByRole('link', { name: 'Sign in' })).toHaveAttribute('href', '/sign-in')
    expect(screen.queryByRole('button', { name: 'Create account' })).not.toBeInTheDocument()
  })

  it('shows the form when the account status cannot be read', async () => {
    window.location.hash = '#fixture-code'
    getAuthStatus.mockRejectedValue(new Error('unreachable'))
    await renderSetup()
    expect(screen.getByText('Create your owner account')).toBeInTheDocument()
  })
})
