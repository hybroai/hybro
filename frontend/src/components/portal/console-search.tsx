'use client'

import { useEffect, useEffectEvent, useId, useMemo, useRef, useState, useSyncExternalStore, type KeyboardEvent as ReactKeyboardEvent, type MouseEvent } from 'react'
import Link from 'next/link'
import { useTheme } from 'next-themes'
import { Search } from 'lucide-react'
import { AgentAvatar } from '@/components/agents/agent-avatar'
import { LoadError } from '@/components/load-error'
import { Dialog, DialogClose, DialogContent, DialogTitle } from '@/components/ui/dialog'
import { useClients } from '@/hooks/useClients'
import { useDirectory } from '@/hooks/useDirectory'
import { useRules } from '@/hooks/useRules'
import { useSessions } from '@/hooks/useSessions'
import { useUser } from '@/lib/auth'
import { NOTIFICATIONS, searchConsole, THEME, type SearchItem } from '@/lib/console-search'
import { cn } from '@/lib/utils'
import { useNotificationsStore } from '@/stores/notifications-store'

const subscribe = () => () => {}
/** Null during server rendering, where nobody knows. */
const useIsMac = () => useSyncExternalStore(subscribe, () => /^(Mac|iP)/.test(navigator.platform), () => null)

/** The key belongs to an input method that writes a word; Safari marks its last one with 229 only. */
const isComposing = (event: KeyboardEvent) => event.isComposing || event.keyCode === 229

/** A key, written as its name. */
const KEY = 'rounded-[4px] bg-accent px-[5px] font-sans text-xs leading-[18px] whitespace-nowrap'

/** What closed the search: a link leaves the page, so what had the focus there goes away. */
type Reason = 'link' | 'notifications' | null

/** The search in the top bar, and the window that it and the shortcut open. */
export function ConsoleSearch() {
  const isMac = useIsMac()
  const [open, setOpen] = useState(false)
  const field = useRef<HTMLButtonElement>(null)
  const before = useRef<Element | null>(null)
  const reason = useRef<Reason>(null)
  const setNotificationsOpen = useNotificationsStore(store => store.setOpen)

  const onKey = useEffectEvent((event: KeyboardEvent) => {
    // Ctrl K on a Mac is a key of its text fields.
    const wanted = isMac ? event.metaKey && !event.ctrlKey : event.ctrlKey && !event.metaKey
    if (!wanted || event.key.toLowerCase() !== 'k' || event.shiftKey || event.altKey || isComposing(event)) return
    event.preventDefault()
    if (event.repeat) return
    // Not over another window, which would lose what is in it. Radix hides the page behind its own; the picture viewer only says that it is modal.
    if (!open && (field.current?.closest('[aria-hidden=true]') || document.querySelector('[aria-modal=true]'))) return
    setOpen(!open)
  })
  useEffect(() => {
    const listener = (event: KeyboardEvent) => onKey(event)
    window.addEventListener('keydown', listener)
    return () => window.removeEventListener('keydown', listener)
  }, [])

  return (
    <>
      <button
        ref={field}
        type="button"
        aria-haspopup="dialog"
        aria-expanded={open}
        aria-keyshortcuts={isMac === null ? undefined : isMac ? 'Meta+K' : 'Control+K'}
        onClick={() => setOpen(true)}
        className="flex h-11 w-full min-w-0 cursor-pointer items-center gap-2 rounded-lg bg-search pr-2 pl-2.5 text-[13px] text-muted-foreground transition-colors hover:bg-accent md:h-8"
      >
        <Search className="size-4 shrink-0" strokeWidth={1.6} aria-hidden="true" />
        <span className="truncate">Search Console...</span>
        {isMac === null ? null : <kbd aria-hidden="true" className={cn(KEY, 'ml-auto shrink-0 max-md:hidden')}>{isMac ? '⌘ K' : 'Ctrl K'}</kbd>}
      </button>
      <Dialog open={open} onOpenChange={setOpen}>
        <DialogContent
          showCloseButton={false}
          aria-describedby={undefined}
          onOpenAutoFocus={() => {
            before.current = document.activeElement
            reason.current = null
          }}
          onEscapeKeyDown={event => { if (isComposing(event)) event.preventDefault() }}
          // Radix gives the focus back only to a trigger, and the shortcut has none.
          onCloseAutoFocus={event => {
            event.preventDefault()
            const last = before.current
            const back = reason.current !== 'link' && last?.isConnected && last !== document.body ? last : field.current
            if (back instanceof HTMLElement) back.focus()
            // Only now: the pane remembers who had the focus.
            if (reason.current === 'notifications') setNotificationsOpen(true)
          }}
          className="top-[11px] z-61 flex max-h-[min(560px,calc(100dvh-24px))] w-[min(600px,calc(100%-24px))] max-w-none translate-y-0 flex-col gap-0 overflow-hidden border-0 p-0 max-md:max-h-[50dvh] sm:max-w-none"
        >
          <DialogTitle className="sr-only">Search Console</DialogTitle>
          <SearchWindow onClose={why => {
            reason.current = why
            setOpen(false)
          }} />
        </DialogContent>
      </Dialog>
    </>
  )
}

