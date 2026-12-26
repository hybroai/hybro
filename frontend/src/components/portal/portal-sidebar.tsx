'use client'

import { useId, useLayoutEffect, useRef, useState, type MouseEvent, type Ref } from 'react'
import Link from 'next/link'
import { usePathname } from 'next/navigation'
import { ArrowLeft, BookOpen, ChevronDown, ChevronRight, SquarePen } from 'lucide-react'
import { DiscordIcon, GithubIcon, LinkedInIcon, XIcon } from '@/components/icons'
import { NavUser } from '@/components/nav-user'
import { ChatHistory } from '@/components/portal/chat-history'
import { Button } from '@/components/ui/button'
import { useRoomHistory } from '@/hooks/useRoomHistory'
import { useSessions, waitingOnOwnerCount } from '@/hooks/useSessions'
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

function isIn(pathname: string, entry: NavEntry) {
  return [entry.url, ...(entry.paths ?? [])].some(path => pathname === path || pathname.startsWith(`${path}/`))
}

function EntryLink({ entry, current, open, count, onClick, ref }: {
  entry: NavEntry
  current: boolean
  /** Its pages show below it. */
  open?: boolean
  count?: number
  onClick: (event: MouseEvent) => void
  ref?: Ref<HTMLAnchorElement>
}) {
  const Arrow = open ? ChevronDown : ChevronRight
  return (
    <Link
      ref={ref}
      href={entry.url}
      prefetch={false}
      aria-current={current ? 'page' : undefined}
      aria-expanded={entry.pages ? open : undefined}
      aria-label={count ? `${entry.name}, ${count} need input` : undefined}
      onClick={onClick}
      className={cn(ROW, open && 'text-foreground', current && 'bg-sidebar-accent text-sidebar-accent-foreground hover:bg-sidebar-accent')}
    >
      <entry.icon className="size-[17px]" strokeWidth={1.6} />
      <span className="flex-1 truncate">{entry.name}</span>
      {count ? <span className="rounded-md bg-status-warning-soft px-1.5 text-xs font-medium text-status-warning">{count}</span> : null}
      {entry.pages || entry.ownMenu ? <Arrow className="size-3.5 opacity-70" strokeWidth={1.6} /> : null}
    </Link>
  )
}

/** The whole menu, from the pages to the user. `onClose` closes it where it is a sheet, on a phone. */
export function PortalSidebar({ onClose }: { onClose: () => void }) {
  const { user } = useUser()
  const userId = user?.id ?? ''
  const pathname = usePathname()
  const groupId = useId()

  // `shut`: the open part of this section, its pages or Chat's menu, is closed. A new page opens it again.
  const [section, setSection] = useState({ pathname, shut: false })
  if (section.pathname !== pathname) setSection({ pathname, shut: false })
  const setShut = (shut: boolean) => setSection({ pathname, shut })

  const inChat = CONSUMER_NAV.some(({ entries }) => entries.some(entry => entry.ownMenu && isIn(pathname, entry)))
  const showsChat = inChat && !section.shut

  // Chat's menu and the main menu replace each other, and the clicked link goes with them.
  // So the focus moves into the menu that the click asked for.
  const askedFor = useRef<'chat' | 'main' | null>(null)
  const backRef = useRef<HTMLButtonElement>(null)
  const chatRef = useRef<HTMLAnchorElement>(null)
  useLayoutEffect(() => {
    if (askedFor.current === (showsChat ? 'chat' : 'main')) (showsChat ? backRef : chatRef).current?.focus()
    askedFor.current = null
  }, [showsChat, pathname])

  const rooms = useRoomHistory({ userId, enabled: Boolean(user) })
  const sessions = useSessions({ userId, enabled: Boolean(user) })
  const counts: Record<string, number | undefined> = {
    [routes.chat]: rooms.data?.items.filter(item => item.status === 'awaiting_input').length,
    [routes.sessions]: waitingOnOwnerCount(sessions.data?.sessions),
  }

  const onEntryClick = (event: MouseEvent, entry: NavEntry) => {
    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return
    if (!entry.pages && !entry.ownMenu) return onClose()
    if (entry.ownMenu) askedFor.current = 'chat'
    if (isIn(pathname, entry)) {
      event.preventDefault()
      setShut(!section.shut)
    }
  }

  return (
    <nav aria-label="Console" className="flex min-h-0 min-w-0 flex-1 flex-col bg-sidebar text-sidebar-foreground">
      {/* `relative` holds the hidden status words of the chats, which are placed absolutely. */}
      <div className="relative min-h-0 flex-1 overflow-y-auto p-2.5">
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
              <ChatHistory enabled={Boolean(user)} userId={userId} onClose={onClose} />
            </div>
          </>
        ) : CONSUMER_NAV.map(({ label, entries }) => (
          <div key={label ?? 'first'}>
            {label ? <p id={`${groupId}-${label}`} className="px-2.5 pt-[18px] pb-1.5 text-xs leading-[18px]">{label}</p> : null}
            <ul aria-labelledby={label ? `${groupId}-${label}` : undefined}>
              {entries.map(entry => {
                const inSection = isIn(pathname, entry)
                const open = Boolean(entry.pages) && inSection && !section.shut
                return (
                  <li key={entry.name}>
                    <EntryLink
                      ref={entry.ownMenu ? chatRef : undefined}
                      entry={entry}
                      current={inSection && !open}
                      open={open}
                      count={counts[entry.url]}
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

      <div className="px-2.5 pt-2 pb-2.5">
        <a href={DOCS_URL} target="_blank" rel="noopener noreferrer" aria-label="Documentation, opens in a new tab" className={ROW}>
          <BookOpen className="size-[17px]" strokeWidth={1.6} />
          Documentation
        </a>
        <ul aria-label="Community" className="-ml-[3px] flex gap-1 pt-0.5 md:ml-0">
          {COMMUNITY.map(({ name, url, icon: Icon }) => (
            <li key={name}>
              <a
                href={url}
                target="_blank"
                rel="noopener noreferrer"
                title={name}
                aria-label={`${name}, opens in a new tab`}
                className="flex size-11 items-center justify-center rounded-lg transition-colors hover:bg-accent hover:text-foreground md:size-9"
              >
                <Icon className="size-[17px]" />
              </a>
            </li>
          ))}
        </ul>
        <div className="mt-2 border-t border-sidebar-border pt-2">
          <NavUser onClose={onClose} />
        </div>
      </div>
    </nav>
  )
}
