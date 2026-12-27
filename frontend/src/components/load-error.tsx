import type { ReactNode } from 'react'
import { Button } from '@/components/ui/button'

/** Stands where something could not load. */
export function LoadError({ children, onRetry }: { children: ReactNode; onRetry: () => void }) {
  return (
    <p role="alert" className="flex flex-wrap items-center gap-3 py-8 text-[13.5px]">
      {children}
      <Button type="button" variant="secondary" size="console" onClick={onRetry}>Retry</Button>
    </p>
  )
}
