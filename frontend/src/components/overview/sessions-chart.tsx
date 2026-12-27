'use client'

import { useState } from 'react'
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip'
import { chartLines, dayName } from '@/lib/usage-chart'
import { cn } from '@/lib/utils'

const count = (sessions: number) => `${sessions} ${sessions === 1 ? 'session' : 'sessions'}`

/** One bar for each day up to today, its failed sessions in red at the bottom. The lists have the same length. */
export function SessionsChart({ days, sessions, failed }: { days: string[]; sessions: number[]; failed: number[] }) {
  /** The day with the pointer or the last tap. */
  const [active, setActive] = useState<number | null>(null)
  const lines = chartLines(Math.max(...sessions))
  const top = lines[lines.length - 1]
  const names = days.map((day, index) => (index === days.length - 1 ? 'Today' : dayName(day)))
  const total = sessions.reduce((sum, value) => sum + value, 0)

  return (
    <>
      <div role="img" aria-label={`${count(total)} in the last ${days.length} days, per day`} className="relative mt-[22px] ml-[30px] flex h-[220px]">
        {lines.map(line => (
          <span key={line} data-line className="absolute inset-x-0 h-px bg-border" style={{ bottom: `${100 * line / top}%` }}>
            <span className="absolute top-0 -left-[30px] -translate-y-1/2 text-xs leading-[18px] text-muted-foreground tabular-nums">{line}</span>
          </span>
        ))}
        {days.map((day, index) => {
          const back = days.length - 1 - index
          return (
            <span
              key={day}
              data-day
              onMouseEnter={() => setActive(index)}
              onMouseLeave={() => setActive(null)}
              onClick={() => setActive(index)}
              className="relative flex h-full min-w-0 flex-1 flex-col items-center justify-end bg-[linear-gradient(hsl(var(--color-accent)),hsl(var(--color-accent)))] bg-size-[0_0] bg-center bg-no-repeat hover:bg-size-[92%_100%]"
            >
              <Tooltip open={active === index} onOpenChange={open => { if (!open) setActive(null) }}>
                {/* The whole day takes the pointer; the bar only holds the tip. */}
                <TooltipTrigger asChild>
                  <span className="pointer-events-none flex w-[62%] max-w-[22px] flex-col *:min-h-0.5 *:first:rounded-t-[3px]" style={{ height: `${100 * sessions[index] / top}%` }}>
                    {sessions[index] > failed[index] ? <span className="bg-[hsl(var(--graph-bar))]" style={{ flexGrow: sessions[index] - failed[index] }} /> : null}
                    {failed[index] ? <span className="bg-status-error not-first:shadow-[0_-2px_0_hsl(var(--color-background))]" style={{ flexGrow: failed[index] }} /> : null}
                  </span>
                </TooltipTrigger>
                <TooltipContent className="pointer-events-none">
                  {names[index]}
                  <span className="block text-muted-foreground">
                    {count(sessions[index])}{failed[index] ? <>, <span className="text-status-error">{failed[index]} failed</span></> : null}
                  </span>
                </TooltipContent>
              </Tooltip>
              {back % 5 === 0 ? (
                <span data-day-label className={cn('absolute top-[calc(100%+8px)] text-xs whitespace-nowrap text-muted-foreground', back % 10 && 'hidden @min-[640px]:inline', !back && '@max-[640px]:right-0')}>{names[index]}</span>
              ) : null}
            </span>
          )
        })}
      </div>
      <div aria-hidden="true" className="mt-9 ml-[30px] flex gap-[18px] text-[12.5px] text-muted-foreground">
        <span className="flex items-center gap-[7px]"><span className="size-[9px] rounded-[2px] bg-status-error" />Failed</span>
        <span className="flex items-center gap-[7px]"><span className="size-[9px] rounded-[2px] bg-[hsl(var(--graph-bar))]" />All other sessions</span>
      </div>
      <table className="sr-only">
        <caption>Sessions per day</caption>
        <thead><tr><th scope="col">Day</th><th scope="col">Sessions</th><th scope="col">Failed</th></tr></thead>
        <tbody>
          {days.map((day, index) => <tr key={day}><th scope="row">{names[index]}</th><td>{sessions[index]}</td><td>{failed[index]}</td></tr>)}
        </tbody>
      </table>
    </>
  )
}
