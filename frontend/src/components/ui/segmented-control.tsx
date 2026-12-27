'use client'

import { useRef, type KeyboardEvent } from 'react'
import type { LucideIcon } from 'lucide-react'
import { cn } from '@/lib/utils'

export function SegmentedControl<T extends string>({ label, value, options, onValueChange, className }: {
  label: string
  value: T
  options: readonly { value: T; label: string; icon?: LucideIcon }[]
  onValueChange: (value: T) => void
  className?: string
}) {
  const refs = useRef<(HTMLButtonElement | null)[]>([])

  function onKeyDown(event: KeyboardEvent<HTMLButtonElement>, index: number) {
    const step = event.key === 'ArrowRight' || event.key === 'ArrowDown' ? 1
      : event.key === 'ArrowLeft' || event.key === 'ArrowUp' ? -1 : 0
    if (!step) return
    event.preventDefault()
    const next = (index + step + options.length) % options.length
    onValueChange(options[next].value)
    refs.current[next]?.focus()
  }

  return (
    <div role="radiogroup" aria-label={label} className={cn('inline-flex rounded-lg bg-muted p-0.5', className)}>
      {options.map(({ icon: Icon, ...option }, index) => {
        const checked = option.value === value
        return (
          <button
            key={option.value}
            ref={element => { refs.current[index] = element }}
            type="button"
            role="radio"
            aria-checked={checked}
            tabIndex={checked ? 0 : -1}
            onClick={() => onValueChange(option.value)}
            onKeyDown={event => onKeyDown(event, index)}
            className={cn(
              'inline-flex h-[30px] cursor-pointer items-center gap-1.5 rounded-md px-3 text-[13px] max-md:h-11 [&_svg]:size-[15px]',
              checked ? 'bg-secondary font-medium text-foreground' : 'text-muted-foreground hover:text-foreground',
            )}
          >
            {Icon ? <Icon aria-hidden="true" /> : null}{option.label}
          </button>
        )
      })}
    </div>
  )
}
