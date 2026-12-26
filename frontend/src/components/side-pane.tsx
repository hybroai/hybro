'use client'

import { useEffect, useRef, type ReactNode } from 'react'
import Link from 'next/link'
import * as DialogPrimitive from '@radix-ui/react-dialog'
import { ChevronDown, ChevronUp, Maximize2, X } from 'lucide-react'
import { Button } from '@/components/ui/button'

const ICON = 'max-md:size-11 aria-disabled:cursor-not-allowed aria-disabled:opacity-40 [&_svg]:size-[17px]'

/**
 * The details of one row, over the right side of its list, which can still be
 * used. `id` is what it shows now: another one starts at its top.
 */
export function SidePane({ kind, id, title, openHref, position, onPrevious, onNext, onClose, returnFocus, children }: {
  /** What it shows, as "Session". */
  kind: string
  id: string
  title: string
  /** The page with all of it. */
  openHref: string
  /** "2 of 100"; without it there are no arrows. */
  position?: string
  /** Missing at the end of the list. */
  onPrevious?: () => void
  onNext?: () => void
  onClose: () => void
  /** Gives the focus back after it closed. */
  returnFocus: () => void
  children: ReactNode
}) {
  const pane = useRef<HTMLDivElement>(null)
  // Another row was opened from the list. After an arrow, the focus stays on the arrow.
  useEffect(() => {
    if (pane.current && !pane.current.contains(document.activeElement)) pane.current.focus()
  }, [id])

  return (
    <DialogPrimitive.Root open modal={false} onOpenChange={onClose}>
      <DialogPrimitive.Portal>
        <DialogPrimitive.Content
          ref={pane}
          aria-label={`${kind} ${title}`}
          aria-labelledby={undefined}
          aria-describedby={undefined}
          onOpenAutoFocus={event => {
            event.preventDefault()
            pane.current?.focus()
          }}
          onCloseAutoFocus={event => {
            event.preventDefault()
            returnFocus()
          }}
          // Neither a click nor a focus beside it closes it.
          onInteractOutside={event => event.preventDefault()}
          onEscapeKeyDown={event => {
            const target = event.target as HTMLElement
            if (!pane.current?.contains(target) && target.matches('input, select, textarea')) event.preventDefault()
          }}
          className="animate-side-pane-in fixed top-[calc(var(--topbar-height)+8px)] right-2 bottom-[calc(var(--cookie-banner-height,0px)+8px)] z-30 flex w-[40%] min-w-[430px] flex-col overflow-hidden rounded-xl bg-popover shadow-2xl outline-none max-[999px]:w-[56%] max-md:left-2 max-md:w-auto max-md:min-w-0"
        >
          <div className="flex h-[50px] shrink-0 items-center gap-2 pr-2.5 pl-5 text-[13px] text-muted-foreground max-md:gap-0.5 max-md:pr-1 max-md:pl-4">
            <span>{kind}</span>
            <span className="min-w-0 truncate font-mono max-md:hidden">{id.slice(0, 12)}</span>
            <span className="flex-1" />
            {position ? (
              <>
                <span className="text-xs whitespace-nowrap">{position}</span>
                {/* `aria-disabled` and not `disabled`, which drops the keyboard focus. */}
                <Button variant="ghost" size="iconSm" aria-label="Previous" aria-disabled={!onPrevious} className={ICON} onClick={onPrevious}><ChevronUp aria-hidden="true" /></Button>
                <Button variant="ghost" size="iconSm" aria-label="Next" aria-disabled={!onNext} className={ICON} onClick={onNext}><ChevronDown aria-hidden="true" /></Button>
              </>
            ) : null}
            <Button asChild variant="ghost" size="sm" className="gap-[7px] px-2.5 font-normal max-md:h-11">
              <Link href={openHref}><Maximize2 aria-hidden="true" className="size-3.5" />Open</Link>
            </Button>
            <DialogPrimitive.Close asChild>
              <Button variant="ghost" size="iconSm" aria-label="Close" className={ICON}><X aria-hidden="true" /></Button>
            </DialogPrimitive.Close>
          </div>
          <div key={id} className="flex flex-1 flex-col gap-6 overflow-y-auto overscroll-contain px-5 pt-1.5 pb-7 text-[13.5px] max-md:px-4">
            <DialogPrimitive.Title className="font-title text-[23px] leading-[1.28] text-pretty wrap-anywhere">{title}</DialogPrimitive.Title>
            {children}
          </div>
        </DialogPrimitive.Content>
      </DialogPrimitive.Portal>
    </DialogPrimitive.Root>
  )
}
