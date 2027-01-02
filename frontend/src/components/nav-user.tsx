'use client'

import { useRef, useState } from 'react'
import Link from 'next/link'
import { usePathname } from 'next/navigation'
import { ChevronsUpDown, LogOut, Monitor, Moon, Sun, UserRound } from 'lucide-react'
import { useTheme } from 'next-themes'
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuSeparator,
  DropdownMenuSub,
  DropdownMenuSubContent,
  DropdownMenuSubTrigger,
  DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu'
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip'
import { useAuthClient, useUser } from '@/lib/auth'
import { routes } from '@/lib/routes'
import { cn, initials } from '@/lib/utils'

const THEMES = [
  { value: 'light', label: 'Light', icon: Sun },
  { value: 'dark', label: 'Dark', icon: Moon },
  { value: 'system', label: 'System', icon: Monitor },
]

/** `onClose` closes the phone menu. */
export function NavUser({ onClose, collapsed = false }: { onClose: () => void; collapsed?: boolean }) {
  const { user } = useUser()
  const { signOut } = useAuthClient()
  const pathname = usePathname()
  const { theme, setTheme } = useTheme()
  const [open, setOpen] = useState(false)
  const leaving = useRef(false)
  const [themesOpen, setThemesOpen] = useState(false)
  const ThemeIcon = THEMES.find(({ value }) => value === theme)?.icon ?? Monitor

  if (!user) return null

  const displayName = user.fullName.trim().toLowerCase() === 'owner' ? 'Owner' : user.fullName

  const trigger = (
    <DropdownMenuTrigger asChild>
      <button
        type="button"
        aria-current={pathname === routes.account ? 'page' : undefined}
        className={cn(
          'flex cursor-pointer items-center rounded-lg text-left transition-colors hover:bg-accent data-[state=open]:bg-accent aria-[current=page]:bg-accent',
          collapsed ? 'size-9 justify-center p-0' : 'min-h-[52px] w-full gap-[11px] p-2',
        )}
      >
        <span aria-hidden="true" className="flex size-8 shrink-0 items-center justify-center rounded-full bg-secondary text-xs font-medium text-foreground">
          {initials(user.fullName)}
        </span>
        <span className={collapsed ? 'sr-only' : 'min-w-0 flex-1 text-xs leading-[18px] text-muted-foreground'}>
          {user.fullName.trim().toLowerCase() === 'owner' ? null : <span className="block truncate">{user.fullName}</span>}{' '}
          Owner <span className="sr-only">Account menu</span>
        </span>
        {collapsed ? null : <ChevronsUpDown className="size-[15px] shrink-0 text-muted-foreground" strokeWidth={1.6} />}
      </button>
    </DropdownMenuTrigger>
  )

  return (
    <DropdownMenu open={open} onOpenChange={setOpen}>
      {collapsed ? (
        <Tooltip>
          <TooltipTrigger asChild>{trigger}</TooltipTrigger>
          <TooltipContent side="right">{displayName}</TooltipContent>
        </Tooltip>
      ) : trigger}
      <DropdownMenuContent
        side={collapsed ? 'right' : 'top'}
        align={collapsed ? 'end' : 'start'}
        sideOffset={8}
        className={collapsed ? 'w-48' : 'w-(--radix-dropdown-menu-trigger-width)'}
        // The phone menu closes only once this one is gone: when both close at
        // the same moment, Radix leaves the whole page without mouse and touch.
        onCloseAutoFocus={() => {
          if (leaving.current) onClose()
          leaving.current = false
        }}
      >
        <DropdownMenuItem asChild>
          {/* Closes the menu itself: Radix leaves it open when something else stops the click. */}
          <Link href={routes.account} onClick={() => {
            leaving.current = true
            setOpen(false)
          }}>
            <UserRound />
            Account
          </Link>
        </DropdownMenuItem>
        <DropdownMenuSub open={themesOpen} onOpenChange={setThemesOpen}>
          <DropdownMenuSubTrigger className="gap-2">
            <ThemeIcon className="size-4 text-muted-foreground" />
            Theme
          </DropdownMenuSubTrigger>
          <DropdownMenuSubContent>
            <DropdownMenuRadioGroup value={theme} onValueChange={value => {
              setTheme(value)
              setThemesOpen(false)
            }}>
              {THEMES.map(({ value, label, icon: Icon }) => (
                // The user menu stays open, so the owner sees the theme before leaving it.
                <DropdownMenuRadioItem key={value} value={value} onSelect={event => event.preventDefault()}>
                  <Icon />
                  {label}
                </DropdownMenuRadioItem>
              ))}
            </DropdownMenuRadioGroup>
          </DropdownMenuSubContent>
        </DropdownMenuSub>
        <DropdownMenuSeparator />
        <DropdownMenuItem onSelect={() => signOut()}>
          <LogOut />
          Sign out
        </DropdownMenuItem>
      </DropdownMenuContent>
    </DropdownMenu>
  )
}
