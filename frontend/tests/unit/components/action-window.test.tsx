import { afterEach, expect, it, vi } from 'vitest'
import userEvent from '@testing-library/user-event'
import { cleanup, render, screen } from '@testing-library/react'
import { Buttons } from '@/components/action-window'

afterEach(cleanup)

/** A form that sends itself on every submit, so only the button can hold it back. */
function open(props: { off?: boolean; busy?: boolean }) {
  const onSubmit = vi.fn((event: { preventDefault: () => void }) => event.preventDefault())
  render(<form onSubmit={onSubmit}><input aria-label="Name" /><Buttons action="Save" busy={false} onCancel={() => {}} {...props} /></form>)
  return onSubmit
}
const press = async () => {
  await userEvent.click(screen.getByRole('button', { name: 'Save' }))
  await userEvent.keyboard('{Enter}')
  await userEvent.type(screen.getByRole('textbox'), '{Enter}')
}

it('sends the form with a click, and with Enter on the button and in a field', async () => {
  const onSubmit = open({})
  await press()
  expect(onSubmit).toHaveBeenCalledTimes(3)
})

// It is only `aria-disabled`, which keeps the focus but does not stop the browser.
it.each([{ off: true }, { busy: true }])('sends nothing with %o', async props => {
  const onSubmit = open(props)
  await press()
  expect(onSubmit).not.toHaveBeenCalled()
})
