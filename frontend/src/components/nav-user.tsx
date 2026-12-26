'use client'

import { useState } from 'react'
import { ChevronsUpDown, LogOut, Monitor, Moon, Sun, UserRound } from 'lucide-react'
import { useTheme } from 'next-themes'
import { useSettingsDialog } from '@/components/settings/settings-dialog-provider'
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
import { useAuthClient, useUser } from '@/lib/auth'
import { initials } from '@/lib/utils'

const THEMES = [
  { value: 'light', label: 'Light', icon: Sun },
  { value: 'dark', label: 'Dark', icon: Moon },
  { value: 'system', label: 'System', icon: Monitor },
]

/** `onClose` closes the phone menu, so the account window does not open above it. */
export function NavUser({ onClose }: { onClose: () => void }) {
  const { user } = useUser()
  const { signOut } = useAuthClient()
  const { openSettings } = useSettingsDialog()
  const { theme, setTheme } = useTheme()
  const [themesOpen, setThemesOpen] = useState(false)
  const ThemeIcon = THEMES.find(({ value }) => value === theme)?.icon ?? Monitor

  if (!user) return null

  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <button
          type="button"
          className="flex w-full cursor-pointer items-center gap-[11px] rounded-lg p-2 text-left transition-colors hover:bg-accent data-[state=open]:bg-accent"
        >
          <span aria-hidden="true" className="flex size-8 shrink-0 items-center justify-center rounded-full bg-secondary text-xs font-medium text-foreground">
            {initials(user.fullName)}
          </span>
          <span className="min-w-0 flex-1 text-xs leading-[1.35] text-muted-foreground">
            <span className="block truncate text-[13.5px] text-foreground">{user.fullName}</span>{' '}
            Owner <span className="sr-only">Account menu</span>
          </span>
          <ChevronsUpDown className="size-[15px] shrink-0 text-muted-foreground" />
        </button>
      </DropdownMenuTrigger>
      <DropdownMenuContent side="top" align="start" sideOffset={8} className="w-(--radix-dropdown-menu-trigger-width)">
        <DropdownMenuItem onSelect={() => {
          onClose()
          openSettings()
        }}>
          <UserRound />
          Account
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
