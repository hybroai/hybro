import { useEffect, useRef, useCallback, useState } from 'react'
import { SSEConnection } from '@/lib/api/sse'
import type { SSECloseReason } from '@/lib/api/sse'
import type { AnySSEFrame } from '@/lib/types/sse'
import { log } from '@/lib/log'

interface UseRoomSSEOptions {
  conversationId: string
  getToken?: () => Promise<string | null>
  onMessage?: (message: AnySSEFrame) => void | Promise<void>
}

const RESURRECT_DELAY_MS = 45_000
/** How long a tab stays hidden before it gives up its stream. */
export const HIDDEN_PAUSE_MS = 5_000

/**
 * True while the tab is hidden, after a short delay so a quick switch away and
 * back changes nothing. A tab opened in the background starts paused.
 */
function useHiddenTabPause(): boolean {
  const [paused, setPaused] = useState(() => typeof document !== 'undefined' && document.hidden)

  useEffect(() => {
    let timer: ReturnType<typeof setTimeout> | undefined
    const onVisibilityChange = () => {
      clearTimeout(timer)
      if (document.hidden) timer = setTimeout(() => setPaused(true), HIDDEN_PAUSE_MS)
      else setPaused(false)
    }
    onVisibilityChange()
    document.addEventListener('visibilitychange', onVisibilityChange)
    return () => {
      clearTimeout(timer)
      document.removeEventListener('visibilitychange', onVisibilityChange)
    }
  }, [])

  return paused
}

export function useRoomSSE({ conversationId, getToken, onMessage }: UseRoomSSEOptions) {
  // Over HTTP/1.1 a browser opens six connections to one site, so hidden chat
  // tabs give theirs up. Every connect starts with a snapshot, which holds what
  // the tab missed.
  const paused = useHiddenTabPause()
  const [connected, setConnected] = useState(false)
  const connectionRef = useRef<SSEConnection | null>(null)
  const resurrectTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  // ?snapshot=1 forced on the next connect (gap recovery, plan §4 rule 3).
  const snapshotRef = useRef(false)
  
  const onMessageRef = useRef(onMessage)
  const getTokenRef = useRef(getToken)
  
  useEffect(() => {
    onMessageRef.current = onMessage
  }, [onMessage])
  
  useEffect(() => {
    getTokenRef.current = getToken
  }, [getToken])

  const handleMessage = useCallback((message: AnySSEFrame) => {
    return onMessageRef.current?.(message)
  }, [])

  const clearResurrectTimer = useCallback(() => {
    if (resurrectTimerRef.current) {
      clearTimeout(resurrectTimerRef.current)
      resurrectTimerRef.current = null
    }
  }, [])

  const connect = useCallback(async () => {
    if (paused || !conversationId || connectionRef.current?.isConnected()) {
      return
    }

    clearResurrectTimer()

    try {
      if (connectionRef.current) {
        connectionRef.current.disconnect()
      }

      connectionRef.current = new SSEConnection({
        conversationId,
        getToken: () => getTokenRef.current?.() ?? Promise.resolve(null),
        onMessage: handleMessage,
        snapshot: snapshotRef.current,
        onOpen: () => {
          clearResurrectTimer()
          setConnected(true)
        },
        onError: () => {
          setConnected(false)
        },
        onClose: (reason: SSECloseReason) => {
          setConnected(false)

          if (reason === 'permanent-failure') {
            connectionRef.current = null
            clearResurrectTimer()
            resurrectTimerRef.current = setTimeout(() => {
              // Re-read paused/conversationId from the closure at timer-fire time.
              // connect() has its own guards, so stale calls are harmless.
              connectRef.current()
            }, RESURRECT_DELAY_MS)
          }
        }
      })

      await connectionRef.current.connect()
    } catch (error) {
      // Any rejected connect (token, network, HTTP); SSEConnection logs the
      // HTTP status itself as sse_connect_failed.
      log.error('room_sse_connect_failed', { conversation_id: conversationId, error })
      setConnected(false)
    }
  }, [conversationId, paused, handleMessage, clearResurrectTimer])

  // Stable ref to `connect` so the resurrect timer can call the latest version
  const connectRef = useRef(connect)
  useEffect(() => {
    connectRef.current = connect
  }, [connect])

  const disconnect = useCallback(() => {
    clearResurrectTimer()
    if (connectionRef.current) {
      connectionRef.current.disconnect()
      connectionRef.current = null
    }
    setConnected(false)
  }, [clearResurrectTimer])

  // Gap-recovery surface (plan §4 rule 3): close the stream and reconnect
  // to the same endpoint with ?snapshot=1 for a fresh fold.
  const reconnectWithSnapshot = useCallback(() => {
    snapshotRef.current = true
    disconnect()
    void connectRef.current()
  }, [disconnect])

  useEffect(() => {
    if (!paused && conversationId) {
      if (connectionRef.current) {
        connectionRef.current.disconnect()
        connectionRef.current = null
      }
      connect()
    } else {
      disconnect()
    }

    return () => {
      clearResurrectTimer()
      if (connectionRef.current) {
        connectionRef.current.disconnect()
        connectionRef.current = null
      }
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [conversationId, paused])

  return { connected, paused, reconnectWithSnapshot }
}
