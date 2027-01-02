'use client'

import { useEffect, useEffectEvent, useState, useSyncExternalStore, type ReactNode } from 'react'
import Link from 'next/link'
import { Menu, PanelLeft } from 'lucide-react'
import { Logo, LogoMark } from '@/components/logo'
import { NotificationsBell } from '@/components/notifications/notifications-bell'
import { ConsoleSearch } from '@/components/portal/console-search'
import { PortalSidebar } from '@/components/portal/portal-sidebar'
import { Button } from '@/components/ui/button'
import { Sheet, SheetContent, SheetTitle, SheetTrigger } from '@/components/ui/sheet'
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip'
import { useIsMobile } from '@/hooks/use-mobile'
import { routes } from '@/lib/routes'
import { cn } from '@/lib/utils'

const SIDEBAR_STORAGE_KEY = 'hybro_sidebar_collapsed'

let fallbackCollapsed = false
const sidebarListeners = new Set<() => void>()

function subscribeSidebar(listener: () => void) {
  sidebarListeners.add(listener)
  window.addEventListener('storage', listener)
  return () => {
    sidebarListeners.delete(listener)
    window.removeEventListener('storage', listener)
  }
}

function readSidebarCollapsed() {
  try {
    return window.localStorage.getItem(SIDEBAR_STORAGE_KEY) === 'true'
  } catch {
    return fallbackCollapsed
  }
}

function writeSidebarCollapsed(next: boolean) {
  fallbackCollapsed = next
  try {
    if (next) window.localStorage.setItem(SIDEBAR_STORAGE_KEY, 'true')
    else window.localStorage.removeItem(SIDEBAR_STORAGE_KEY)
  } catch {
    // Private browsing or blocked storage: keep state in memory for this session.
  }
  sidebarListeners.forEach(listener => listener())
}

const subscribeNoop = () => () => {}
const useIsMac = () => useSyncExternalStore(subscribeNoop, () => /^(Mac|iP)/.test(navigator.platform), () => null)
const isComposing = (event: KeyboardEvent) => event.isComposing || event.keyCode === 229

/** The frame of every portal page: the top bar, and the menu beside the page, or in a sheet on a phone. */
export function PortalFrame({ children }: { children: ReactNode }) {
  const isPhone = useIsMobile()
  const isMac = useIsMac()
  const [open, setOpen] = useState(false)
  const collapsed = useSyncExternalStore(subscribeSidebar, readSidebarCollapsed, () => false)
  if (open && !isPhone) setOpen(false)
  const closeMenu = () => setOpen(false)
  const toggleCollapsed = () => writeSidebarCollapsed(!collapsed)

  const onKey = useEffectEvent((event: KeyboardEvent) => {
    const wanted = isMac ? event.metaKey && !event.ctrlKey : event.ctrlKey && !event.metaKey
    if (!wanted || event.key.toLowerCase() !== 'b' || event.shiftKey || event.altKey || isComposing(event)) return
    if (event.target instanceof HTMLElement && (event.target.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(event.target.tagName))) return
    if (document.querySelector('[aria-modal=true]')) return
    event.preventDefault()
    if (event.repeat) return
    if (isPhone) setOpen(prev => !prev)
    else toggleCollapsed()
  })

  useEffect(() => {
    const listener = (event: KeyboardEvent) => onKey(event)
    window.addEventListener('keydown', listener)
    return () => window.removeEventListener('keydown', listener)
  }, [])

  const toggleLabel = collapsed ? 'Expand sidebar' : 'Collapse sidebar'

  return (
    <Sheet open={open} onOpenChange={setOpen}>
      <div className="flex min-h-dvh flex-col pt-(--topbar-height)">
        {/* Fixed, not sticky: a sticky bar lies in the page's scroll padding, so a focus in it would scroll the page. */}
        <header className="fixed inset-x-0 top-0 z-40 grid h-(--topbar-height) grid-cols-[auto_minmax(0,1fr)_auto] items-center gap-4 border-b border-sidebar-border bg-sidebar px-2.5 max-md:gap-2 md:pr-4 min-[1000px]:grid-cols-[minmax(0,1fr)_minmax(0,440px)_minmax(0,1fr)]">
          <div className="flex min-w-0 items-center gap-2">
            <SheetTrigger asChild>
              <Button variant="ghost" size="icon" aria-label="Menu" className="size-11 md:hidden">
                <Menu />
              </Button>
            </SheetTrigger>
            <Tooltip>
              <TooltipTrigger asChild>
                <Button
                  variant="ghost"
                  size="icon"
                  aria-label={toggleLabel}
                  aria-expanded={!collapsed}
                  aria-controls="portal-sidebar"
                  aria-keyshortcuts={isMac === null ? undefined : isMac ? 'Meta+B' : 'Control+B'}
                  onClick={toggleCollapsed}
                  className={cn(
                    'hidden size-9 text-sidebar-foreground hover:bg-accent hover:text-foreground md:inline-flex',
                    collapsed ? 'hover:cursor-e-resize' : 'hover:cursor-w-resize',
                  )}
                >
                  <PanelLeft className="size-[17px]" strokeWidth={1.6} aria-hidden="true" />
                </Button>
              </TooltipTrigger>
              <TooltipContent side="bottom">{toggleLabel}</TooltipContent>
            </Tooltip>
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
          <div
            id="portal-sidebar"
            data-collapsed={collapsed || undefined}
            className={cn(
              'sticky top-(--topbar-height) hidden h-[calc(100dvh-var(--topbar-height)-var(--cookie-banner-height,0px))] shrink-0 transition-[width] duration-200 ease-out md:flex',
              collapsed ? 'w-14' : 'w-53 lg:w-62',
            )}
          >
            {!isPhone && (
              <PortalSidebar
                collapsed={collapsed}
                onExpand={() => writeSidebarCollapsed(false)}
                onClose={closeMenu}
              />
            )}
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
