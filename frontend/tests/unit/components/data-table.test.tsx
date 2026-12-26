import { expect, it, vi } from 'vitest'
import { render, screen, within } from '@testing-library/react'
import { DataRow } from '@/components/data-table'
import { PageHeader } from '@/components/page-header'

vi.mock('next/link', () => ({
  default: ({ children, href, prefetch: _prefetch, ...props }: React.ComponentProps<'a'> & { prefetch?: boolean }) => <a href={String(href)} {...props}>{children}</a>,
}))

it('draws an icon before the name of a row, which stays its only link', () => {
  render(
    <table><tbody>
      <DataRow id="row" href="/agents/a" name="Echo" icon={<i data-testid="icon" />} note="Online" selected={false} onQuickview={() => {}}><td>Remote</td></DataRow>
    </tbody></table>,
  )
  const [first] = screen.getAllByRole('cell')
  const name = within(first).getByRole('link', { name: 'Echo' })
  expect(screen.getByTestId('icon').compareDocumentPosition(name)).toBe(Node.DOCUMENT_POSITION_FOLLOWING)
  expect(first).toHaveTextContent('EchoOnline')
})

it('has a place for a button beside a page title', () => {
  render(<PageHeader title="Agents" description="The agents." action={<button>Add agent</button>} />)
  expect(within(screen.getByRole('banner')).getByRole('button', { name: 'Add agent' })).toBeInTheDocument()
})
