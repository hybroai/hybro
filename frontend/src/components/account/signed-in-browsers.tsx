'use client'

import { useRef, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { Loader2 } from 'lucide-react'
import { toast } from 'sonner'
import { FormGroup2 } from '@/components/settings/form-rows'
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from '@/components/ui/alert-dialog'
import { Button } from '@/components/ui/button'
import { ApiError } from '@/lib/api-client'
import { accountErrorMessage, listBrowsers, revokeBrowser, type BrowserSession } from '@/lib/api/account'

export const browsersQueryKey = ['account', 'browsers'] as const

// The first that fits counts: Edge and Chrome also name Safari, and Android also names Linux.
const BROWSERS: [RegExp, string][] = [
  [/Edg(iOS|A)?\//, 'Edge'], [/(Firefox|FxiOS)\//, 'Firefox'], [/(Chrome|CriOS)\//, 'Chrome'], [/Safari\//, 'Safari'],
]
const SYSTEMS: [RegExp, string][] = [
  [/iPhone/, 'iPhone'], [/iPad/, 'iPad'], [/Android/, 'Android'], [/Windows/, 'Windows'], [/Macintosh/, 'Mac'], [/Linux|X11/, 'Linux'],
]

/** A short name for the text a browser sends about itself. */
export function describeBrowser(userAgent: string): string {
  const find = (names: [RegExp, string][]) => names.find(([pattern]) => pattern.test(userAgent))?.[1]
  const browser = find(BROWSERS)
  const system = find(SYSTEMS)
  if (!browser) return userAgent ? 'Browser' : 'Unknown browser'
  return system ? `${browser} on ${system}` : browser
}

/** "today", "yesterday" or "Dec 9", with the year when it is another one. */
function day(value: string): string {
  const date = new Date(value)
  const now = new Date()
  if (date.toDateString() === now.toDateString()) return 'today'
  if (date.toDateString() === new Date(now.getFullYear(), now.getMonth(), now.getDate() - 1).toDateString()) return 'yesterday'
  const year = date.getFullYear() === now.getFullYear() ? undefined : 'numeric'
  return date.toLocaleDateString('en-US', { month: 'short', day: 'numeric', year })
}

async function endSignIn(id: string) {
  try {
    await revokeBrowser(id)
  } catch (failure) {
    // Already gone, which is what was asked for.
    if (!(failure instanceof ApiError && failure.status === 404)) throw failure
  }
}

/** The browsers signed in as the owner. The one in use has no button: "Sign out" in the user menu is its only way out. */
export function SignedInBrowsers() {
  const queryClient = useQueryClient()
  const { data, error, isPending, refetch } = useQuery({ queryKey: browsersQueryKey, queryFn: listBrowsers })
  const [asking, setAsking] = useState(false)
  // The browser that is being signed out, or all others.
  const [busy, setBusy] = useState<string | null>(null)
  const heading = useRef<HTMLHeadingElement>(null)
  const allButton = useRef<HTMLButtonElement>(null)
  const signedOut = useRef(false)
  const others = data?.items.filter(browser => !browser.current) ?? []

  async function signOut(browser: BrowserSession) {
    if (busy) return
    const name = describeBrowser(browser.user_agent)
    setBusy(browser.id)
    try {
      await endSignIn(browser.id)
      toast.success(`${name} is signed out.`)
      // Its button is about to go.
      heading.current?.focus()
    } catch (failure) {
      toast.error(accountErrorMessage(failure, `${name} could not be signed out. Try again.`))
    }
    await queryClient.invalidateQueries({ queryKey: browsersQueryKey })
    setBusy(null)
  }

  async function signOutOthers() {
    if (busy) return
    setBusy('others')
    let done = 0
    let total = others.length
    try {
      // Read again: one may have signed in since the page opened.
      const current = (await listBrowsers()).items.filter(browser => !browser.current)
      total = current.length
      for (const browser of current) {
        await endSignIn(browser.id)
        done += 1
      }
      toast.success('Every other browser is signed out.')
    } catch {
      toast.error(`Only ${done} of ${total} browsers could be signed out. Try again.`)
    }
    await queryClient.invalidateQueries({ queryKey: browsersQueryKey })
    signedOut.current = done > 0
    setBusy(null)
    setAsking(false)
  }

  return (
    <FormGroup2 title="Signed-in browsers" help="Sign out any that you do not recognize." headingRef={heading}>
      {data ? (
        <>
          <ul aria-label="Signed-in browsers" className="flex flex-col gap-[18px]">
            {data.items.map(browser => {
              const name = describeBrowser(browser.user_agent)
              return (
                <li key={browser.id} className="flex min-h-9 items-center justify-between gap-3.5">
                  <div className="min-w-0">
                    <b className="block text-sm font-medium" title={browser.user_agent || undefined}>{name}</b>
                    <span id={`browser-${browser.id}`} className="block text-[13px] text-muted-foreground">
                      {browser.current ? `Signed in ${day(browser.created_at)}` : `Last used ${day(browser.last_used_at)}, signed in ${day(browser.created_at)}`}
                    </span>
                  </div>
                  {browser.current ? <span className="shrink-0 text-[13px] text-muted-foreground">This browser</span> : (
                    <Button variant="secondary" size="console" aria-label={`Sign out ${name}`} aria-describedby={`browser-${browser.id}`} aria-disabled={busy !== null} onClick={() => void signOut(browser)}>
                      {busy === browser.id ? <Loader2 className="animate-spin" aria-hidden="true" /> : null}
                      Sign out
                    </Button>
                  )}
                </li>
              )
            })}
          </ul>
          {others.length > 1 ? (
            <Button ref={allButton} variant="secondary" size="console" className="w-fit" aria-disabled={busy !== null} onClick={() => { if (!busy) setAsking(true) }}>
              Sign out all others
            </Button>
          ) : null}
        </>
      ) : isPending ? <p className="text-[13px] text-muted-foreground">Loading…</p> : (
        <div role="alert" className="flex flex-col items-start gap-3 text-[13px]">
          {accountErrorMessage(error, 'The list could not load.')}
          <Button variant="secondary" size="console" onClick={() => void refetch()}>Try again</Button>
        </div>
      )}
      {asking ? (
        <AlertDialog open onOpenChange={open => { if (!open && !busy) setAsking(false) }}>
          <AlertDialogContent onCloseAutoFocus={event => {
            event.preventDefault()
            ;(signedOut.current ? heading : allButton).current?.focus()
            signedOut.current = false
          }}>
            <AlertDialogHeader>
              <AlertDialogTitle>Sign out all others?</AlertDialogTitle>
              <AlertDialogDescription>{`This signs out ${others.length} browsers. You stay signed in here.`}</AlertDialogDescription>
            </AlertDialogHeader>
            <AlertDialogFooter>
              <AlertDialogCancel disabled={busy !== null}>Cancel</AlertDialogCancel>
              {/* The question stays until the answers are there; aria-disabled keeps the focus. */}
              <AlertDialogAction aria-disabled={busy !== null} onClick={event => { event.preventDefault(); void signOutOthers() }}>
                {busy ? <Loader2 className="animate-spin" aria-hidden="true" /> : null}
                Sign out
              </AlertDialogAction>
            </AlertDialogFooter>
          </AlertDialogContent>
        </AlertDialog>
      ) : null}
    </FormGroup2>
  )
}
