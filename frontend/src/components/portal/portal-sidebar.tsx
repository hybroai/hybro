'use client'

import { useId, useLayoutEffect, useRef, useState, type MouseEvent, type ReactElement, type Ref } from 'react'
import Link from 'next/link'
import { usePathname } from 'next/navigation'
import { ArrowLeft, BookOpen, ChevronDown, ChevronRight, SquarePen } from 'lucide-react'
import { DiscordIcon, GithubIcon, LinkedInIcon, XIcon } from '@/components/icons'
import { NavUser } from '@/components/nav-user'
import { ChatHistory } from '@/components/portal/chat-history'
import { Button } from '@/components/ui/button'
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip'
import { useUser } from '@/lib/auth'
import { CONSUMER_NAV, type NavEntry } from '@/lib/consumer-nav'
import { DOCS_URL } from '@/lib/docs'
import { routes } from '@/lib/routes'
import { cn } from '@/lib/utils'

const NEW_CHAT: NavEntry = { name: 'New chat', url: routes.chat, icon: SquarePen }

const COMMUNITY = [
  { name: 'Discord', url: 'https://discord.gg/2S5pCKzUmJ', icon: DiscordIcon },
  { name: 'X', url: 'https://x.com/HybroAI', icon: XIcon },
  { name: 'LinkedIn', url: 'https://www.linkedin.com/company/hybroai', icon: LinkedInIcon },
  { name: 'GitHub', url: 'https://github.com/hybroai/hybro', icon: GithubIcon },
]

const ROW = 'flex h-11 w-full items-center gap-2.5 rounded-lg px-2.5 text-sm transition-colors hover:bg-accent hover:text-foreground md:h-9 [&>svg]:shrink-0'
const ICON_ROW = 'flex size-9 items-center justify-center rounded-lg text-sm transition-colors hover:bg-accent hover:text-foreground [&>svg]:shrink-0'

function isIn(pathname: string, entry: NavEntry) {
  return [entry.url, ...(entry.paths ?? [])].some(path => pathname === path || pathname.startsWith(`${path}/`))
}

function CollapsedTip({ collapsed, label, children }: { collapsed: boolean; label: string; children: ReactElement }) {
  if (!collapsed) return children
  return (
    <Tooltip>
      <TooltipTrigger asChild>{children}</TooltipTrigger>
      <TooltipContent side="right">{label}</TooltipContent>
    </Tooltip>
  )
}

function EntryLink({ entry, current, open, stays, collapsed, onClick, ref }: {
  entry: NavEntry
  current: boolean
  /** Its pages show below it. */
  open?: boolean
  /** A click only folds its pages, so a page with unsaved changes does not ask (`useLeaveGuard`). */
  stays?: boolean
  collapsed?: boolean
  onClick: (event: MouseEvent) => void
  ref?: Ref<HTMLAnchorElement>
}) {
  const Arrow = open ? ChevronDown : ChevronRight
  const link = (
    <Link
      ref={ref}
      href={entry.url}
      prefetch={false}
      aria-current={current ? 'page' : undefined}
      aria-expanded={!collapsed && entry.pages ? open : undefined}
      onClick={onClick}
      data-stays={stays || undefined}
      className={cn(
        collapsed ? ICON_ROW : ROW,
        open && 'text-foreground',
        current && 'bg-sidebar-accent text-brand hover:bg-sidebar-accent hover:text-brand',
      )}
    >
      <entry.icon className="size-[17px]" strokeWidth={1.6} aria-hidden="true" />
      {collapsed ? (
        <span className="sr-only">{entry.name}</span>
      ) : (
        <>
          <span className="flex-1 truncate">{entry.name}</span>
          {entry.pages || entry.ownMenu ? <Arrow className="size-3.5 opacity-70" strokeWidth={1.6} /> : null}
        </>
      )}
    </Link>
  )
  return <CollapsedTip collapsed={Boolean(collapsed)} label={entry.name}>{link}</CollapsedTip>
}

