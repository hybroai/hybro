import { afterEach, expect, it, vi, type Mock } from 'vitest'
import { cleanup, createEvent, fireEvent, render, screen } from '@testing-library/react'
import { Select } from '@/components/ui/native-select'

afterEach(cleanup)

function press(key: string, { open = false, locked = false, picker = vi.fn(), knowsOpen = true, ...keys }: { open?: boolean; locked?: boolean; ctrlKey?: boolean; metaKey?: boolean; picker?: Mock | null; knowsOpen?: boolean } = {}) {
  render(<Select aria-label="Model" locked={locked} defaultValue="a"><option>a</option><option>b</option></Select>)
  const select = screen.getByRole<HTMLSelectElement>('combobox')
  // jsdom knows neither the open list nor its state.
  if (picker) Object.assign(select, { showPicker: picker })
  vi.spyOn(select, 'matches').mockImplementation(() => {
    if (!knowsOpen) throw new DOMException('', 'SyntaxError')
    return open
  })
  const event = createEvent.keyDown(select, { key, ...keys })
  fireEvent(select, event)
  return { showPicker: picker, stopped: event.defaultPrevented }
}

// Windows and Linux change a closed select with each of these keys, and some selects save at every change.
it.each(['ArrowDown', 'ArrowUp', 'g', 'PageDown', 'End'])('opens the list with %s, and changes nothing yet', key => {
  const { showPicker, stopped } = press(key)
  expect(showPicker).toHaveBeenCalledOnce()
  expect(stopped).toBe(true)
})

// Firefox still changes the value with these: Ctrl on Windows and Linux, Cmd on a Mac.
it.each([['ArrowDown', { ctrlKey: true }], ['End', { ctrlKey: true }], ['ArrowLeft', { metaKey: true }]])('opens the list with %s and %o too', (key, keys) => {
  const { showPicker, stopped } = press(key, keys)
  expect(showPicker).toHaveBeenCalledOnce()
  expect(stopped).toBe(true)
})

it('leaves the keys to the open list, and other keys and shortcuts to the browser', () => {
  for (const [key, options] of [['ArrowDown', { open: true }], ['Tab', {}], ['Enter', {}], ['r', { ctrlKey: true }], ['r', { metaKey: true }]] as const) {
    const { showPicker, stopped } = press(key, options)
    expect(showPicker).not.toHaveBeenCalled()
    expect(stopped).toBe(false)
    cleanup()
  }
})

it('changes nothing when the browser refuses to open the list, as in a frame of another origin', () => {
  const failed = vi.fn((event: ErrorEvent) => event.preventDefault())
  window.addEventListener('error', failed)
  const { stopped } = press('ArrowDown', { picker: vi.fn(() => { throw new DOMException('', 'SecurityError') }) })
  window.removeEventListener('error', failed)
  expect(failed).not.toHaveBeenCalled()
  expect(stopped).toBe(true)
})

// Safari knows `:open`, but has no showPicker on a select. Its arrow keys open the list, and a letter changes the value.
it.each([['ArrowDown', false], ['g', true]])('without showPicker, stops %s: %s', (key, expected) => {
  const failed = vi.fn((event: ErrorEvent) => event.preventDefault())
  window.addEventListener('error', failed)
  const { stopped } = press(key, { picker: null })
  window.removeEventListener('error', failed)
  expect(failed).not.toHaveBeenCalled()
  expect(stopped).toBe(expected)
})

// Safari before 26.5 does not know `:open` either. Another browser without it keeps its own keys.
it.each([['g', null, true], ['ArrowDown', null, false], ['g', vi.fn(), false]])('in a browser without :open, %s with showPicker %o: stopped is %s', (key, picker, expected) => {
  const { stopped } = press(key, { picker, knowsOpen: false })
  if (picker) expect(picker).not.toHaveBeenCalled()
  expect(stopped).toBe(expected)
})

it('does not open while it is locked', () => {
  const { showPicker, stopped } = press('ArrowDown', { locked: true })
  expect(showPicker).not.toHaveBeenCalled()
  expect(stopped).toBe(true)
})
