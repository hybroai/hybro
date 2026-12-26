import type { ReactNode } from 'react'
import Link from 'next/link'
import { ArrowDown, ArrowUp } from 'lucide-react'
import { cn } from '@/lib/utils'

/** A column title that sorts. `sort` is the order of the list now. */
export function SortHeader<F extends string>({ label, field, sort, onSort, className }: {
  label: string
  field: F
  sort: { sort: F; dir: 'asc' | 'desc' }
  onSort: (field: F) => void
  className?: string
}) {
  const sorted = sort.sort === field
  const Arrow = sorted && sort.dir === 'asc' ? ArrowUp : ArrowDown
  return (
    <th
      scope="col"
      aria-sort={!sorted ? 'none' : sort.dir === 'asc' ? 'ascending' : 'descending'}
      className={cn('h-9 border-b px-3 text-left text-xs font-normal max-md:px-2', className)}
    >
      <button
        type="button"
        onClick={() => onSort(field)}
        className={cn('inline-flex cursor-pointer items-center gap-1 whitespace-nowrap hover:text-foreground max-md:min-h-11', !sorted && 'text-muted-foreground')}
      >
        {label}
        <Arrow aria-hidden="true" className={cn('size-3', !sorted && 'opacity-0')} />
      </button>
    </th>
  )
}

/** A row that opens a page. Its first cell is the name, with `note` below it; `children` are the other cells. */
export function DataRow({ href, name, note, children }: {
  href: string
  name: string
  note?: ReactNode
  children: ReactNode
}) {
  return (
    <tr className="group relative text-muted-foreground transition-colors hover:bg-accent [&:not(:last-child)>td]:border-b [&>td]:h-12 [&>td]:px-3 max-md:[&>td]:px-2">
      <td className="max-w-0">
        {/* The link covers the whole row. */}
        <Link
          href={href}
          className="block truncate text-foreground outline-none after:absolute after:inset-0 after:rounded-md after:-outline-offset-2 after:outline-ring focus-visible:after:outline-2"
        >
          {name}
        </Link>
        {note}
      </td>
      {children}
    </tr>
  )
}
