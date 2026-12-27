'use client'

import { useLayoutEffect, type ReactNode, type RefObject } from 'react'
import Link from 'next/link'
import * as DialogPrimitive from '@radix-ui/react-dialog'
import { ChevronDown, ChevronUp, Maximize2, X } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { cn } from '@/lib/utils'

const ICON = 'max-md:size-11 aria-disabled:cursor-not-allowed aria-disabled:opacity-40 [&_svg]:size-[17px]'

/**
 * A pane over the right side of the page, which can still be used: the details
 * of one row, or with no `kind` something of its own, whose title is in its bar.
 * `id` is what it shows now: another one starts at its top.
 */
export function SidePane({ ref: pane, kind, id, title, badge, openHref, position, onPrevious, onNext, onClose, returnFocus, footer, children }: {
  /** Its element, to give an open pane the focus when another row is opened from the list. */
  ref: RefObject<HTMLDivElement | null>
  /** What it shows, as "Session". */
  kind?: string
  id?: string
  title: string
  badge?: ReactNode
  /** The page with all of it. */
  openHref?: string
  /** "2 of 100"; without it there are no arrows. */
  position?: string
  /** Missing at the end of the list. */
  onPrevious?: () => void
  onNext?: () => void
  onClose: () => void
  /** Gives the focus back after it closed. */
  returnFocus: () => void
  /** Stands at the lower edge, over what scrolls. */
  footer?: ReactNode
  children: ReactNode
}) {
  useLayoutEffect(() => {
    if (pane.current) pane.current.scrollTop = 0
  }, [pane, id])
  const heading = (
    <DialogPrimitive.Title className={cn('font-title text-[23px] leading-[1.28] text-foreground text-pretty wrap-anywhere', badge && 'flex items-center gap-[11px]')}>
      {title}{badge}
    </DialogPrimitive.Title>
  )

  return (
    <DialogPrimitive.Root open modal={false} onOpenChange={onClose}>
      <DialogPrimitive.Portal>
        <DialogPrimitive.Content
          ref={pane}
          aria-label={kind ? `${kind} ${title}` : title}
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
            const { target } = event
            if (target instanceof Element && !pane.current?.contains(target) && target.matches('input, select, textarea, [contenteditable="true"]')) event.preventDefault()
          }}
          className={cn(kind ? 'scroll-pt-[50px]' : 'scroll-pt-[58px]', footer && 'scroll-pb-16', 'animate-side-pane-in fixed top-[calc(var(--topbar-height)+8px)] right-2 bottom-[calc(var(--cookie-banner-height,0px)+8px)] z-30 flex w-[40%] min-w-[430px] flex-col overflow-y-auto overscroll-contain rounded-xl bg-popover shadow-2xl outline-none max-[999px]:w-[56%] max-md:left-2 max-md:w-auto max-md:min-w-0')}
        >
          <div className={cn('sticky top-0 z-10 flex shrink-0 items-center gap-2 bg-popover pr-2.5 pl-5 text-[13px] text-muted-foreground max-md:gap-0.5 max-md:pr-1 max-md:pl-4', kind ? 'h-[50px]' : 'h-[58px] pt-3')}>
            {kind ? <span>{kind}</span> : heading}
            {id ? <span className="min-w-0 truncate font-mono max-md:hidden">{id.slice(0, 12)}</span> : null}
            <span className="flex-1" />
            {position ? (
              <>
                <span className="text-xs whitespace-nowrap">{position}</span>
                {/* `aria-disabled` and not `disabled`, which drops the keyboard focus. */}
                <Button variant="ghost" size="iconSm" aria-label="Previous" aria-disabled={!onPrevious} className={ICON} onClick={onPrevious}><ChevronUp aria-hidden="true" /></Button>
                <Button variant="ghost" size="iconSm" aria-label="Next" aria-disabled={!onNext} className={ICON} onClick={onNext}><ChevronDown aria-hidden="true" /></Button>
              </>
            ) : null}
            {openHref ? (
              <Button asChild variant="ghost" size="sm" className="gap-[7px] px-2.5 font-normal max-md:h-11">
                <Link href={openHref}><Maximize2 aria-hidden="true" className="size-3.5" />Open</Link>
              </Button>
            ) : null}
            <DialogPrimitive.Close asChild>
              <Button variant="ghost" size="iconSm" aria-label="Close" className={ICON}><X aria-hidden="true" /></Button>
            </DialogPrimitive.Close>
          </div>
          <div key={id} className={cn('flex shrink-0 grow flex-col gap-6 px-5 pb-7 text-[13.5px] max-md:px-4', kind && 'pt-1.5')}>
            {kind ? heading : null}
            {children}
          </div>
          {footer ? <div className="sticky bottom-0 z-10 flex shrink-0 justify-center border-t bg-popover p-2.5">{footer}</div> : null}
        </DialogPrimitive.Content>
      </DialogPrimitive.Portal>
    </DialogPrimitive.Root>
  )
}
