'use client'

import { Fragment, useState } from 'react'
import Link from 'next/link'
import { X } from 'lucide-react'
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip'
import type { SessionSummary, SessionSummaryStep } from '@/lib/api/session'
import { routes } from '@/lib/routes'
import { messageStatus, SESSION_STATUS, STATUS_LOOK, type DotShape } from '@/lib/status'
import { cn } from '@/lib/utils'

const MAX_DOTS = 10
const SHAPE: Record<DotShape, string> = {
  dot: 'size-2 bg-current',
  ring: 'size-2 border-2 border-current',
  arc: 'size-2.5 rotate-45 border-2 border-current border-t-transparent',
  cross: 'flex size-2.5 items-center justify-center bg-current',
}
// What shows first when there is no room for all: who waits, runs, failed.
const SHAPE_ORDER: DotShape[] = ['ring', 'arc', 'cross', 'dot']

/** Every message up to 10; above that the first, two that are not completed, and the last two. */
function shownSteps(session: SessionSummary, view: (step: SessionSummaryStep) => { shape: DotShape }): SessionSummaryStep[] {
  if (session.total_steps <= MAX_DOTS) return session.steps
  const order = (step: SessionSummaryStep) => SHAPE_ORDER.indexOf(view(step).shape)
  const middle = session.steps.slice(1, -2)
    .filter(step => step.state !== 'completed')
    .sort((a, b) => order(a) - order(b) || b.number - a.number)
    .slice(0, 2)
    .sort((a, b) => a.number - b.number)
  return [...session.steps.slice(0, 1), ...middle, ...session.steps.slice(-2)]
}

const Wire = () => <span className="h-px w-1 shrink-0 bg-[hsl(var(--graph-edge))]" />

export const messageCount = (count: number) => count === 0 ? 'No messages' : `${count} ${count === 1 ? 'message' : 'messages'}`

/** A session's messages as dots in the color of their state. The dots are for the mouse; a screen reader reads one line. */
export function MessageDots({ session }: { session: SessionSummary }) {
  const [over, setOver] = useState<{ id: string; left: number } | null>(null)
  const total = session.total_steps
  const view = (step: SessionSummaryStep) => {
    const { label, tone } = SESSION_STATUS[messageStatus({ state: step.state, reason: step.reason, clientId: session.client.client_id })]
    return { label, ...STATUS_LOOK[tone] }
  }
  const steps = shownSteps(session, view)
  const last = session.steps.at(-1)
  const tip = steps.find(step => step.step_id === over?.id)
  const tipView = tip && view(tip)
  const agent = tip && session.agents.find(({ agent_id: id }) => id === tip.agent_id)?.name
  return (
    <>
      <span className="sr-only">{last ? `${messageCount(total)}${total > 1 ? ', the last one' : ''}: ${view(last).label}` : messageCount(total)}</span>
      <span aria-hidden="true" className="relative z-1 inline-flex h-7 items-center align-middle">
        {steps.map((step, index) => {
          const gap = index ? step.number - steps[index - 1].number - 1 : 0
          const { shape, text } = view(step)
          return (
            <Fragment key={step.step_id}>
              {index ? <Wire /> : null}
              {gap ? <><span data-gap className="px-[3px] text-xs">{`+${gap}`}</span><Wire /></> : null}
              <Link
                href={routes.sessionMessage(session.session_id, step.step_id)}
                prefetch={false}
                tabIndex={-1}
                data-dot={shape}
                onMouseEnter={({ currentTarget: dot }) => setOver({ id: step.step_id, left: dot.offsetLeft + dot.offsetWidth / 2 })}
                onMouseLeave={() => setOver(null)}
                className={cn('relative shrink-0 rounded-full outline-offset-2 outline-muted-foreground after:absolute after:-inset-x-0.5 after:-inset-y-2.5 hover:outline', text)}
              >
                <span className={cn('block rounded-full', SHAPE[shape])}>
                  {shape === 'cross' ? <X className="size-2 text-background" strokeWidth={4} /> : null}
                </span>
              </Link>
            </Fragment>
          )
        })}
        {over && tip && tipView ? (
          // One for the row, at the dot under the pointer.
          <Tooltip key={over.id} open onOpenChange={() => setOver(null)}>
            <TooltipTrigger asChild><span className="pointer-events-none absolute inset-y-1" style={{ left: over.left }} /></TooltipTrigger>
            <TooltipContent className="pointer-events-none">
              {`Message ${tip.number} of ${total}${agent ? `, ${agent}` : ''}`}
              <span className={cn('block', tipView.text)}>{tipView.label}</span>
            </TooltipContent>
          </Tooltip>
        ) : null}
      </span>
    </>
  )
}