/** "Agents, groups and permissions" */
const listed = (names: string[]) => names.join(', ').replace(/, ([^,]*)$/, ' and $1')

/** Mounted only while it is open, so it reads only then, and forgets the text. */
function SearchWindow({ onClose }: { onClose: (reason: Reason) => void }) {
  const id = useId()
  const [text, setText] = useState('')
  const [chosen, setChosen] = useState<string | null>(null)
  const results = useRef<HTMLDivElement>(null)
  const { user } = useUser()
  const directory = useDirectory()
  const clients = useClients()
  const sessions = useSessions({ userId: user?.id ?? '', enabled: Boolean(user) })
  const rules = useRules()
  const { resolvedTheme, setTheme } = useTheme()
  const dark = resolvedTheme === 'dark'

  const agents = directory.records
  const allGroups = directory.groupsLoaded ? directory.groups : undefined
  const groups = useMemo(() => searchConsole(text, {
    agents, groups: allGroups, clients: clients.data?.clients, sessions: sessions.data?.sessions, rules: rules.data?.rules, dark,
  }), [text, agents, allGroups, clients.data, sessions.data, rules.data, dark])
  const items = groups.flatMap(group => group.items)
  // The first one, until the keys or the mouse choose another; that one stays when a list arrives.
  const active = Math.max(0, items.findIndex(item => item.id === chosen))
  const optionId = (index: number) => `${id}-${index}`

  const agentsFailed = !agents && Boolean(directory.agentsError)
  const readDirectory = () => { void directory.refresh() }
  // Groups and rules need the names of the agents.
  const missing = [
    { name: 'agents', there: agents, failed: agentsFailed, retry: readDirectory },
    { name: 'groups', there: agents && allGroups, failed: agentsFailed || (!allGroups && directory.groupsFailed), retry: readDirectory },
    { name: 'clients', there: clients.data, failed: clients.isError, retry: () => { void clients.refetch() } },
    { name: 'sessions', there: sessions.data, failed: sessions.isError, retry: () => { void sessions.refetch() } },
    { name: 'permissions', there: agents && rules.data, failed: agentsFailed || (!rules.data && rules.isError), retry: () => { if (!rules.data && rules.isError) rules.retry() } },
  ].filter(({ there }) => !there)
  const failed = missing.filter(list => list.failed)
  const loading = missing.filter(list => !list.failed)
  const nothing = !items.length && !missing.length

  const move = (step: number) => {
    if (!items.length) return
    const next = (active + step + items.length) % items.length
    setChosen(items[next].id)
    document.getElementById(optionId(next))?.scrollIntoView({ block: 'nearest' })
  }
  const onKeyDown = (event: ReactKeyboardEvent) => {
    if (isComposing(event.nativeEvent)) return
    if (event.key === 'ArrowDown') move(1)
    else if (event.key === 'ArrowUp') move(-1)
    // A real click, so that a page with unsaved changes can stop it and ask.
    else if (event.key === 'Enter') document.getElementById(optionId(active))?.click()
    else return
    event.preventDefault()
  }

  const option = (item: SearchItem) => {
    const index = items.indexOf(item)
    const { icon: Icon, label, hint, agent, href } = item
    const props = {
      id: optionId(index),
      role: 'option',
      'aria-selected': index === active,
      tabIndex: -1,
      // Not `enter`: a list can move under a still mouse.
      onPointerMove: () => { if (item.id !== chosen) setChosen(item.id) },
      className: cn(
        'flex h-[38px] w-full cursor-pointer scroll-my-2 items-center gap-[11px] rounded-[7px] px-2.5 text-left text-[13.5px] max-md:h-11 [&_svg]:size-4 [&_svg]:shrink-0 [&_svg]:text-muted-foreground',
        index === active && 'bg-secondary text-brand [&_svg]:text-brand',
      ),
      children: (
        <>
          {agent ? <AgentAvatar agentId={agent.id} icon={agent.icon} size="small" /> : Icon && <Icon strokeWidth={1.6} aria-hidden="true" />}
          <span className="min-w-0 flex-1 truncate">{label}</span>{' '}
          {hint ? <span className="text-[12.5px] whitespace-nowrap text-muted-foreground">{hint}</span> : null}
        </>
      ),
    }
    if (href !== undefined) {
      return (
        <Link
          key={item.id}
          {...props}
          href={href}
          prefetch={false}
          // One for a new tab or window leaves the search open.
          onClick={({ metaKey, ctrlKey, shiftKey, altKey }: MouseEvent) => { if (!metaKey && !ctrlKey && !shiftKey && !altKey) onClose('link') }}
        />
      )
    }
    return (
      <button
        key={item.id}
        {...props}
        type="button"
        onClick={() => {
          if (item.id === THEME) setTheme(dark ? 'light' : 'dark')
          onClose(item.id === NOTIFICATIONS ? 'notifications' : null)
        }}
      />
    )
  }

  return (
    <>
      <div className="flex h-[50px] shrink-0 items-center gap-2.5 border-b pr-2 pl-4 text-muted-foreground">
        <Search className="size-4 shrink-0" strokeWidth={1.6} aria-hidden="true" />
        <input
          role="combobox"
          aria-label="Search Console"
          aria-expanded={items.length > 0}
          aria-controls={`${id}-results`}
          aria-autocomplete="list"
          aria-activedescendant={items.length ? optionId(active) : undefined}
          placeholder="Search Console..."
          autoComplete="off"
          autoCapitalize="off"
          spellCheck={false}
          enterKeyHint="go"
          value={text}
          onChange={event => {
            setText(event.target.value)
            setChosen(null)
            if (results.current) results.current.scrollTop = 0
          }}
          onKeyDown={onKeyDown}
          className="h-full min-w-0 flex-1 bg-transparent text-[15px] text-foreground outline-none placeholder:text-muted-foreground max-md:text-base"
        />
        <DialogClose aria-label="Close search" className="flex h-8 shrink-0 cursor-pointer items-center rounded-[7px] px-2 hover:text-foreground max-md:h-11"><kbd className={KEY}>Esc</kbd></DialogClose>
      </div>
      <div ref={results} className="min-h-0 overflow-y-auto overscroll-contain px-2 pt-1 pb-2.5">
        <div role="listbox" id={`${id}-results`} aria-label="Results">
          {groups.map(({ label, items: found }) => (
            <div key={label} role="group" aria-label={label}>
              <div aria-hidden="true" className="px-2.5 pt-3 pb-[5px] text-xs text-muted-foreground">{label}</div>
              {found.map(option)}
            </div>
          ))}
        </div>
        <p role="status" className={nothing ? 'px-2.5 py-6 text-[13.5px] text-muted-foreground' : 'sr-only'}>
          {nothing ? 'Nothing matches. Try an agent, a client or a page name.' : items.length ? `${items.length} ${items.length === 1 ? 'result' : 'results'}` : null}
        </p>
        {text.trim() && loading.length ? <p className="px-2.5 py-3 text-[12.5px] text-muted-foreground">{`Loading ${listed(loading.map(({ name }) => name))}...`}</p> : null}
        {text.trim() && failed.length ? (
          <div className="px-2.5 [&>p]:py-3">
            <LoadError onRetry={() => { for (const retry of new Set(failed.map(list => list.retry))) retry() }}>
              {`${listed(failed.map(({ name }) => name)).replace(/^./, letter => letter.toUpperCase())} couldn't load.`}
            </LoadError>
          </div>
        ) : null}
      </div>
    </>
  )
}
