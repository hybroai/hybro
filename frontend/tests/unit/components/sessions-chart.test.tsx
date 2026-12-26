import { afterEach, describe, expect, it } from 'vitest'
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { SessionsChart } from '@/components/overview/sessions-chart'

const DAYS = Array.from({ length: 30 }, (_, index) => new Date(Date.UTC(2026, 10, 27 + index)).toISOString().slice(0, 10))
const SESSIONS = DAYS.map((_, index) => (index === 29 ? 15 : index === 28 ? 2 : 0))
const FAILED = DAYS.map((_, index) => (index === 29 ? 1 : index === 28 ? 2 : 0))

afterEach(cleanup)

describe('SessionsChart', () => {
  it('has a picture with its total and a table with every day', () => {
    render(<SessionsChart days={DAYS} sessions={SESSIONS} failed={FAILED} />)
    expect(screen.getByRole('img', { name: '17 sessions in the last 30 days, per day' })).toBeInTheDocument()
    const rows = within(screen.getByRole('table', { name: 'Sessions per day' })).getAllByRole('row')
    expect(rows).toHaveLength(31)
    expect(rows[1]).toHaveTextContent('Nov 2700')
    expect(rows[30]).toHaveTextContent('Today151')
  })

  it('labels the lines, and every fifth day back from today', () => {
    const { container } = render(<SessionsChart days={DAYS} sessions={SESSIONS} failed={FAILED} />)
    const labels = [...container.querySelectorAll('[data-day-label]')].map(label => label.textContent)
    expect(labels).toEqual(['Dec 1', 'Dec 6', 'Dec 11', 'Dec 16', 'Dec 21', 'Today'])
    expect([...container.querySelectorAll('[data-line]')].map(line => line.textContent)).toEqual(['0', '5', '10', '15'])
    // Every tenth keeps its label on a phone.
    expect([...container.querySelectorAll('[data-day-label].hidden')].map(label => label.textContent)).toEqual(['Dec 1', 'Dec 11', 'Dec 21'])
  })

  it('shows a day to the pointer and to a tap', async () => {
    const { container } = render(<SessionsChart days={DAYS} sessions={SESSIONS} failed={FAILED} />)
    const day = container.querySelectorAll('[data-day]')[29]
    fireEvent.mouseEnter(day)
    expect(await screen.findByRole('tooltip')).toHaveTextContent('Today15 sessions, 1 failed')
    fireEvent.mouseLeave(day)
    expect(screen.queryByRole('tooltip')).toBeNull()
    fireEvent.click(container.querySelectorAll('[data-day]')[0])
    expect(await screen.findByRole('tooltip')).toHaveTextContent('Nov 270 sessions')
  })
})
