import { Fragment, type ReactNode } from 'react'
import { cn } from '@/lib/utils'

export function DetailList({ rows, className }: { rows: [label: string, value: ReactNode][]; className?: string }) {
  return (
    <dl className={cn('grid grid-cols-[104px_minmax(0,1fr)] gap-x-4 gap-y-[9px] text-[13px]', className)}>
      {rows.map(([label, value]) => (
        <Fragment key={label}>
          <dt className="text-muted-foreground">{label}</dt>
          <dd className="min-w-0 wrap-anywhere">{value}</dd>
        </Fragment>
      ))}
    </dl>
  )
}
