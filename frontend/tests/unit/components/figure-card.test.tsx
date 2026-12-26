import { afterEach, describe, expect, it } from 'vitest'
import { cleanup, render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { errorRate, FigureCard, finishedNote } from '@/components/figure-card'

afterEach(cleanup)

describe('errorRate', () => {
  it.each([
    [159, 7, '4.4%'], [44, 1, '2.3%'], [2, 1, '50%'], [3, 3, '100%'], [27, 0, '0%'], [0, 0, null],
  ])('of %i finished with %i failed is %s', (finished, failed, rate) => {
    expect(errorRate(finished, failed)).toBe(rate)
  })
})

it('says what a rate is of', () => {
  expect(finishedNote(159, 7)).toBe('7 of 159 finished sessions')
  expect(finishedNote(1, 0)).toBe('0 of 1 finished session')
  expect(finishedNote(0, 0)).toBe('No finished sessions in the last 30 days')
})

describe('FigureCard', () => {
  it('shows a figure with its note as plain text', () => {
    render(<FigureCard title="Agents" value={9} note="With sessions in the last 30 days" />)
    const card = screen.getByRole('region', { name: 'Agents' })
    expect(card).toHaveTextContent('Agents9With sessions in the last 30 days')
    expect(screen.queryByRole('link')).toBeNull()
    expect(screen.queryByRole('button')).toBeNull()
  })

  it('links its note', () => {
    render(<FigureCard title="Error rate" value="4.4%" note="7 of 159 finished sessions" href="/sessions?failed=1" />)
    expect(screen.getByRole('link', { name: '7 of 159 finished sessions' })).toHaveAttribute('href', '/sessions?failed=1')
  })

  it('explains itself on focus, and on a tap, which stays open', async () => {
    render(<FigureCard title="Sessions" info="Sessions that had activity in the last 30 days." value={1} />)
    await userEvent.tab()
    expect(screen.getByRole('button', { name: 'About Sessions' })).toHaveFocus()
    expect(await screen.findByRole('tooltip')).toHaveTextContent('Sessions that had activity in the last 30 days.')
    await userEvent.keyboard('{Escape}')
    expect(screen.queryByRole('tooltip')).toBeNull()
    await userEvent.click(screen.getByRole('button', { name: 'About Sessions' }))
    expect(await screen.findByRole('tooltip')).toBeInTheDocument()
  })
})
