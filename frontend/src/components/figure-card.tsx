'use client'

import { useId, useState, type ReactNode } from 'react'
import Link from 'next/link'
import { Info } from 'lucide-react'
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip'

/** How often something failed, as "4.4%"; null when nothing finished. */
export function errorRate(finished: number, failed: number): string | null {
  return finished ? `${Math.round(1000 * failed / finished) / 10}%` : null
}

/** What the rate is of, for the line below it. */
export function finishedNote(finished: number, failed: number): string {
  if (!finished) return 'No finished sessions in the last 30 days'
  return `${failed} of ${finished} finished ${finished === 1 ? 'session' : 'sessions'}`
}

/** An "i" that explains `about` to the pointer, the keyboard and a finger. */
export function InfoTip({ about, children }: { about: string; children: string }) {
  const [open, setOpen] = useState(false)
  return (
    <Tooltip open={open} onOpenChange={setOpen}>
      <TooltipTrigger asChild>
        <button
          type="button"
          aria-label={`About ${about}`}
          // Without this a click closes it, and a finger, which has no hover, never opens it.
          onClick={event => {
            event.preventDefault()
            setOpen(true)
          }}
          className="relative inline-flex cursor-help text-muted-foreground after:absolute after:-inset-2 hover:text-foreground max-md:after:-inset-3.5"
        >
          <Info aria-hidden="true" className="size-3.5" />
        </button>
      </TooltipTrigger>
      <TooltipContent className="max-w-[280px]">{children}</TooltipContent>
    </Tooltip>
  )
}

/** One figure. `info` explains it, `note` is the line below it, and with `href` that line is a link. */
export function FigureCard({ title, info, value, note, href }: { title: string; info?: string; value: ReactNode; note?: ReactNode; href?: string }) {
  const id = useId()
  return (
    <section aria-labelledby={id} className="min-w-0 rounded-xl bg-card p-4 text-[13px] text-muted-foreground">
      <div className="flex items-center gap-[7px]">
        <h2 id={id} className="text-sm leading-5 text-foreground">{title}</h2>
        {info ? <InfoTip about={title}>{info}</InfoTip> : null}
      </div>
      <div className="mt-4 mb-1 text-[28px] leading-8 tracking-[-0.02em] text-foreground">{value}</div>
      {note && href ? <Link href={href} className="text-link underline-offset-[3px] hover:underline">{note}</Link> : note}
    </section>
  )
}
