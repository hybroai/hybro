import type { MouseEvent, ReactNode } from 'react'
import { ChevronDown, Search, X } from 'lucide-react'
import { Input } from '@/components/ui/input'

export function SearchBox({ label, value, onChange }: { label: string; value: string; onChange: (value: string) => void }) {
  return (
    <div className="relative min-w-[180px] max-w-80 flex-[0_1_320px] max-md:max-w-none max-md:flex-1">
      <Search className="pointer-events-none absolute left-2.5 top-1/2 size-4 -translate-y-1/2 text-muted-foreground" aria-hidden="true" />
      <Input
        type="search"
        aria-label={label}
        placeholder={label}
        value={value}
        onChange={event => onChange(event.target.value)}
        // Not every browser does this itself, and a side pane keeps the key from the one that does.
        // Not the Escape of an input method, which Safari marks with 229 only.
        onKeyDown={event => { if (event.key === 'Escape' && !event.nativeEvent.isComposing && event.keyCode !== 229) onChange('') }}
        className="h-[34px] rounded-lg border-0 pl-[33px] pr-2.5 text-[13px] max-md:h-11 max-md:text-base md:text-[13px] [&::-webkit-search-cancel-button]:hidden"
      />
    </div>
  )
}

const BOX = 'relative inline-flex h-[34px] max-w-[270px] items-center gap-1.5 rounded-lg bg-muted px-2.5 text-[13px] whitespace-nowrap hover:bg-accent max-md:h-11'
// No id and no name has a space at its start.
const SEVERAL = ' several'

/**
 * A filter with one choice: a real select, invisible over the drawn box. An old
 * address can hold several values; a choice replaces them. With `anyLabel` the
 * first choice is no filter.
 */
export function FilterBox<T extends string>({ label, value, options, onChange, anyLabel }: {
  label: string
  value: T[]
  options: { value: T; label: string }[]
  onChange: (value: T[]) => void
  anyLabel?: string
}) {
  const several = value.length > 1
  const text = several ? `${value.length} selected` : options.find(option => option.value === value[0])?.label ?? anyLabel
  return (
    <div className={`${BOX} outline-offset-2 outline-ring has-[:focus-visible]:outline-2`}>
      <span aria-hidden="true" className="text-muted-foreground">{label}</span>
      <span aria-hidden="true" className="truncate">{text}</span>
      <ChevronDown aria-hidden="true" className="ml-0.5 size-3.5 shrink-0 text-muted-foreground" />
      <select
        aria-label={label}
        value={several ? SEVERAL : value[0] ?? ''}
        onChange={event => onChange(event.target.value ? [event.target.value as T] : [])}
        className="absolute inset-0 size-full cursor-pointer bg-popover opacity-0 max-md:text-base"
      >
        {/* Without it the select would stand on the first choice, which then could not be chosen. */}
        {several ? <option value={SEVERAL} hidden disabled>{text}</option> : null}
        {anyLabel ? <option value="">{anyLabel}</option> : null}
        {options.map(option => <option key={option.value} value={option.value}>{option.label}</option>)}
      </select>
    </div>
  )
}

/** A filter that a link set and no box shows. A click takes it off. */
export function FilterChip({ children, onRemove }: { children: ReactNode; onRemove: (event: MouseEvent) => void }) {
  return (
    <button type="button" onClick={onRemove} className={`${BOX} cursor-pointer`}>
      <span className="sr-only">Remove filter:</span>{' '}
      <span className="truncate">{children}</span>
      <X aria-hidden="true" className="size-[13px] shrink-0 text-muted-foreground" />
    </button>
  )
}
