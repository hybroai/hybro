import { useId, type ReactNode } from 'react'
import Link from 'next/link'
import {
  Breadcrumb, BreadcrumbItem, BreadcrumbLink, BreadcrumbList, BreadcrumbPage, BreadcrumbSeparator,
} from '@/components/ui/breadcrumb'

/** The page of one thing, below the list it belongs to. No title while it loads or is not there. */
export function PageShell({ parent, title, children }: { parent: { name: string; href: string }; title?: string; children: ReactNode }) {
  return (
    <div className="flex flex-col gap-6 px-8 pt-[30px] pb-12 max-md:px-3.5 max-md:pt-5">
      <Breadcrumb className="-mb-3.5">
        <BreadcrumbList className="flex-nowrap gap-2 text-[13px] sm:gap-2">
          <BreadcrumbItem><BreadcrumbLink asChild><Link href={parent.href}>{parent.name}</Link></BreadcrumbLink></BreadcrumbItem>
          {title ? (
            <>
              <BreadcrumbSeparator />
              <BreadcrumbItem className="min-w-0"><BreadcrumbPage className="truncate text-muted-foreground">{title}</BreadcrumbPage></BreadcrumbItem>
            </>
          ) : null}
        </BreadcrumbList>
      </Breadcrumb>
      {children}
    </div>
  )
}

/** One part of such a page, under its title. */
export function PageSection({ title, children }: { title: string; children: ReactNode }) {
  const id = useId()
  return (
    <section aria-labelledby={id} className="max-w-[820px]">
      <h2 id={id} className="mb-2 text-[15px] font-medium">{title}</h2>
      {children}
    </section>
  )
}
