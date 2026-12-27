'use client'

import { useEffect, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { cancelOAuth, completeOAuth, getOAuthLogin, setupError, startOAuth, type OAuthLogin } from '@/lib/api/setup'

const POLL_MS = 2000

// The backend holds the sign-in. This tab keeps only its id, so that the window
// finds it again after it was closed or the page reloaded. The id is no key:
// every setup route needs the owner's sign-in.
const STORAGE_KEY = 'hybro.chatgpt-login'

function readId(): string | null {
  try {
    return window.sessionStorage.getItem(STORAGE_KEY)
  } catch {
    return null
  }
}

function storeId(id: string | null) {
  try {
    if (id === null) window.sessionStorage.removeItem(STORAGE_KEY)
    else window.sessionStorage.setItem(STORAGE_KEY, id)
  } catch {
    // Without storage the sign-in is only lost for the next opening.
  }
}

const queryKey = (id: string | null) => ['setup', 'login', id] as const
const isGone = (error: unknown) => setupError(error)?.code === 'login_not_found'

function endOf(login: OAuthLogin | undefined, error: unknown): string | null {
  if (isGone(error)) return 'This sign-in is no longer there. Start again.'
  if (login?.state === 'expired') return login.error ?? 'The sign-in expired. Start again.'
  if (login?.state === 'failed') return login.error ?? 'The sign-in failed. Start again.'
  return null
}

/** The ChatGPT sign-in in progress. `paused` stops reading it while a save runs, because a save that works ends it. */
export function useChatGptLogin({ enabled, paused }: { enabled: boolean; paused: boolean }) {
  const queryClient = useQueryClient()
  const [id, setId] = useState(() => (enabled ? readId() : null))
  const { data, error, errorUpdateCount } = useQuery({
    queryKey: queryKey(id),
    queryFn: () => getOAuthLogin(id!),
    enabled: id !== null && !paused,
    refetchInterval: query => (endOf(query.state.data, query.state.error) ? false : POLL_MS),
    gcTime: 0,
    retry: false,
  })

  /** Why it ended without a sign-in, as a sentence. */
  const ended = endOf(data, error)
  useEffect(() => {
    if (ended) storeId(null)
  }, [ended])

  const show = (login: OAuthLogin) => {
    queryClient.setQueryData(queryKey(login.login_id), login)
    storeId(login.login_id)
    setId(login.login_id)
  }

  const forget = () => {
    storeId(null)
    setId(null)
  }

  return {
    /** There is a sign-in to go on with, whose state may not be read yet. */
    active: id !== null,
    login: ended ? null : data ?? null,
    ended,
    /** The sign-in could not be read yet, for a reason that can pass. Counted, because each new try empties `error`. */
    unread: !data && !ended && errorUpdateCount > 0,
    /** Starts a sign-in, or goes on with the one that is already open, which another tab may have started. */
    start: async (): Promise<OAuthLogin> => {
      let login: OAuthLogin
      try {
        login = await startOAuth()
      } catch (failure) {
        const pending = setupError(failure)
        if (pending?.code !== 'login_pending' || !pending.login_id) throw failure
        login = await getOAuthLogin(pending.login_id)
      }
      show(login)
      return login
    },
    complete: async (address: string) => show(await completeOAuth(id!, address)),
    forget,
    cancel: () => {
      // The window closes at once. When this fails, the backend ends the sign-in itself after five minutes.
      if (id === null) return
      if (!ended) void cancelOAuth(id).catch(() => {})
      forget()
    },
  }
}