/** The whole menu, from the pages to the user. `onClose` closes it where it is a sheet, on a phone. */
export function PortalSidebar({
  onClose,
  collapsed = false,
  onExpand,
}: {
  onClose: () => void
  collapsed?: boolean
  onExpand?: () => void
}) {
  const { user } = useUser()
  const pathname = usePathname()
  const groupId = useId()

  // `shut`: the open part of this section, its pages or Chat's menu, is closed. A new page opens it again.
  const [section, setSection] = useState({ pathname, shut: false })
  if (section.pathname !== pathname) setSection({ pathname, shut: false })
  const setShut = (shut: boolean) => setSection({ pathname, shut })

  const inChat = CONSUMER_NAV.some(({ entries }) => entries.some(entry => entry.ownMenu && isIn(pathname, entry)))
  const showsChat = !collapsed && inChat && !section.shut

  // Chat's menu and the main menu replace each other, and the clicked link goes with them.
  // So the focus moves into the menu that the click asked for.
  const askedFor = useRef<'chat' | 'main' | null>(null)
  const backRef = useRef<HTMLButtonElement>(null)
  const chatRef = useRef<HTMLAnchorElement>(null)
  useLayoutEffect(() => {
    if (askedFor.current === (showsChat ? 'chat' : 'main')) (showsChat ? backRef : chatRef).current?.focus()
    askedFor.current = null
  }, [showsChat, pathname])

  const onEntryClick = (event: MouseEvent, entry: NavEntry) => {
    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return
    if (collapsed) {
      if ((entry.pages || entry.ownMenu) && isIn(pathname, entry)) {
        event.preventDefault()
        if (entry.ownMenu) askedFor.current = 'chat'
        setShut(false)
        onExpand?.()
      }
      return
    }
    if (!entry.pages && !entry.ownMenu) return onClose()
    if (entry.ownMenu) askedFor.current = 'chat'
    if (isIn(pathname, entry)) {
      event.preventDefault()
      setShut(!section.shut)
    }
  }

  return (
    <nav
      aria-label="Console"
      data-collapsed={collapsed || undefined}
      className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden bg-sidebar text-sidebar-foreground"
    >
      {/* `relative` holds the hidden status words of the chats, which are placed absolutely. */}
      <div className="relative min-h-0 flex-1 overflow-x-hidden overflow-y-auto p-2.5">
        {showsChat ? (
          <>
            <div className="mb-2.5 grid grid-cols-[2.75rem_1fr_2.75rem] items-center md:h-9 md:grid-cols-[2rem_1fr_2rem]">
              <Button
                ref={backRef}
                variant="ghost"
                size="icon"
                aria-label="Back to the main menu"
                className="size-11 md:size-8"
                onClick={() => {
                  askedFor.current = 'main'
                  setShut(true)
                }}
              >
                <ArrowLeft className="size-[17px]" strokeWidth={1.6} />
              </Button>
              <span className="text-center text-sm font-medium text-foreground">Chat</span>
            </div>
            <EntryLink entry={NEW_CHAT} current={pathname === routes.chat} onClick={event => onEntryClick(event, NEW_CHAT)} />
            <div className="mt-2.5">
              <ChatHistory enabled={Boolean(user)} userId={user?.id ?? ''} onClose={onClose} />
            </div>
          </>
        ) : CONSUMER_NAV.map(({ label, entries }, index) => (
          <div key={label ?? 'first'}>
            {label ? (
              collapsed ? (
                <>
                  <p id={`${groupId}-${label}`} className="sr-only">{label}</p>
                  {index > 0 ? <div role="separator" className="mx-1 my-2 border-t border-sidebar-border" /> : null}
                </>
              ) : (
                <p id={`${groupId}-${label}`} className="px-2.5 pt-[18px] pb-1.5 text-xs leading-[18px]">{label}</p>
              )
            ) : null}
            <ul
              aria-labelledby={label ? `${groupId}-${label}` : undefined}
              className={collapsed ? 'flex flex-col items-center gap-0.5' : undefined}
            >
              {entries.map(entry => {
                const inSection = isIn(pathname, entry)
                const open = !collapsed && Boolean(entry.pages) && inSection && !section.shut
                return (
                  <li key={entry.name}>
                    <EntryLink
                      ref={entry.ownMenu ? chatRef : undefined}
                      entry={entry}
                      current={inSection && !open}
                      open={open}
                      stays={Boolean(entry.pages) && inSection}
                      collapsed={collapsed}
                      onClick={event => onEntryClick(event, entry)}
                    />
                    {open ? (
                      <ul className="mt-0.5 mb-1 ml-[18px] border-l border-sidebar-border pl-2">
                        {entry.pages?.map(page => (
                          <li key={page.name}>
                            <EntryLink entry={page} current={isIn(pathname, page)} onClick={event => onEntryClick(event, page)} />
                          </li>
                        ))}
                      </ul>
                    ) : null}
                  </li>
                )
              })}
            </ul>
          </div>
        ))}
      </div>

      <div className={cn('px-2.5 pt-2 pb-2.5', collapsed && 'flex flex-col items-center')}>
        <CollapsedTip collapsed={collapsed} label="Documentation">
          <a
            href={DOCS_URL}
            target="_blank"
            rel="noopener noreferrer"
            aria-label="Documentation, opens in a new tab"
            className={collapsed ? ICON_ROW : ROW}
          >
            <BookOpen className="size-[17px]" strokeWidth={1.6} aria-hidden="true" />
            {collapsed ? null : 'Documentation'}
          </a>
        </CollapsedTip>
        <ul
          aria-label="Community"
          className={collapsed ? 'flex flex-col items-center gap-0.5 pt-0.5' : '-ml-[3px] flex gap-1 pt-0.5 md:ml-0'}
        >
          {COMMUNITY.map(({ name, url, icon: Icon }) => (
            <li key={name}>
              <CollapsedTip collapsed={collapsed} label={name}>
                <a
                  href={url}
                  target="_blank"
                  rel="noopener noreferrer"
                  title={collapsed ? undefined : name}
                  aria-label={`${name}, opens in a new tab`}
                  className="flex size-11 items-center justify-center rounded-lg transition-colors hover:bg-accent hover:text-foreground md:size-9"
                >
                  <Icon className="size-[17px]" />
                </a>
              </CollapsedTip>
            </li>
          ))}
        </ul>
        <div className={cn('mt-2 border-t border-sidebar-border pt-2', collapsed && 'flex w-full justify-center')}>
          <NavUser onClose={onClose} collapsed={collapsed} />
        </div>
      </div>
    </nav>
  )
}
