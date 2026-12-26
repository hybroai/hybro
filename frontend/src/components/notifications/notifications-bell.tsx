'use client'

import { useEffect, useRef } from 'react'
import { usePathname } from 'next/navigation'
import { Bell } from 'lucide-react'
import { useNotifications } from '@/hooks/useNotifications'
import { useUser } from '@/lib/auth'
import { useNotificationsStore } from '@/stores/notifications-store'
import { CountBadge, NotificationsPane } from './notifications-pane'

/** The number of things that wait for the owner, and the pane where they are answered. */
export function NotificationsBell() {
  const { user } = useUser()
  const userId = user?.id ?? ''
  const { approvals, questions, count } = useNotifications({ userId, enabled: Boolean(user) })
  const { open, setOpen } = useNotificationsStore()
  const bell = useRef<HTMLButtonElement>(null)

  // Another page closes the pane.
  const pathname = usePathname()
  useEffect(() => () => setOpen(false), [pathname, setOpen])

  return (
    <>
      <button
        ref={bell}
        type="button"
        aria-label={count ? `Notifications, ${count} waiting` : 'Notifications'}
        aria-expanded={open}
        onClick={() => setOpen(!open)}
        className="ml-auto inline-flex h-11 min-w-11 cursor-pointer items-center justify-center gap-[7px] rounded-[7px] px-2.5 text-[13px] whitespace-nowrap text-muted-foreground hover:bg-accent hover:text-foreground md:h-8"
      >
        <Bell className="size-4" strokeWidth={1.6} aria-hidden="true" />
        <span className="max-md:hidden">Notifications</span>
        {count ? <CountBadge>{count}</CountBadge> : null}
      </button>
      {open ? <NotificationsPane userId={userId} approvals={approvals} questions={questions} count={count} bell={bell} /> : null}
    </>
  )
}
