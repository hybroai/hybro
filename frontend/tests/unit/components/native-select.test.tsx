import { afterEach, expect, it, vi } from 'vitest'
import { cleanup, createEvent, fireEvent, render, screen } from '@testing-library/react'
import { Select } from '@/components/ui/native-select'

afterEach(cleanup)

function press(key: string, { open = false, locked = false, ctrlKey = false } = {}) {
  render(<Select aria-label="Model" locked={locked} defaultValue="a"><option>a</option><option>b</option></Select>)
  const select = screen.getByRole<HTMLSelectElement>('combobox')
  // jsdom knows neither the open list nor its state.
  const showPicker = Object.assign(select, { showPicker: vi.fn() }).showPicker
  vi.spyOn(select, 'matches').mockReturnValue(open)
  const event = createEvent.keyDown(select, { key, ctrlKey })
  fireEvent(select, event)
  return { showPicker, stopped: event.defaultPrevented }
}

// Windows and Linux change a closed select with each of these keys, and some selects save at every change.
it.each(['ArrowDown', 'ArrowUp', 'g', 'PageDown', 'End'])('opens the list with %s, and changes nothing yet', key => {
  const { showPicker, stopped } = press(key)
  expect(showPicker).toHaveBeenCalledOnce()
  expect(stopped).toBe(true)
})

it('leaves the keys to the open list, and other keys and shortcuts to the browser', () => {
  for (const [key, options] of [['ArrowDown', { open: true }], ['Tab', {}], ['Enter', {}], ['r', { ctrlKey: true }]] as const) {
    const { showPicker, stopped } = press(key, options)
    expect(showPicker).not.toHaveBeenCalled()
    expect(stopped).toBe(false)
    cleanup()
  }
})

it('does not open while it is locked', () => {
  const { showPicker, stopped } = press('ArrowDown', { locked: true })
  expect(showPicker).not.toHaveBeenCalled()
  expect(stopped).toBe(true)
})
