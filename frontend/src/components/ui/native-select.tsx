import type { ComponentProps, KeyboardEvent } from 'react'
import { ChevronDown } from 'lucide-react'
import { cn } from '@/lib/utils'

export const SELECT_CLASS = cn(
  'border-input flex h-9 w-full min-w-0 rounded-md border bg-muted px-3 py-1 text-base md:text-sm',
  'disabled:cursor-not-allowed disabled:opacity-50',
)

/** Tab and the browser's own shortcuts still work in a locked select. */
export const lockKeys = (event: KeyboardEvent) => {
  if (event.key !== 'Tab' && !event.metaKey && !event.ctrlKey) event.preventDefault()
}

const isClosed = (select: HTMLSelectElement) => {
  try {
    return !select.matches(':open')
  } catch {
    // A browser that does not know the state keeps its own keys.
    return false
  }
}

/** On Windows and Linux these keys change a closed select at each press, which a select that saves at once must not do. They open the list, as on a Mac. */
export const openWithKeys = (event: KeyboardEvent<HTMLSelectElement>) => {
  // Firefox changes the value with Ctrl or Cmd and an arrow, Home or End too. With another key they are a shortcut.
  const keys = event.ctrlKey || event.metaKey ? /^(Arrow.*|Home|End)$/ : /^(Arrow.*|Page.*|Home|End|[^ ])$/
  const changes = keys.test(event.key) && !event.altKey
  const select = event.currentTarget
  if (!changes || !isClosed(select)) return
  // Safari has no showPicker for a select: its arrow keys open the list by themselves, but a letter changes the value.
  if (!select.showPicker && event.key.length > 1) return
  event.preventDefault()
  try {
    select.showPicker()
  } catch {
    // Missing, or refused in a frame of another origin. The key then does nothing; Space still opens the list.
  }
}

/** A real select, drawn as the console's boxes. `locked` keeps the focus, which `disabled` would drop. */
export function Select({ locked = false, className, onChange, ...props }: ComponentProps<'select'> & { locked?: boolean }) {
  return (
    <span className="relative block text-muted-foreground">
      <select
        aria-disabled={locked || undefined}
        onKeyDown={locked ? lockKeys : openWithKeys}
        onChange={locked ? () => {} : onChange}
        className={cn(
          'h-9 w-full cursor-pointer appearance-none truncate rounded-lg bg-muted pr-8 pl-[11px] text-[13.5px] text-foreground max-md:h-11 max-md:text-base',
          'aria-disabled:pointer-events-none aria-disabled:opacity-50',
          className,
        )}
        {...props}
      />
      <ChevronDown aria-hidden="true" className="pointer-events-none absolute top-1/2 right-[11px] size-3.5 -translate-y-1/2" />
    </span>
  )
}
