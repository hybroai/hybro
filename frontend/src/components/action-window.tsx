'use client'

import type { ReactNode } from 'react'
import { Loader2, X } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Dialog, DialogContent, DialogDescription, DialogTitle } from '@/components/ui/dialog'

/** What each window takes. It gives the focus back when it closes; while `busy` nothing closes it. */
export interface Opened {
  onClose: () => void
  returnFocus: () => void
}

/** A question, or a window with something to lose (`held`), does not close with a click beside it. */
export function ActionWindow({ title, question = false, held = question, busy, onClose, returnFocus, children }: Opened & {
  title: string
  question?: boolean
  held?: boolean
  busy: boolean
  children: ReactNode
}) {
  return (
    <Dialog open onOpenChange={() => { if (!busy) onClose() }}>
      <DialogContent
        role={question ? 'alertdialog' : 'dialog'}
        showCloseButton={false}
        onInteractOutside={event => { if (held) event.preventDefault() }}
        onCloseAutoFocus={event => {
          event.preventDefault()
          returnFocus()
        }}
        className="max-h-[calc(100dvh-24px)] max-w-[min(520px,calc(100%-24px))] grid-cols-[minmax(0,1fr)] overflow-y-auto border-0 px-5 pt-[18px] pb-5 text-[13.5px] sm:max-w-[min(520px,calc(100%-24px))]"
      >
        <DialogTitle className="flex min-h-8 min-w-0 items-center pr-11 wrap-anywhere">{title}</DialogTitle>
        {children}
        {/* Last, because the first control has the focus when the window opens: Cancel, or the name. */}
        <Button
          variant="ghost"
          size="iconSm"
          aria-label="Close"
          aria-disabled={busy}
          className="absolute top-[18px] right-5 max-md:top-3 max-md:right-3.5 max-md:size-11 [&_svg]:size-[17px]"
          onClick={() => { if (!busy) onClose() }}
        >
          <X aria-hidden="true" />
        </Button>
      </DialogContent>
    </Dialog>
  )
}

export function Problem({ children }: { children: ReactNode }) {
  return <p role="alert" className="text-[13px] text-status-error">{children}</p>
}

/** Cancel and the button that does it. */
export function Buttons({ action, busy, off = busy, destructive, onCancel, onAction }: {
  action: string
  busy: boolean
  off?: boolean
  destructive?: boolean
  onCancel: () => void
  /** Without it the button sends the form. */
  onAction?: () => void
}) {
  return (
    <div className="flex justify-end gap-2">
      <Button type="button" variant="secondary" size="console" aria-disabled={busy} onClick={() => { if (!busy) onCancel() }}>Cancel</Button>
      <Button
        type={onAction ? 'button' : 'submit'}
        variant={destructive ? 'destructive' : 'default'}
        size="console"
        aria-disabled={off}
        onClick={event => {
          // `aria-disabled` alone does not stop the browser, which sends a form with a click, also for Enter.
          if (off) event.preventDefault()
          else onAction?.()
        }}
      >
        {busy ? <Loader2 className="animate-spin" aria-hidden="true" /> : null}{action}
      </Button>
    </div>
  )
}

/** What a window asks before it does something, and the failure of it. */
export function Question({ text, action, destructive, busy, problem, onConfirm, onCancel, children }: {
  text: string
  action: string
  destructive?: boolean
  busy: boolean
  problem: string | null
  onConfirm: () => void
  onCancel: () => void
  children?: ReactNode
}) {
  return (
    <>
      <DialogDescription className="text-[13.5px] text-foreground/90">{text}</DialogDescription>
      {children}
      {problem ? <Problem>{problem}</Problem> : null}
      <Buttons action={action} destructive={destructive} busy={busy} onCancel={onCancel} onAction={onConfirm} />
    </>
  )
}
