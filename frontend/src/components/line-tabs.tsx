'use client'

import { useEffect, useRef, type ReactNode } from 'react'
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs'
import { cn } from '@/lib/utils'

/** Tabs on a line. `children` is the content of the open one. A row that is too long scrolls by itself. */
export function LineTabs({ label, tabs, value, onChange, className, children }: {
  label: string
  tabs: { id: string; label: string }[]
  value: string
  onChange: (id: string) => void
  /** Of the content. */
  className?: string
  children: ReactNode
}) {
  const row = useRef<HTMLDivElement>(null)
  // Only the row moves: `scrollIntoView` would move the page too.
  useEffect(() => {
    const open = row.current?.querySelector<HTMLElement>('[data-state=active]')
    if (!row.current || !open) return
    const end = open.offsetLeft + open.offsetWidth - row.current.clientWidth
    row.current.scrollLeft = Math.min(open.offsetLeft, Math.max(end, row.current.scrollLeft))
  }, [value])

  return (
    <Tabs value={value} onValueChange={onChange} className="min-w-0 gap-0">
      <TabsList ref={row} variant="line" aria-label={label} className="relative w-full justify-start gap-[22px] max-md:gap-3 overflow-x-auto border-b p-0 [scrollbar-width:none] group-data-[orientation=horizontal]/tabs:h-auto">
        {tabs.map(tab => (
          <TabsTrigger
            key={tab.id}
            value={tab.id}
            className="h-auto flex-none rounded-none px-0 pt-2 focus-visible:-outline-offset-1 pb-2.5 text-[13.5px] font-normal group-data-[orientation=horizontal]/tabs:after:bottom-0 max-md:min-h-11"
          >
            {tab.label}
          </TabsTrigger>
        ))}
      </TabsList>
      <TabsContent value={value} className={cn('min-w-0', className)}>{children}</TabsContent>
    </Tabs>
  )
}
