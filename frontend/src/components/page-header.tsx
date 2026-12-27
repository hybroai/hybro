import type { ReactNode, Ref } from 'react'

/** `action` is the page's own button, at the right. With `titleRef` code can move the focus to the title. */
export function PageHeader({ title, description, action, titleRef }: { title: string; description?: string; action?: ReactNode; titleRef?: Ref<HTMLHeadingElement> }) {
  return (
    <header className="flex min-w-0 flex-wrap items-start justify-between gap-4">
      <div className="flex min-w-0 flex-col gap-1">
        <h1 ref={titleRef} tabIndex={titleRef ? -1 : undefined} className="font-title text-[29px] leading-tight outline-none">{title}</h1>
        {description ? <p className="text-[13px] text-muted-foreground">{description}</p> : null}
      </div>
      {action}
    </header>
  )
}
