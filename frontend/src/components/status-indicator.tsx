import { cn } from '@/lib/utils'
import { STATUS_LOOK, type StatusView } from '@/lib/status'

export function StatusIndicator({ view, hideLabel = false, className }: {
  view: StatusView
  hideLabel?: boolean
  className?: string
}) {
  const { icon: Icon, text } = STATUS_LOOK[view.tone]
  return (
    <span className={cn('inline-flex items-center gap-1.5 text-xs', text, className)}>
      <Icon aria-hidden="true" className={cn('size-[15px] shrink-0', view.tone === 'running' && 'motion-safe:animate-spin')} />
      <span className={cn(hideLabel && 'sr-only')}>{view.label}</span>
    </span>
  )
}
