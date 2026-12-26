'use client'

import { useEffect, useRef, useState } from 'react'
import { useRouter } from 'next/navigation'

const isHeld = () => window.history.state?.held === true
const hold = () => window.history.pushState({ ...window.history.state, held: true }, '')

/** Scrolls to `y` after the browser and Next have moved to the place that a history entry remembers. */
const scrollBackTo = (y: number) => requestAnimationFrame(() => requestAnimationFrame(() => window.scrollTo(0, y)))

/**
 * Stops links, Back, and closing or reloading the tab while `dirty`, so the page can ask first.
 * While the page has to ask, `leave` is a function that goes where the person wanted to go; `stay` forgets it.
 *
 * Back cannot be stopped, so the page keeps one extra copy of itself in the browser's history (`held`):
 * Back then only removes the copy, and the page is still there to ask. Code that calls the router itself is not seen.
 */
export function useLeaveGuard(dirty: boolean): [leave: (() => void) | null, stay: () => void] {
  const router = useRouter()
  const [leave, setLeave] = useState<(() => void) | null>(null)
  const leaving = useRef(false)
  // A save that ends while the question is open answers it.
  if (!dirty && leave) setLeave(null)

  // Nothing is unsaved any more, or the page was reloaded: take the copy out of the history.
  // Not when the person is on the way out: going back would stop that.
  // Not in a cleanup: when the sign-in ends the page goes away, and going back would stop the way to /sign-in.
  useEffect(() => {
    if (dirty || leaving.current || !isHeld()) return
    window.history.replaceState({ ...window.history.state, held: false }, '')
    const y = window.scrollY
    window.addEventListener('popstate', () => scrollBackTo(y), { once: true })
    window.history.back()
  }, [dirty])

  useEffect(() => {
    if (!dirty) return
    const here = window.location.pathname
    if (!isHeld()) hold()

    const ask = (go: () => void) => setLeave(() => () => {
      setLeave(null)
      leaving.current = true
      go()
      // The first page of a tab has nothing before it: the page stays, and so does the guard.
      setTimeout(() => { leaving.current = false }, 1000)
    })

    let y = window.scrollY
    const onScroll = () => { if (isHeld()) y = window.scrollY }
    const onUnload = (event: BeforeUnloadEvent) => { if (!leaving.current) event.preventDefault() }
    const onPop = (event: PopStateEvent) => {
      if (leaving.current || window.location.pathname !== here) return
      event.stopImmediatePropagation()
      hold()
      scrollBackTo(y)
      ask(() => window.history.go(-2))
    }
    const onClick = (event: MouseEvent) => {
      if (event.button || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return
      const link = event.target instanceof Element ? event.target.closest<HTMLAnchorElement>('a[href]') : null
      if (!link || link.target === '_blank' || link.origin !== window.location.origin) return
      // A menu entry that only folds its pages here.
      if (link.dataset.stays !== undefined) return
      // Next's links go nowhere then, but their own handlers still run, so an open menu closes.
      event.preventDefault()
      // Already here. Next would write the history entry anew, without the mark.
      if (link.pathname + link.search === window.location.pathname + window.location.search) return
      ask(() => router.replace(link.pathname + link.search + link.hash))
    }

    window.addEventListener('scroll', onScroll)
    window.addEventListener('beforeunload', onUnload)
    // Before the listeners of Next and of React, which would change the page or run the link.
    window.addEventListener('popstate', onPop, true)
    document.addEventListener('click', onClick, true)
    return () => {
      window.removeEventListener('scroll', onScroll)
      window.removeEventListener('beforeunload', onUnload)
      window.removeEventListener('popstate', onPop, true)
      document.removeEventListener('click', onClick, true)
    }
  }, [dirty, router])

  return [leave, () => setLeave(null)]
}
