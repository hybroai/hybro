import { useEffect, useEffectEvent, useState, type ReactNode } from 'react'
import Link from 'next/link'
import { ArrowDown, ArrowUp, PanelRight } from 'lucide-react'
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip'
import { cn } from '@/lib/utils'

const HEADER = 'h-9 border-b px-3 text-left text-xs font-normal max-md:px-2'

/** A column title that does not sort. */
export function ColumnHeader({ className, children }: { className?: string; children: ReactNode }) {
  return <th scope="col" className={cn(HEADER, 'text-muted-foreground', className)}>{children}</th>
}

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
      className={cn(HEADER, className)}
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

/**
 * A row that opens a page, and with Quickview or Space its side pane. Its first
 * cell is the name, with `icon` before and `note` below it; `children` are the
 * other cells. `id` is the id of the name's element, to give the focus back to it.
 */
export function DataRow({ id, href, name, icon, note, selected, onQuickview, children }: {
  id: string
  href: string
  name: string
  icon?: ReactNode
  note?: ReactNode
  /** Its side pane is open. */
  selected: boolean
  onQuickview: () => void
  children: ReactNode
}) {
  const [over, setOver] = useState(false)
  const onSpace = (event: Pick<KeyboardEvent, 'key' | 'repeat' | 'shiftKey' | 'ctrlKey' | 'altKey' | 'metaKey' | 'preventDefault'>) => {
    if (event.key !== ' ' || event.shiftKey || event.ctrlKey || event.altKey || event.metaKey) return
    // Without this the page scrolls.
    event.preventDefault()
    if (!event.repeat) onQuickview()
  }
  // With the pointer on the row, Space counts when nothing has the focus.
  const onPageSpace = useEffectEvent(onSpace)
  useEffect(() => {
    if (!over) return
    const onKeyDown = (event: KeyboardEvent) => { if (event.target === document.body) onPageSpace(event) }
    document.addEventListener('keydown', onKeyDown)
    return () => document.removeEventListener('keydown', onKeyDown)
  }, [over])

  return (
    <tr
      // In Safari only the transform holds what is `absolute` in the row, and its height is the table's:
      // so the link's area and Quickview have the row's height themselves.
      onMouseEnter={() => setOver(true)}
      onMouseLeave={() => setOver(false)}
      className={cn('group relative [transform:translate(0)] text-muted-foreground transition-colors hover:bg-accent has-[:focus-visible]:bg-accent [&:not(:last-child)>td]:border-b [&>td]:h-12 [&>td]:px-3 max-md:[&>td]:px-2', selected && 'bg-muted')}
    >
      <td className="max-w-0">
        <div className="flex items-center gap-[11px]">
          {icon}
          <div className="min-w-0 flex-1">
            {/* The link covers the whole row. */}
            <Link
              id={id}
              href={href}
              onKeyDown={onSpace}
              className="block truncate text-foreground outline-none after:absolute after:inset-x-0 after:top-0 after:h-12 after:rounded-md after:-outline-offset-2 after:outline-ring focus-visible:after:outline-2"
            >
              {name}
            </Link>
            {note}
          </div>
        </div>
        <span className="pointer-events-none absolute top-0 right-0 z-2 flex h-12 items-center bg-[linear-gradient(90deg,transparent,hsl(var(--color-accent))_40px)] pr-3 pl-12 opacity-0 transition-opacity group-hover:opacity-100 group-has-[:focus-visible]:opacity-100 [@media(hover:none)]:hidden">
          <Tooltip>
            <TooltipTrigger asChild>
              <button
                type="button"
                aria-label={`Quickview of ${name}`}
                onClick={onQuickview}
                className="inline-flex h-[30px] cursor-pointer items-center gap-[7px] rounded-[7px] bg-secondary px-2.5 text-[13px] whitespace-nowrap text-foreground group-hover:pointer-events-auto group-has-[:focus-visible]:pointer-events-auto"
              >
                Quickview<PanelRight aria-hidden="true" className="size-3.5" />
              </button>
            </TooltipTrigger>
            <TooltipContent>Open in the side pane<span className="block text-muted-foreground">Or press Space</span></TooltipContent>
          </Tooltip>
        </span>
      </td>
      {children}
    </tr>
  )
}
