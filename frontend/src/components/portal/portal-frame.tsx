'use client'

import { useState, type ReactNode } from 'react'
import Link from 'next/link'
import { Menu } from 'lucide-react'
import { Logo, LogoMark } from '@/components/logo'
import { NotificationsBell } from '@/components/notifications/notifications-bell'
import { ConsoleSearch } from '@/components/portal/console-search'
import { PortalSidebar } from '@/components/portal/portal-sidebar'
import { Button } from '@/components/ui/button'
import { Sheet, SheetContent, SheetTitle, SheetTrigger } from '@/components/ui/sheet'
import { useIsMobile } from '@/hooks/use-mobile'
import { routes } from '@/lib/routes'

/** The frame of every portal page: the top bar, and the menu beside the page, or in a sheet on a phone. */
export function PortalFrame({ children }: { children: ReactNode }) {
  const isPhone = useIsMobile()
  const [open, setOpen] = useState(false)
  if (open && !isPhone) setOpen(false)
  const closeMenu = () => setOpen(false)

  return (
    <Sheet open={open} onOpenChange={setOpen}>
      <div className="flex min-h-dvh flex-col pt-(--topbar-height)">
        {/* Fixed, not sticky: a sticky bar lies in the page's scroll padding, so a focus in it would scroll the page. */}
        <header className="fixed inset-x-0 top-0 z-40 grid h-(--topbar-height) grid-cols-[auto_minmax(0,1fr)_auto] items-center gap-4 border-b border-sidebar-border bg-sidebar px-2.5 max-md:gap-2 md:px-4 min-[1000px]:grid-cols-[minmax(0,1fr)_minmax(0,440px)_minmax(0,1fr)]">
          <div className="flex min-w-0 items-center gap-2">
            <SheetTrigger asChild>
              <Button variant="ghost" size="icon" aria-label="Menu" className="size-11 md:hidden">
                <Menu />
              </Button>
            </SheetTrigger>
            <Link
              href={routes.overview}
              aria-label="Hybro, go to Overview"
              className="flex h-11 items-center gap-2 font-title text-[21px] tracking-[-.01em] md:h-auto"
            >
              <LogoMark className="h-[20px]" />
              <span>
                <Logo />
              </span>
            </Link>
          </div>
          <ConsoleSearch />
          <div className="flex justify-end">
            <NotificationsBell />
          </div>
        </header>
        <div className="flex flex-1">
          <div className="sticky top-(--topbar-height) hidden h-[calc(100dvh-var(--topbar-height)-var(--cookie-banner-height,0px))] w-53 shrink-0 md:flex lg:w-62">
            {!isPhone && <PortalSidebar onClose={closeMenu} />}
          </div>
          <main className="flex min-w-0 flex-1 flex-col">{children}</main>
        </div>
      </div>
      {/* The menu takes the first focus itself: Radix would pick the first button, which is the user's at the end. */}
      <SheetContent
        side="left"
        aria-describedby={undefined}
        onOpenAutoFocus={event => {
          event.preventDefault()
          ;(event.currentTarget as HTMLElement).focus()
        }}
        className="top-(--topbar-height) bottom-[var(--cookie-banner-height,0px)] h-auto w-67 gap-0 border-r-0 outline-none [&>button]:hidden"
      >
        <SheetTitle className="sr-only">Menu</SheetTitle>
        <PortalSidebar onClose={closeMenu} />
      </SheetContent>
    </Sheet>
  )
}
