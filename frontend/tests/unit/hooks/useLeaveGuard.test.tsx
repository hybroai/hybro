import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { useLeaveGuard } from '@/hooks/useLeaveGuard'

const router = vi.hoisted(() => ({ replace: vi.fn() }))
vi.mock('next/navigation', () => ({ useRouter: () => router }))

const clicked = vi.fn()

function Form({ dirty }: { dirty: boolean }) {
  const [leave, stay] = useLeaveGuard(dirty)
  return (
    <>
      <a href="/elsewhere?tab=done#top" onClick={clicked}><span>Sessions</span></a>
      <a href="/settings/configuration">General</a>
      <a href="/settings/model-provider" data-stays="">Settings</a>
      <a href="/docs" target="_blank" rel="noreferrer">New tab</a>
      <a href="https://hybro.ai/docs">Other site</a>
      {leave ? <div role="alertdialog"><button onClick={stay}>Stay</button><button onClick={leave}>Leave</button></div> : null}
    </>
  )
}

const question = () => screen.queryByRole('alertdialog')
/** Clicks, and says whether something stopped the browser from following the link. */
const follow = (name: string, init?: MouseEventInit) => {
  // jsdom cannot follow links; this stops it after the guard has decided.
  let stopped = false
  document.addEventListener('click', event => {
    stopped = event.defaultPrevented
    event.preventDefault()
  }, { once: true })
  fireEvent.click(screen.getByText(name), init)
  return stopped
}
const unloadStopped = () => !window.dispatchEvent(new Event('beforeunload', { cancelable: true }))

let go: ReturnType<typeof vi.spyOn>
let back: ReturnType<typeof vi.spyOn>
let push: ReturnType<typeof vi.spyOn>

beforeEach(() => {
  window.history.replaceState({ page: 1 }, '', '/settings/configuration')
  go = vi.spyOn(window.history, 'go').mockImplementation(() => {})
  back = vi.spyOn(window.history, 'back').mockImplementation(() => {})
  push = vi.spyOn(window.history, 'pushState')
  vi.spyOn(window, 'scrollTo').mockImplementation(() => {})
  router.replace.mockReset()
  clicked.mockReset()
})
afterEach(() => {
  cleanup()
  vi.useRealTimers()
  vi.restoreAllMocks()
})

describe('useLeaveGuard', () => {
  it('does nothing while nothing is unsaved', () => {
    render(<Form dirty={false} />)
    expect(follow('Sessions')).toBe(false)
    expect(question()).toBeNull()
    expect(unloadStopped()).toBe(false)
    expect(push).not.toHaveBeenCalled()
    expect(back).not.toHaveBeenCalled()
  })

  it('asks at a link, whose own handlers still run, and goes there on Leave', () => {
    render(<Form dirty />)
    expect(follow('Sessions')).toBe(true)
    expect(clicked).toHaveBeenCalledTimes(1)
    fireEvent.click(screen.getByText('Stay'))
    expect(question()).toBeNull()
    expect(router.replace).not.toHaveBeenCalled()

    follow('Sessions')
    fireEvent.click(screen.getByText('Leave'))
    expect(router.replace).toHaveBeenCalledWith('/elsewhere?tab=done#top')
    expect(question()).toBeNull()
    // The browser does not ask a second time.
    expect(unloadStopped()).toBe(false)
  })

  it.each([
    ['another site', 'Other site', {}],
    ['a link that opens a new tab', 'New tab', {}],
    ['a click with a modifier key', 'Sessions', { metaKey: true }],
    ['a menu entry that only folds', 'Settings', {}],
  ])('lets %s pass', (_what, name, init) => {
    render(<Form dirty />)
    expect(follow(name, init)).toBe(false)
    expect(question()).toBeNull()
  })

  it('stays without a question at a link to this page', () => {
    render(<Form dirty />)
    expect(follow('General')).toBe(true)
    expect(question()).toBeNull()
  })

  it('lets the browser ask before a reload', () => {
    const { rerender } = render(<Form dirty />)
    expect(unloadStopped()).toBe(true)
    rerender(<Form dirty={false} />)
    expect(unloadStopped()).toBe(false)
  })

  it('asks at Back, which only takes the extra copy, and goes back twice on Leave', () => {
    render(<Form dirty />)
    expect(push).toHaveBeenCalledTimes(1)
    expect(window.history.state).toMatchObject({ page: 1, held: true })
    // The app's own router must not see this step.
    const seen = vi.fn()
    window.addEventListener('popstate', seen)
    fireEvent.popState(window)
    window.removeEventListener('popstate', seen)
    expect(seen).not.toHaveBeenCalled()
    expect(push).toHaveBeenCalledTimes(2)
    fireEvent.click(screen.getByText('Leave'))
    expect(go).toHaveBeenCalledWith(-2)
  })

  it('asks again when Leave went nowhere, because no page is before this one', () => {
    vi.useFakeTimers()
    render(<Form dirty />)
    fireEvent.popState(window)
    fireEvent.click(screen.getByText('Leave'))
    expect(unloadStopped()).toBe(false)
    vi.advanceTimersByTime(1000)
    expect(unloadStopped()).toBe(true)
    fireEvent.popState(window)
    expect(question()).toBeInTheDocument()
  })

  it('takes the extra copy out once nothing is unsaved, and closes an open question', async () => {
    const { rerender } = render(<Form dirty />)
    follow('Sessions')
    rerender(<Form dirty={false} />)
    expect(back).toHaveBeenCalledTimes(1)
    await waitFor(() => expect(question()).toBeNull())
    rerender(<Form dirty />)
    expect(question()).toBeNull()
  })

  it('lets a save that ends after Leave not stop the way out', () => {
    const { rerender } = render(<Form dirty />)
    follow('Sessions')
    fireEvent.click(screen.getByText('Leave'))
    rerender(<Form dirty={false} />)
    expect(back).not.toHaveBeenCalled()
  })

  it('does not go back when the page goes away unsaved, for example at the end of a sign-in', () => {
    const { unmount } = render(<Form dirty />)
    unmount()
    expect(back).not.toHaveBeenCalled()
    expect(unloadStopped()).toBe(false)
  })
})
